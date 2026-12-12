"""FR-212 (M64, M65): a recorded run re-run in memory, strictly (P6-D33).

`Runner.replay(run_id, spec, config)` drives the agent loop again with the caller's spec and config.
Every model call is served the run's recorded answer, after its purpose and its request's hash are
compared with the record, and the `after_model` hook's result is compared with the stored assistant
message. Every tool call goes through steps 1 to 5 as live (P6-D35): how far it gets is compared with
its stored stage, its post-hook call's hash with the stored one, and whether it needs approval with
its recorded decision, which is served and never waited for. Its stored result always enters history,
and no tool runs. Budgets are charged as the record charged them. The first difference ends the
re-run with a `Divergence` naming the turn, the call's position if any, and the subject. Nothing is
written to any store, no telemetry is exported, and no model, tool, MCP server, workspace provider or
child run is called (NFR-66).

Each message the re-run holds is as the store returns it: the stored assistant message stands in for
the hook's once the two compare equal, and the stored results enter history, so hashes are like for
like. Argument documents are normalised through `jsonb` in a read-only transaction, as the recording
normalised them (FR-211).
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from .budget import BUDGET_EXCEEDED, SINGLE_RUN
from .errors import RunNotFound, RunNotReplayable, WorkspaceUnavailable, describe_exception
from .events import EventType, RunEvent
from .executor import PreparedCall, ToolExecutor
from .hooks import HookAction, RuntimeHook
from .loop import AgentLoop, _stop
from .model import ModelRequest, ModelResponse, Usage
from .outcomes import ApprovalRequired, Completed
from .primitives import Message, Role, ToolResult
from .replay import RunRecord, Turn, build

# FR-212: a `failed` end the loop decides itself, so it is re-derived and compared (FR-26's reasons,
# the budget's and the output contract's); any other is taken as recorded.
_LOOP_REASONS = {"max_tokens", "content_filter", BUDGET_EXCEEDED, "output_contract_violation"}
_TERMINAL = {"RunCompleted", "RunFailed", "RunCancelled"}
_STATUS_OF = {"RunCompleted": "completed", "RunFailed": "failed", "RunCancelled": "cancelled"}
# FR-212: stored stages whose call may have run or never began: nothing of steps 1 to 5 is compared.
_UNJUDGED = frozenset({"cancelled", "unknown", "lost"})


@dataclass(frozen=True)
class Divergence:
    """FR-212: where a re-run first differed from its record -- the turn, the call's position if
    any, and the subject: `purpose`, `request`, `message`, `model call`, a call's `stage`, `call`
    (its hash) or `approval`, or `end`."""

    turn: int
    position: int | None
    subject: str


@dataclass(frozen=True)
class ReplayResult:
    """FR-212: a re-run's end. `divergence` is None when every turn matched; otherwise the status is
    `failed` with reason `diverged`. `events` are the re-run's own, kept in memory."""

    status: Any
    reason: str | None
    output: str | None
    events: tuple[RunEvent, ...]
    divergence: Divergence | None


class _Diverged(BaseException):
    """Ends a re-run at its first divergence. A BaseException, so no handler of the loop's that
    turns an Exception into a result can absorb it."""

    def __init__(self, divergence: Divergence) -> None:
        super().__init__(divergence.subject)
        self.divergence = divergence


class _RecordEnded(BaseException):
    """The record has no further model call, and its end is taken as recorded (FR-212)."""


def refusal(record: RunRecord, *, caller_lease: bool = False, caller_mcp: bool = False) -> str | None:
    """FR-212's refusals of a stored run, in order, or None (P6-D34, P6-D36). A caller's
    `budget_lease` and a caller's spec naming MCP servers take their reason's place in the order."""
    from .api import _is_mcp_entry

    manifest = record.manifest or {}
    if record.parent_run_id is not None:
        return "child"
    if record.plans or record.nodes:
        return "plan"
    if caller_lease or set(manifest.get("budget_reservations") or {}) - {SINGLE_RUN}:
        return "budget_lease"
    if record.status == "running":
        return "not ended"
    if caller_mcp or any(_is_mcp_entry(entry) for entry in manifest.get("tools_sent") or ()):
        return "mcp"
    if not _recorded(record):
        return "not recorded"
    return None


def _recorded(record: RunRecord) -> bool:
    """Every model call has its answer, joined by its event, with its request hash; every stored
    result has its stage; the ended run has its terminal event (FR-212). A run with no manifest,
    whose `budget_lease` and `mcp` refusals cannot be judged, or with a turn followed by another
    whose calls lack results, is not recorded either."""
    if record.manifest is None:
        return False
    for turn in record.turns:
        if turn.model_called is None or turn.answer is None or turn.answer.get("request_hash") is None:
            return False
    if any(call.result is None for turn in record.turns[:-1] for call in turn.calls):
        return False
    if any(answer.get("event_seq") is None for answer in record.answers):
        return False
    for message in record.messages:
        if message["role"] == "tool" and any("stage" not in r for r in message["tool_results"]):
            return False
    return _terminal(record) is not None


def _terminal(record: RunRecord) -> dict[str, Any] | None:
    return next((e for e in reversed(record.events) if e["event_type"] in _TERMINAL), None)


def _asked(record: Any) -> dict[str, Any] | None:
    """A call's last approval interruption with its decision, standing ones included, or None (FR-212).
    `build` places each by its message_seq and position (FR-211)."""
    asked = [e for e in record.interruptions if (e.get("interruption") or {}).get("kind") == "tool_approval"]
    return asked[-1] if asked else None


def _message(row: dict[str, Any]) -> Message:
    """A message as the store returns it (`postgres._message_from_row`)."""
    from .postgres import _message_from_row

    return _message_from_row((row["role"], row.get("content"), row.get("tool_calls") or None,
                              row.get("tool_results") or None))


def _result(row: dict[str, Any]) -> ToolResult:
    from .postgres import _provenance_from_json

    return ToolResult(tool_call_id=row["tool_call_id"], content=row["content"],
                      provenance=_provenance_from_json(row["provenance"]), is_error=row.get("is_error", False))


class _Record:
    """The record a re-run is served from: its model calls in order, and where it ends."""

    def __init__(self, record: RunRecord, dsn: str, control: Any) -> None:
        self.record, self._dsn, self._control = record, dsn, control
        self.turns: list[Turn] = [t for t in record.turns if t.model_called is not None]
        self.served = 0  # model calls served so far
        self.current: Turn | None = None
        self.purpose = "turn"
        terminal = _terminal(record)
        payload = terminal["payload"]
        self.status = payload.get("status") or _STATUS_OF[terminal["event_type"]]
        self.reason = payload.get("reason")

    def diverge(self, subject: str, position: int | None = None) -> _Diverged:
        return _Diverged(Divergence(self._control.turns, position, subject))

    @property
    def loop_decided(self) -> bool:
        """FR-212: an end the loop decides, re-derived and compared; any other is taken as recorded."""
        if self.status in ("completed", "max_turns_exceeded"):
            return True
        if self.status != "failed":
            return False
        if self.reason in _LOOP_REASONS:
            return True
        last = self.turns[-1].answer if self.turns else None
        return last is not None and last["purpose"] == "turn" and last.get("message_seq") is None

    def output(self) -> str | None:
        """The record's output: the last assistant message's content for a completed run, FR-26's
        reasons and `output_contract_violation`; otherwise None."""
        if self.status != "completed" and self.reason not in ("max_tokens", "content_filter",
                                                               "output_contract_violation"):
            return None
        last = next((m for m in reversed(self.record.messages) if m["role"] == "assistant"), None)
        return None if last is None else last.get("content")

    # --- the model client ------------------------------------------------------------------------

    async def send(self, request: ModelRequest) -> ModelResponse:
        if self.served >= len(self.turns):
            if not self.loop_decided:
                raise _RecordEnded()
            raise self.diverge("model call")
        turn = self.turns[self.served]
        answer = turn.answer
        if answer["purpose"] != self.purpose:
            raise self.diverge("purpose")
        if await asyncio.to_thread(self._hashed, request) != answer["request_hash"]:
            raise self.diverge("request")
        self.served += 1
        self.current = turn
        return ModelResponse(
            message=_message(answer["message"]), stop_reason=_stop(answer["stop_reason"]),
            usage=Usage(**(answer.get("usage") or {})), structured_output=answer.get("structured_output"),
            provider_response_id=turn.model_called["payload"].get("provider_response_id"))

    def cost_of(self, request: ModelRequest, usage: Usage) -> Decimal | None:
        """FR-212: each model call charged with its answer's recorded cost."""
        cost = self.current.answer.get("cost_usd") if self.current is not None else None
        return None if cost is None else Decimal(str(cost))

    def _hashed(self, request: ModelRequest) -> str | None:
        from .postgres import _checkout, _normaliser
        from .recording import request_hash

        with _checkout(self._dsn) as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            return request_hash(request, _normaliser(conn))

    async def compare_call(self, found: Any, record: Any, index: int) -> None:
        """FR-212: how far a call got against its stored stage, then its post-hook call's hash, then
        the decision it needs against the recorded one. Each first difference diverges at `stage`,
        `call` or `approval`, naming the call's position."""
        stage = record.result["stage"]
        if isinstance(found, ApprovalRequired):
            reached, call, needs = "approval", found.prepared.state.call, True
        elif isinstance(found, PreparedCall):
            reached, call, needs = "ready", found.state.call, False
        else:  # a refusal at steps 1 to 5, or an approval check that raised (stage `approval`)
            reached, call, needs = found.stage, found.call, False
        # A stored `ran` or `ready` call must pass steps 1 to 5: ready, or awaiting a decision. An
        # approval check that now raises is a failure at step 4, not a pass (M65 r1 F1).
        passed = isinstance(found, (PreparedCall, ApprovalRequired))
        if not passed if stage in ("ran", "ready") else reached != stage:
            raise self.diverge("stage", index)
        stored_hash = record.result.get("call_hash")
        if stage in ("approval", "ready", "ran") and stored_hash is not None \
                and await asyncio.to_thread(self._call_hashed, call) != stored_hash:
            raise self.diverge("call", index)
        asked = _asked(record)  # the call's interruption, found by message_seq and position
        decided = None if asked is None else (asked.get("decision") or {}).get("decision")
        if stage in ("ran", "ready"):
            # Passed: approved if it needs approval, and asked nothing if it does not.
            if needs != (asked is not None) or (needs and decided != "approve"):
                raise self.diverge("approval", index)
        elif stage == "approval" and asked is not None and (not needs or decided is None):
            # Interrupted: it still needs approval, and its decision is served. With no interruption
            # (a failed check or pause write) its stored result is served without one.
            raise self.diverge("approval", index)

    def _call_hashed(self, call: Any) -> str | None:
        from .postgres import _checkout, _normaliser
        from .recording import call_hash

        with _checkout(self._dsn) as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            return call_hash(call, _normaliser(conn))

    def same_message(self, found: Message, stored: dict[str, Any]) -> bool:
        """The hook's message and the stored one, as the store would hold each (FR-212)."""
        from .postgres import _calls_json, _checkout, _normaliser, _result_to_json

        calls = _calls_json(found) or []
        with _checkout(self._dsn) as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            [calls] = _normaliser(conn)([calls]) if calls else [[]]
        results = [_result_to_json(r) for r in found.tool_results]
        return (found.role.value, found.content, calls, results) == (
            stored["role"], stored.get("content"), stored.get("tool_calls") or [], stored.get("tool_results") or [])


class _ComparedHook(RuntimeHook):
    """The caller's hook, with each `after_model` result's absence compared with the record: a HALT
    or a raise where the record has a message diverges at `message` (FR-212). The message itself is
    compared where the loop stores it."""

    def __init__(self, inner: RuntimeHook, served: _Record) -> None:
        self._inner, self._served = inner, served

    def before_model(self, request: ModelRequest) -> Any:
        return self._inner.before_model(request)

    def after_model(self, response: ModelResponse) -> Any:
        stored = self._served.current.message if self._served.current is not None else None
        try:
            after = self._inner.after_model(response)
        except Exception:
            if stored is not None:
                raise self._served.diverge("message") from None
            raise
        if after.action is HookAction.HALT and stored is not None:
            raise self._served.diverge("message")
        return after

    def before_tool(self, call: Any) -> Any:
        return self._inner.before_tool(call)


class _Sessions:
    """The re-run's history, in memory. An assistant message is compared with the stored one and
    the stored one kept, so every later request is built from messages as the store returns them."""

    def __init__(self, served: _Record) -> None:
        self._served, self._messages, self._lock = served, [], threading.Lock()

    def append(self, run_id: str, message: Message, **_: Any) -> int | None:
        """Returns an assistant message's stored `sequence_no`, as the Postgres store does, so each call
        of its turn has the idempotency key it had live (FR-203)."""
        number = None
        if message.role is Role.ASSISTANT:
            stored = self._served.current.message if self._served.current is not None else None
            if stored is None or not self._served.same_message(message, stored):
                raise self._served.diverge("message")
            message, number = _message(stored), stored["sequence_no"]
        with self._lock:
            self._messages.append(message)
        return number

    def history(self, run_id: str) -> list[Message]:
        with self._lock:
            return list(self._messages)


class _ReplayLoop(AgentLoop):
    """The agent loop with its tool side served from the record (P6-D35): steps 1 to 5 run as
    live and are compared, and each call is given its stored result and its recorded ToolCalled,
    charged its recorded workspace commands' costs. No approval is waited for and no step 6 runs."""

    def __init__(self, *, served: _Record, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._served = served

    async def _compact(self, *args: Any, **kwargs: Any) -> str | None:
        self._served.purpose = "compaction"  # its answer's purpose is compared (FR-212)
        try:
            return await super()._compact(*args, **kwargs)
        finally:
            self._served.purpose = "turn"

    async def _execute_tool_calls(self, run_id: str, tool_calls: Any, principal_context: Any,
                                  resumed: Any = None) -> list[Any]:
        served, turn = self._served, self._served.current
        outcomes = []
        for index, call in enumerate(tool_calls):
            self._control.checkpoint()
            record = turn.calls[index] if index < len(turn.calls) else None
            if record is None or record.result is None:
                # The record stops inside this turn: an end not decided by the loop is as recorded.
                if not served.loop_decided:
                    raise _RecordEnded()
                raise served.diverge("end", index)
            if record.result.get("stage") not in _UNJUDGED:
                # Steps 1 to 5 as live (P6-D35); a call that may have run, or never began, is not judged
                # and its steps are not run, so no hook sees a call its live run never prepared.
                with self._keyed(index):
                    found = await self._executor.prepare(call, principal_context)
                await served.compare_call(found, record, index)
            result = _result(record.result)
            ended = record.tool_called[-1]["payload"] if record.tool_called else {
                "tool_call_id": call.id, "name": call.name, "is_error": result.is_error}
            self._events.emit(EventType.TOOL_CALLED, ended, tool_call_id=call.id)
            for event in record.commands_ended:  # FR-212: charged as the record charged them
                cost = event["payload"].get("cost_usd")
                if cost is not None:
                    self._meter.record(Usage(), Decimal(str(cost)))
                    if self._budget is not None:
                        self._budget.charge(None, Decimal(str(cost)))
            outcomes.append(Completed(result=result, stage=record.result.get("stage")))
        return outcomes


def _registry(runner: Any, spec: Any, config: Any) -> Any:
    """The tools a live run of `spec` is sent, as `Runner._run` builds them, bound to nothing: no
    workspace, pool or server is reached, and no `describe` runs (P6-D35)."""
    from .tools import ToolRegistry

    registry = ToolRegistry()
    for tool in runner._sent_tools(spec, config):
        registry.register(replace(tool, describe=None))
    return registry


async def replay(runner: Any, run_id: str, spec: Any, config: Any) -> ReplayResult:
    """FR-212 (M64): see `Runner.replay`."""
    from .api import RunStatus, model_settings
    from .compaction import ContextCompactor
    from .artifacts import InMemoryArtifactStore
    from .handle import RunControl
    from .postgres import run_record
    from .scope import AttributedArtifacts

    if not runner._leased():
        raise RunNotReplayable("in-memory store")
    dsn = runner._persistence.runs._dsn
    raw = await asyncio.to_thread(run_record, dsn, run_id, config.tenant_id, config.project_id)
    if raw is None:
        raise RunNotFound()
    record = build(raw)
    reason = refusal(
        record,
        caller_lease=config.budget_lease is not None,  # another run's governor: never charged here
        caller_mcp=runner._mcp is not None and any(  # FR-212, declared
            "__" in name and name.split("__")[0] in runner._mcp.servers for name in spec.tool_profile))
    if reason is not None:
        raise RunNotReplayable(reason)
    if spec.workspace is not None and runner._workspaces is None and record.turns:
        # This Runner cannot serve a run that reached the model: a live run would fail before it.
        raise WorkspaceUnavailable(runner._workspace_refusal())

    config = runner._budgeted(config)
    opened = runner._open(spec, config, run_id=record.run_id, in_memory=True)
    events, meter = opened.events, opened.meter
    control = RunControl()
    control.loop = asyncio.get_running_loop()
    control.run_id = record.run_id
    control.failure = config.pending_failure
    served = _Record(record, dsn, control)
    registry = _registry(runner, spec, config)
    window = runner._context_window(config, opened.recorded_model)
    scope = SimpleNamespace(run_id=record.run_id, tenant_id=config.tenant_id, project_id=config.project_id,
                            agent_id=spec.id, node_id=config.node_id, ledger_run_id=record.run_id)
    memory = InMemoryArtifactStore(config.tenant_id, config.project_id, runs=lambda *_: True)
    loop = _ReplayLoop(
        served=served, model_client=served, session_store=_Sessions(served),
        tool_executor=ToolExecutor(registry=registry, permission_checker=spec.checker(), hook=runner._hook,
                                   scope=scope),
        tool_registry=registry, event_sink=events, assembler=runner._assembler,
        hook=_ComparedHook(runner._hook, served), cost_of=served.cost_of, budget=config.budget_lease,
        output_schema=config.output_schema, strict_output=config.strict_output,
        briefed_inputs=config.briefed_inputs, meter=meter, control=control, provider=opened.client_key,
        provider_name=opened.provider_name, recorded_model=opened.recorded_model,
        compactor=None if window is None else ContextCompactor(config.context_policy, window),
        artifacts=AttributedArtifacts(lambda: memory.for_scope(config.tenant_id, config.project_id),
                                      record.run_id, config.node_id),
        agent_id=spec.id)

    def diverged(found: Divergence) -> ReplayResult:
        return ReplayResult(RunStatus.FAILED, "diverged", None, events.events(), found)

    try:
        if spec.workspace is not None and runner._workspaces is None:
            raise WorkspaceUnavailable(runner._workspace_refusal())  # as the recorded run failed (FR-138)
        outcome = await loop.run(
            record.run_id, (record.task or {}).get("content") or "", max_turns=config.max_turns,
            instructions=spec.instructions,
            model_settings=model_settings(opened.model_id, opened.max_output_tokens, opened.reasoning_effort),
            principal_context=config.principal_context)
        if outcome.exhausted_turns:
            status, reason, output = "max_turns_exceeded", "max_turns_exceeded", None
        elif outcome.error is not None:
            status, reason, output = "failed", outcome.error, outcome.output
        else:
            status, reason, output = "completed", None, outcome.output
    except _Diverged as exc:
        return diverged(exc.divergence)
    except _RecordEnded:
        return ReplayResult(RunStatus(served.status), served.reason, None, events.events(), None)
    except Exception as exc:  # noqa: BLE001 - as a live run's failure (Runner._driven)
        status, reason, output = "failed", describe_exception(exc), None
    # FR-212: the end. A re-run that ends while the record has further model calls diverges; an end
    # the loop does not decide is taken as recorded; any other is compared.
    if served.served < len(served.turns):
        return diverged(Divergence(control.turns, None, "end"))
    if not served.loop_decided:
        return ReplayResult(RunStatus(served.status), served.reason, None, events.events(), None)
    if (status, reason, output) != (served.status, served.reason, served.output()):
        return diverged(Divergence(control.turns, None, "end"))
    return ReplayResult(RunStatus(status), reason, output, events.events(), None)
