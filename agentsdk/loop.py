"""The agent loop (FR-1, FR-14, FR-26, FR-44, FR-50, LLD 3.10).

send -> check tool calls -> execute -> append -> repeat, until the model stops
asking for tools or max_turns is reached.

Two things this deliberately does NOT do:
  - It does not fail the run when a tool fails. A denied or invalid tool call is
    a normal turn outcome; the error goes back to the model as a tool result it
    can react to (LLD 4.2, 4.3).
  - It does not raise on max_turns. That is a defined terminal state, reported
    as status, never an exception reaching application code (FR-14, AC-8).

And one thing it does that it once did not: a response that hit the
output-token limit, or was stopped by a content filter, ends the run failed
(FR-26). Reporting it as completed passed half an answer off as a whole one,
and ran tool calls whose argument lists may have been cut off.

Since M12 the loop can be cancelled (FR-50). It checks before every model call
and every tool call whether its run has been asked to stop, lets a store write
already started finish, and pairs every tool call of a response it had begun to
execute with a result before the cancellation continues.
"""

from __future__ import annotations

import json

import jsonschema

import asyncio
import copy
import dataclasses
import uuid
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from .context import ContextAssembler
from .errors import ModelError, RunLeaseLost, describe_exception
from .events import EventSink, EventType
from .executor import CALL_KEY, PreparedCall, ToolExecutor, idempotency_key
from .handle import RunControl
from .hooks import HookAction, RuntimeHook
from .identity import PrincipalContext
from .model import TEXT_DELTAS, ModelClient, ModelRequest, ModelResponse, StopReason, TextDelta, Usage
from .outcomes import ApprovalRequired, Completed, Failed, RunInterruption, ToolExecutionOutcome
from .primitives import Message, Role, ToolCall, ToolResult
from .primitives import unstorable_reason
from .recording import ModelAnswer, canonical, stage_of
from .budget import BUDGET_EXCEEDED, tokens_of
from .registry import add_costs
from .timings import elapsed_ms, now_ns, wall_clock
from .tools import ToolRegistry

# FR-26. A response that stopped for one of these reasons is not the answer the
# model would have given, and the run fails with the reason as its error. Cut
# off at the output limit, its call list or arguments may be truncated -- and
# arguments that decode prove nothing: at the limit gpt-4o-mini returned
# undecodable ones and Claude Haiku ones that decoded (KNOWLEDGE-312441cb).
# Filtered, it is not the model's answer at all (decision D1). An unrecognised
# stop reason is not in this table and ends the run as it always did.
_UNFINISHED = {
    StopReason.MAX_TOKENS: "max_tokens",
    StopReason.CONTENT_FILTER: "content_filter",
}


# FR-199 (M57): what the model is told when a resumed run's workspace was lost.
WORKSPACE_LOST = ("[agentsdk] This run was resumed in another process and its workspace was lost: a new, empty "
                  "workspace has been started. Files written before the stop are gone; any workspace call of the "
                  "paused turn failed with WorkspaceLost.")


@dataclass
class RunMeter:
    """What a run has consumed: the one account of its usage and cost (FR-30).

    Recorded the moment a model call returns, before any hook, store write or
    event can fail, and read by the Runner on every exit, the failure path
    included. M9 round 1 rebuilt a failed run's totals from its ModelCalled
    events instead, and those were written after the after_model hook and the
    session append: a failure in that window dropped billed calls, and a run the
    provider billed 0.036 reported 0.006 (rejected, R2). Events are telemetry;
    this is the account.
    """

    # What the run costs if it makes no model call at all: zero on a priced
    # model, None on an unpriced one. Used for that case only. Once a call is
    # made its own price decides, so a hook that moves a run onto a priced model
    # is costed by that model rather than by the one it left.
    no_call_cost: Decimal | None = None
    usage: Usage = field(default_factory=Usage)
    call_costs: list[Decimal | None] = field(default_factory=list)
    # FR-68: what a budget was charged for this run, summed per call exactly as a
    # lease charges it, because a run's summed usage loses the calls whose provider
    # reported no total (round 3, H2).
    budget_tokens: int = 0
    # FR-69: the shipped price table's date, set when that table priced a call --
    # including a call a before_model hook moved to another model (round 3, H5).
    price_table_date: str | None = None

    def record(self, usage: Usage, cost: Decimal | None) -> None:
        self.budget_tokens += tokens_of(usage)
        self.usage = self.usage + usage
        self.call_costs.append(cost)

    @property
    def cost_usd(self) -> Decimal | None:
        if not self.call_costs:
            return self.no_call_cost
        total: Decimal | None = Decimal(0)
        for cost in self.call_costs:
            total = add_costs(total, cost)
        return total


@dataclass(frozen=True)
class LoopOutcome:
    """What the loop produced, before Runner turns it into a RunResult."""

    output: str | None
    usage: Usage
    turns: int
    exhausted_turns: bool = False
    error: str | None = None
    # None when unknown: no way to price, or a call nothing could price (FR-30).
    cost_usd: Decimal | None = None


class AgentLoop:
    def __init__(
        self,
        *,
        model_client: ModelClient,
        session_store: Any,
        tool_executor: ToolExecutor,
        tool_registry: ToolRegistry,
        event_sink: EventSink,
        assembler: ContextAssembler | None = None,
        hook: RuntimeHook | None = None,
        cost_of: Callable[[ModelRequest, Usage], Decimal | None] | None = None,
        budget: Any | None = None,
        output_schema: dict[str, Any] | None = None,
        strict_output: bool = False,
        briefed_inputs: tuple[tuple[str, Any], ...] = (),
        meter: RunMeter | None = None,
        tool_slot: Callable[[str], Any] | None = None,
        model_slot: Callable[[], Any] | None = None,
        control: RunControl | None = None,
        provider: str | None = None,
        provider_name: str | None = None,
        recorded_model: str | None = None,
        compactor: Any | None = None,
        artifacts: Any | None = None,
        agent_id: str | None = None,
        interruptions: Callable[[], Any] | None = None,
        approval_waits: Any | None = None,
        approval_timeout: float = 3600.0,
        emit_top: Callable[..., Any] | None = None,
        tools_refresh: Callable[[], Any] | None = None,
        owner: str | None = None,
        confirm: Callable[[], Any] | None = None,
        paused_turns: Any | None = None,
    ) -> None:
        # FR-196 (M57): for a top-level leased run, where its paused turn's calls are marked
        # started and finished (`started(position)`, `finished(position, result)`, each an owned
        # write through the run's control); None for every run that writes no paused turn.
        self._paused_turns = paused_turns
        self._pause_seq: int | None = None  # the sequence_no of the turn's assistant message
        # FR-202 (M59): whether the turn has its paused_turns row, paused or not, so its calls are
        # marked prepared, started and finished; `_paused` is whether that row is paused.
        self._recorded = False
        # FR-203 (M59): the turn's assistant message's number, from which each call's key is made.
        self._turn_number: int | None = None
        self._run_id: str | None = None
        self._announced: set[str] = set()  # a resumed turn's decisions already on its stream (FR-197)
        # FR-191 (M55): the run's owner, for the interruptions and decisions it writes as the
        # run, and how it confirms its lease before acting on a decision; None off Postgres.
        self._owner = owner
        self._confirm = confirm
        self._model = model_client
        self._sessions = session_store
        self._executor = tool_executor
        self._registry = tool_registry
        self._events = event_sink
        self._assembler = assembler if assembler is not None else ContextAssembler()
        self._hook = hook if hook is not None else RuntimeHook()
        # How to price one call: the Runner knows the registry, the loop does not.
        self._cost_of = cost_of
        self._budget = budget
        self._output_schema = output_schema
        self._strict_output = strict_output
        self._briefed_inputs = briefed_inputs
        # The Runner's meter, so the account survives an exception that leaves
        # this loop before it can return an outcome.
        self._meter = meter
        # The Runner's limits: a tool call's slots (FR-44) and a model call's
        # provider slot (FR-46). A loop built without them limits nothing.
        self._tool_slot = tool_slot
        self._model_slot = model_slot if model_slot is not None else nullcontext
        # What every ModelCalled names (FR-57): the model client's key, the provider name
        # the client declares, and the run's recorded model for a request naming none.
        self._provider = provider
        self._provider_name = provider_name
        self._recorded_model = recorded_model
        # The run's cancellation state and progress (FR-50). A loop built without
        # one is never cancelled.
        self._control = control if control is not None else RunControl()
        # FR-193: whether this turn has its paused_turns row lives on the control (`_paused`), which
        # starts False and is not reset here: a resumed run's is True from resume() (round 1 F2).
        # FR-78 (M20): set when the run's ContextPolicy compacts. The artifact store is
        # where a compaction records what it replaced, under the agent's id.
        self._compactor = compactor
        self._artifacts = artifacts
        self._agent_id = agent_id
        # FR-114, FR-115 (M30): where interruptions are recorded, the Runner's registry of
        # the runs waiting on them, and how long one waits. A loop built without a store
        # fails a call that requires approval rather than run it.
        self._interruptions = interruptions
        self._approval_waits = approval_waits
        self._approval_timeout = approval_timeout
        # FR-120 (M32): for a run beneath another, its top-level run's stream as well.
        self._emit_top = emit_top
        # FR-125 (M33): rebuilds the run's MCP tools before each request, returning the
        # events to record; None for a run that uses no MCP server.
        self._tools_refresh = tools_refresh

    def _text_to(self, turn: int) -> Callable[[int, str], None] | None:
        """FR-220, P6-D48: where a turn call's text pieces go, as TextDeltas of `turn`; None for a
        run without stream_text. Only the turn call gets it: a compaction's call streams nothing."""
        on_text = getattr(self._control, "on_text", None)
        if on_text is None:
            return None
        return lambda attempt, text: on_text(TextDelta(turn, attempt, text))

    def _owned(self) -> dict[str, Any]:
        """FR-191: the owner keyword for a store write the run makes as the run, only when it has
        one, so a run off Postgres calls its interruption store exactly as before M55 (NFR-55)."""
        return {} if self._owner is None else {"owner": self._owner}

    @contextmanager
    def _keyed(self, index: int) -> Any:
        """FR-203 (M59): the key of the turn's call at `index`, current while it is prepared, run or
        given a result, so its ToolCalled, its ToolScope and an MCP request carry it."""
        number = self._turn_number
        key = None if number is None or self._run_id is None else idempotency_key(self._run_id, number, index)
        token = CALL_KEY.set(key)
        try:
            yield key
        finally:
            CALL_KEY.reset(token)

    async def _keyed_call(self, index: int, fn: Any, *args: Any) -> Any:
        """An executor call for the turn's call at `index`, under its key (FR-203)."""
        with self._keyed(index):
            return await fn(*args)

    def _number(self, sequence_no: Any, stored: int) -> int | None:
        """FR-203: the assistant message's number -- its sequence_no where the store returns one, its
        1-based place in the history on the SDK's in-memory store, None under any other store."""
        if isinstance(sequence_no, int) and not isinstance(sequence_no, bool):
            return sequence_no
        from .session import InMemorySessionStore, _BoundInMemorySessions

        return stored + 1 if isinstance(self._sessions, (InMemorySessionStore, _BoundInMemorySessions)) else None

    @property
    def _paused(self) -> bool:
        """FR-193 (M57): whether the turn has its paused_turns row, kept on the run's control so
        aclose() can tell a paused run, which it detaches, from any other."""
        return self._control.paused

    @_paused.setter
    def _paused(self, value: bool) -> None:
        self._control.paused = value

    async def run(
        self,
        run_id: str,
        task: str,
        *,
        max_turns: int,
        instructions: str | None = None,
        model_settings: dict[str, Any] | None = None,
        principal_context: PrincipalContext | None = None,
        resume: Any = None,
        task_stored: bool = False,
    ) -> LoopOutcome:
        # Store calls go to a worker thread (FR-20). SessionStore and
        # EventSink are synchronous protocols and stay that way: making them
        # async would REPLACE a contract NFR-7 says to extend, and would
        # rewrite 94 call sites across the approved suites. Moving the
        # blocking off the loop needs neither.
        #
        # The connection pool alone was not enough. Pooled, a store call costs
        # about a millisecond, but it is still a millisecond ON the loop and it
        # scales with fan-out: pool only, 24 concurrent runs stalled the loop a
        # median 62 ms (3 of 6 samples over NFR-8's 50 ms); offloaded, 14 ms.
        # An earlier version of this comment said six runs failed 5 of 5
        # without the offload. That did not reproduce (median 16 ms), and the
        # tests that actually guard this are not timed -- see
        # test_no_store_call_runs_on_the_event_loop_thread_on_any_run_path.
        #
        # Since M12 every store call goes through control.store, which is that
        # same worker thread, shielded so a cancellation cannot drop a write
        # already started (FR-50).
        meter = self._meter if self._meter is not None else RunMeter()
        control = self._control
        store = control.store
        self._run_id = run_id
        if resume is None:
            if not task_stored:  # FR-202 (M59): on Postgres the task was written with the run's row
                await store(self._sessions.append, run_id, Message(role=Role.USER, content=task))
        re_asked = False
        if resume is not None:
            # FR-197 (M57), FR-204 (M60): a resumed run continues from its last stored step -- a turn
            # record (paused or not) ends its turn; a last message that ends the run ends it; otherwise
            # the next turn's model call, its turn the one after the last its events record.
            control.turns = resume.turn
            history = await store(self._sessions.history, run_id)
            lost = getattr(resume, "workspace_lost", False)
            last = getattr(resume, "last", None) or {}
            if resume.paused is not None:
                calls = next(m for m in reversed(history) if m.role is Role.ASSISTANT).tool_calls
                outcomes = await self._execute_tool_calls(run_id, calls, principal_context, resumed=resume)
                await self._append_tool(run_id, outcomes, lost=resume.workspace_id if lost else None)
            else:
                if history and history[-1].role is Role.ASSISTANT and (
                        not history[-1].tool_calls or last.get("stop_reason") in {s.value for s in _UNFINISHED}):
                    # FR-204: the loop's decision after that message, made again from it and its ModelCalled
                    # -- first, so a run it ends makes no model call and is told of no loss (pre-review F2).
                    ended = await self._ended(run_id, meter, history[-1], _stop(last.get("stop_reason")),
                                              resume.turn, re_asked)
                    if ended is not None:
                        if lost:
                            # FR-204 (M60 review A8): the loss recorded, with no notice to a model never called.
                            await self._record_lost(run_id, [], resume.workspace_id, notice=False)
                        return ended
                    re_asked = True
                if lost:
                    # FR-204: the loss recorded once, before the next model call, with no turn record.
                    await self._record_lost(run_id, [], resume.workspace_id)

        for turn in range(1 if resume is None else resume.turn + 1, max_turns + 1):
            control.turns = turn
            control.checkpoint()
            if self._tools_refresh is not None:
                for event_type, payload in await self._tools_refresh():
                    await store(self._events.emit, event_type, payload)
            history = await store(self._sessions.history, run_id)
            stored = len(history)  # FR-203: the messages before this turn's assistant message
            compactor = self._compactor
            if compactor is not None:
                # FR-78 (M20): measured before the request is built, so a large tool
                # result is caught before it is sent. The stored history is never
                # rewritten: the request is built from the compactor's view of it.
                view = compactor.view(history)
                tokens = compactor.estimate(view, instructions, self._registry.schemas())
                if compactor.due(tokens):
                    failure = await self._compact(
                        run_id, turn, history, view, tokens, instructions, dict(model_settings or {}), meter
                    )
                    if failure is not None:
                        return _outcome(meter, None, turn, error=failure)
                    history = await store(self._sessions.history, run_id)
                    stored = len(history)
                    view = compactor.view(history)
                history = [message for _, message in view]
            request = self._assembler.build(
                history,
                self._registry.schemas(),
                instructions=instructions,
                model_settings=model_settings,
                output_schema=self._output_schema,
                strict_output=self._strict_output,
                briefed_inputs=self._briefed_inputs,
                summaries=compactor.summaries() if compactor is not None else (),
            )

            before = self._hook.before_model(request)
            if before.action is HookAction.HALT:
                return _outcome(meter, None, turn, error=before.reason or "halted by hook")
            if before.action is HookAction.MODIFY and before.replacement is not None:
                request = before.replacement

            # FR-50: no model call starts once the run has been asked to stop, even
            # when the hook above is what asked.
            control.checkpoint()
            # FR-68: enforcement is soft and checked here, before each call. An agent
            # at or over its reservation, or a run at its ceiling, makes no further
            # call; what it already spent stands and is charged to the run.
            if self._budget is not None and not self._budget.may_call():
                return _outcome(meter, None, turn, error=BUDGET_EXCEEDED)
            sending = False
            try:
                # FR-46: the wait for a provider slot is outside send, so it is
                # no part of the client's own timeout, and the slot is held
                # through the retries the client makes inside send (FR-15).
                # FR-57: the wait for the slot, then when send was entered and how long
                # it took, retries inside the client included.
                waiting = now_ns()
                async with self._model_slot():
                    queued_ms = elapsed_ms(waiting)
                    sending = True
                    control.in_flight = True
                    started_at, sent = wall_clock(), now_ns()
                    streamed = TEXT_DELTAS.set(self._text_to(turn))
                    try:
                        response = await self._model.send(request)
                    finally:
                        control.in_flight = False
                        TEXT_DELTAS.reset(streamed)
                    duration_ms = elapsed_ms(sent)
            except ModelError as exc:
                # The client's own retries are exhausted, or the error is not
                # transient. The run fails; it does not raise past Runner.
                return _outcome(meter, None, turn, error=describe_exception(exc))
            except asyncio.CancelledError:
                # P2-D7: a call cancelled after entering send may already be
                # billed and reports no usage, so the run's cost becomes unknown.
                # One cancelled while waiting for its provider slot was never sent.
                if sending:
                    control.cancelled_in_flight = True
                    if self._budget is not None:
                        # It may have been billed and reports no usage: the spend
                        # stops being knowable rather than staying comfortably exact.
                        self._budget.charge(None, None)
                raise

            # The provider has billed this call, whatever happens next. So the
            # account is recorded first and the event second, both before any
            # caller code or store write that could fail (R2). A hook may
            # rewrite what the model said, but it cannot un-spend the tokens.
            spent = response.usage
            call_cost = self._price(request, spent)
            meter.record(spent, call_cost)
            if self._budget is not None:
                self._budget.charge(spent, call_cost)
            if compactor is not None:
                compactor.reported(spent.prompt_tokens, len(history))
            called = self._model_called(turn, request, response, started_at, duration_ms, queued_ms, call_cost)
            combined = hasattr(self._sessions, "append_turn")  # FR-202 (M59): the Postgres store
            # FR-211 (M63): on Postgres, the call's request hash and the model's answer before any hook.
            answer = self._answer(request, response, called, "turn", turn) if combined else None
            if not combined:
                await store(self._events.emit, EventType.MODEL_CALLED, called)
                after = self._hook.after_model(response)
            else:
                # FR-202, NFR-60 (M59): on Postgres ModelCalled goes with the assistant message, after the
                # hook; a HALT, or a hook that raises, writes it alone, as the account above requires --
                # with its answer, in one store call (FR-211).
                try:
                    after = self._hook.after_model(response)
                except Exception:
                    try:
                        await self._called_alone(called, answer)
                    except Exception:  # noqa: BLE001 - the hook's failure, not the event's, ends the run
                        pass
                    raise
                if after.action is HookAction.HALT:
                    await self._called_alone(called, answer)
            if after.action is HookAction.HALT:
                return _outcome(meter, None, turn, error=after.reason or "halted by hook")
            if after.action is HookAction.MODIFY and after.replacement is not None:
                response = after.replacement

            if not combined:
                # FR-196: the Postgres store returns the message's sequence_no, a paused turn's key.
                self._pause_seq = await store(self._sessions.append, run_id, response.message)
            else:
                # FR-202: the message, its turn record when the run is recoverable and its calls will run,
                # and ModelCalled, at once.
                record = (self._paused_turns is not None and bool(response.tool_calls)
                          and response.stop_reason not in _UNFINISHED)
                self._pause_seq = await store(self._sessions.append_turn, run_id, response.message, record,
                                              self._events, EventType.MODEL_CALLED, called, answer=answer)
                self._recorded = record
            self._turn_number = self._number(self._pause_seq, stored)

            if response.stop_reason in _UNFINISHED or not response.tool_calls:
                ended = await self._ended(run_id, meter, response.message, response.stop_reason, turn, re_asked)
                if ended is not None:
                    return ended
                re_asked = True
                continue

            # FR-50: none of this response's calls starts once the run has been
            # asked to stop. They were not begun, so they get no results.
            control.checkpoint()
            outcomes = await self._execute_tool_calls(run_id, response.tool_calls, principal_context)
            await self._append_tool(run_id, outcomes)

        return _outcome(meter, None, max_turns, exhausted_turns=True)

    async def _ended(self, run_id: str, meter: RunMeter, message: Message, stop_reason: StopReason, turn: int,
                     re_asked: bool) -> LoopOutcome | None:
        """The loop's decision after an assistant message whose calls will not run: the run's outcome,
        or None when a re-ask was appended and the run goes on. Made again from a stored message by a
        recovery (FR-204, M60)."""
        unfinished = _UNFINISHED.get(stop_reason)
        if unfinished is not None:
            # Recorded already -- the message and its event -- so the trace shows what the model
            # produced. Nothing in it executes.
            return _outcome(meter, message.content, turn, error=unfinished)
        # FR-71: a node that asked for structured output gets one re-ask, with the validation error put
        # to the model and the invalid answer left in the history, so the failure is inspectable
        # afterwards (AC-57). The re-ask is another turn, so it draws on the same reservation and the
        # same turn limit; a second failure ends the node.
        if self._output_schema is not None:
            problem = schema_problem(message.content, self._output_schema)
            if problem is not None:
                if re_asked:
                    return _outcome(meter, message.content, turn, error="output_contract_violation")
                await self._control.store(self._sessions.append, run_id, Message(role=Role.USER, content=(
                    "That answer did not match the required JSON schema: "
                    f"{problem}. Reply with JSON that validates against the schema, and nothing else.")))
                return None
        if self._control.failure is not None:
            return _outcome(meter, message.content, turn, error=self._control.failure)
        return _outcome(meter, message.content, turn)

    def _model_called(
        self, turn: int, request: ModelRequest, response: ModelResponse, started_at: Any,
        duration_ms: float, queued_ms: float, call_cost: Decimal | None,
    ) -> dict[str, Any]:
        """A ModelCalled payload: one shape for every call the run makes, the
        summarising call of a compaction included (FR-78)."""
        spent = response.usage
        return {
            "turn": turn,
            # What the provider returned. A hook may replace the response
            # below: the history and the FR-26 decision use the
            # replacement, and the audit trail keeps what the model said.
            "stop_reason": response.stop_reason.value,
            "tool_calls": [call.name for call in response.tool_calls],
            # Every field of Usage, walked rather than listed (FR-29).
            "usage": {f.name: getattr(spent, f.name) for f in dataclasses.fields(Usage)},
            # A string: JSON has no decimal, and a float would drift.
            "cost_usd": None if call_cost is None else str(call_cost),
            "provider_response_id": response.provider_response_id,
            "started_at": started_at,
            "duration_ms": duration_ms,
            "queued_ms": queued_ms,
            "model": _recordable(sent_model(request, self._recorded_model)),
            "provider": self._provider,
            "provider_name": self._provider_name,
        }

    @staticmethod
    def _answer(request: ModelRequest, response: ModelResponse, called: dict[str, Any], purpose: str,
                turn: int) -> ModelAnswer:
        """FR-211 (M63): a call's recording -- the request as the client received it, and the response
        as the provider returned it, before any after_model hook."""
        # M63 r1 F2: copies, so an after_model hook that changes the response in place cannot change what
        # is recorded as the provider's. F3: a structured output with no storable JSON form is recorded
        # as null rather than failing the write.
        output = response.structured_output
        if canonical(output) is None or unstorable_reason(output) is not None:
            output = None
        return ModelAnswer(request=request, purpose=purpose, turn=turn, stop_reason=called["stop_reason"],
                           usage=called["usage"], cost_usd=called["cost_usd"], message=_copied(response.message),
                           structured_output=_copied(output))

    async def _called_alone(self, called: dict[str, Any], answer: ModelAnswer | None) -> None:
        """A ModelCalled written alone (FR-202): on Postgres with its answer, in one store call (FR-211);
        a session store without append_answer writes the event alone, as before M63."""
        write = getattr(self._sessions, "append_answer", None)
        if write is None or answer is None:
            await self._control.store(self._events.emit, EventType.MODEL_CALLED, called)
            return
        await self._control.store(write, self._run_id, self._events, called, answer)

    async def _compact(
        self, run_id: str, turn: int, history: list[Message], view: list[Any], tokens: int,
        instructions: str | None, model_settings: dict[str, Any], meter: RunMeter,
    ) -> str | None:
        """FR-78: replace the middle of the history with a summary, or say why the run
        cannot go on. None when it compacted, or when nothing older than the turns kept
        is left to replace, in which case the provider's own limit is what the run meets.

        The summarising call is the agent's own: the same model, the same budget check
        before it, charged to the same reservation, recorded as a ModelCalled, so a run's
        usage is still the sum of its ModelCalled events (NFR-17). A compaction that
        cannot complete ends the run failed rather than letting it run on toward an
        overflow (KNOWLEDGE-1545435a).
        """
        compactor, control = self._compactor, self._control
        replaced = compactor.split(view)
        if replaced is None:
            return None
        provenance = compactor.provenance(replaced, self._briefed_inputs)
        # FR-85 (M20a): the deciding measure keeps its own basis; the before and after
        # recorded beside it are both whole-request estimates, so they compare.
        basis = compactor.basis()
        before = compactor.whole(view, instructions, self._registry.schemas())
        request = compactor.request(replaced, model_settings)
        control.checkpoint()
        if self._budget is not None and not self._budget.may_call():
            return BUDGET_EXCEEDED
        sending = False
        try:
            waiting = now_ns()
            async with self._model_slot():
                queued_ms = elapsed_ms(waiting)
                sending = True
                control.in_flight = True
                started_at, sent = wall_clock(), now_ns()
                try:
                    response = await self._model.send(request)
                finally:
                    control.in_flight = False
                duration_ms = elapsed_ms(sent)
        except ModelError as exc:
            return f"compaction_failed: {describe_exception(exc)}"
        except asyncio.CancelledError:
            if sending:
                control.cancelled_in_flight = True
                if self._budget is not None:
                    self._budget.charge(None, None)
            raise
        spent = response.usage
        call_cost = self._price(request, spent)
        meter.record(spent, call_cost)
        if self._budget is not None:
            self._budget.charge(spent, call_cost)
        called = self._model_called(turn, request, response, started_at, duration_ms, queued_ms, call_cost)
        called["purpose"] = "compaction"
        # FR-211 (M63): on Postgres its answer is recorded with it, as every model call's is.
        await self._called_alone(called, self._answer(request, response, called, "compaction", turn)
                                 if hasattr(self._sessions, "append_turn") else None)
        summary = response.message.content
        if not summary or not summary.strip():
            return "compaction_failed: the summarising call returned no summary"
        if self._artifacts is None:
            return "compaction_failed: this run has no artifact store to record what was replaced"
        try:
            ref = await self._artifacts.put(
                compactor.artifact(replaced), mime_type="application/json", provenance=provenance,
                created_by_agent=self._agent_id or "agent",
            )
        except Exception as exc:  # noqa: BLE001 - the run is told why it cannot go on
            return f"compaction_failed: the replaced turns could not be stored: {describe_exception(exc)}"
        message = compactor.message(summary)
        sources = compactor.sources(replaced)
        compactor.compacted(replaced, len(history), provenance, ref.uri)
        after = compactor.whole(compactor.view([*history, message]), instructions, self._registry.schemas())
        payload = {
            "compaction": compactor.count,
            "turn": turn,
            "artifact": ref.uri,
            "content_hash": ref.content_hash,
            "replaced_messages": len(replaced),
            # FR-85 (M20a): one basis for the pair -- the whole request's estimate
            # from the view before and after -- and the number that decided it,
            # named with its own basis, beside them.
            "tokens_before": before,
            "tokens_after": after,
            "threshold_measure": tokens,
            "threshold_basis": basis,
            "context_window": compactor.window,
            "compact_at": compactor.policy.compact_at,
            "summary_call": {"turn": turn, "provider_response_id": response.provider_response_id},
            "summary_provenance": {
                "origin": provenance.origin.value,
                "instruction_authority": provenance.instruction_authority.value,
                "trust_zone": provenance.trust_zone.value,
                "taint_flags": sorted(flag.value for flag in provenance.taint_flags),
            },
            "sources": sources,
        }
        # FR-86 (M20a): the summary and the event that explains it, both or neither --
        # one transaction on Postgres. A session store without the combined write makes
        # the two writes in turn, as before M20a.
        combined = getattr(self._sessions, "append_with_event", None)
        if combined is not None:
            await control.store(combined, run_id, message, self._events, EventType.CONTEXT_COMPACTED, payload)
        else:
            await control.store(self._sessions.append, run_id, message)
            await control.store(self._events.emit, EventType.CONTEXT_COMPACTED, payload)
        return None

    async def _execute_tool_calls(
        self, run_id: str, tool_calls: Sequence[ToolCall], principal_context: PrincipalContext | None,
        resumed: Any = None,
    ) -> list[ToolExecutionOutcome]:
        """One response's calls, batch by batch, with their outcomes in issue order (FR-44).

        If the run is cancelled, or a call raises CancelledError, while these calls
        execute, every call of the response is still paired with a result before
        the cancellation continues (FR-50): an unfinished or unstarted call gets a
        ToolCancelled result and its ToolCalled event, and the tool message is
        appended, so the recorded conversation stays well formed.
        """
        outcomes: dict[int, ToolExecutionOutcome] = {}
        prepared: dict[int, PreparedCall] = {}
        approvals: dict[int, RunInterruption] = {}
        try:
            batches = self._batches(list(enumerate(tool_calls)))
            if resumed is not None:
                # FR-197: a paused row's turn ends in _continue_paused; an unpaused one's (FR-204, M60)
                # goes on below, batch by batch, its calls not yet prepared prepared now.
                if await self._continue_paused(run_id, resumed, tool_calls, outcomes, prepared, approvals):
                    batches = []
            lost = resumed is not None and getattr(resumed, "workspace_lost", False)
            for position, batch in enumerate(batches):
                fresh = await self._prepare_batch(batch, principal_context, outcomes, prepared, approvals)
                if lost:
                    await self._lose_workspace_calls(fresh, outcomes, prepared, approvals)
                if not any(index in approvals for index, _ in batch):
                    await self._record_prepared(batch, outcomes, prepared, fresh)
                    await self._run_ready(batch, outcomes, prepared)
                    continue
                # FR-114, P4-D13: from the first call requiring approval, every call of the
                # turn is prepared, every approval of the turn is asked at once, and the
                # calls run in issue order once every decision is in.
                for later in batches[position + 1:]:
                    fresh = await self._prepare_batch(later, principal_context, outcomes, prepared, approvals)
                    if lost:
                        await self._lose_workspace_calls(fresh, outcomes, prepared, approvals)
                decisions = await self._approve(run_id, approvals, prepared, outcomes)
                for later in batches[position:]:
                    for index, _ in later:
                        decision = decisions.get(index)
                        if decision is not None and decision.decision == "reject" and index not in outcomes:
                            outcomes[index] = await self._finish(index, await self._keyed_call(index, self._executor.rejected, 
                                prepared[index], _rejection_text(decision), f"urn:agentsdk:decision:{decision.decision_id}"))
                    # FR-191 (M55): a decision may have been written for another owner, so the
                    # run confirms it still owns itself before each batch's step 6.
                    if self._confirm is not None and any(index not in outcomes for index, _ in later):
                        await self._confirm()
                    await self._run_ready(later, outcomes, prepared)
                break
        except asyncio.CancelledError:
            if self._control.lease_lost:
                raise  # FR-191: taken over, so nothing more is written
            # FR-116, P4-D14: a cancelled wait decides each pending interruption cancel -- on a resume,
            # each it found pending too, read or not yet (M58: a cancel mid-read left the rest undecided).
            await self._cancel_approvals(approvals, resumed)
            # FR-204 (pre-review F3): a call the stopped process started and this recovery had not yet
            # settled may have run, so it is OutcomeUnknown, never "cancelled before it started".
            started = set(resumed.paused["started"]) if resumed is not None and resumed.paused is not None else set()
            try:
                for index, call in enumerate(tool_calls):
                    if index not in outcomes and index in started:
                        with self._keyed(index):
                            outcomes[index] = await (self._executor.outcome_unknown(prepared[index]) if index in prepared
                                                     else self._executor.outcome_unknown_call(call))
                        await self._control.store(self._events.emit, EventType.TOOL_OUTCOME_UNKNOWN,
                                                  {"tool_call_id": call.id, "tool": call.name})
                    elif index not in outcomes:
                        with self._keyed(index):
                            outcomes[index] = await self._executor.cancelled(prepared.get(index, call))
                await self._append_tool(run_id, _settled(outcomes, len(tool_calls)))
            except Exception:  # noqa: BLE001 - the cancellation, not a store failure, decides how the run ends
                pass
            raise
        return _settled(outcomes, len(tool_calls))

    def _batches(self, calls: Sequence[tuple[int, ToolCall]]) -> list[list[tuple[int, ToolCall]]]:
        """Consecutive batches, in the order the model issued the calls (FR-44).

        A call to a registered tool that declares concurrency_safe joins the
        current batch; every other call, including one naming no registered
        tool, is a batch of its own. So a response whose tools declare nothing
        runs exactly as it did before M11: one call at a time, in order.
        """
        batches: list[list[tuple[int, ToolCall]]] = []
        current: list[tuple[int, ToolCall]] = []
        for item in calls:
            if self._is_concurrency_safe(item[1]):
                current.append(item)
                continue
            if current:
                batches.append(current)
                current = []
            batches.append([item])
        if current:
            batches.append(current)
        return batches

    def _is_concurrency_safe(self, call: ToolCall) -> bool:
        # The registry is the caller's. One that raises here makes the call a
        # batch of its own, and step 1 then reports whatever is wrong with it.
        try:
            return call.name in self._registry and self._registry.get(call.name).spec.concurrency_safe is True
        except Exception:  # noqa: BLE001
            return False

    async def _prepare_batch(
        self,
        batch: list[tuple[int, ToolCall]],
        principal_context: PrincipalContext | None,
        outcomes: dict[int, ToolExecutionOutcome],
        prepared: dict[int, PreparedCall],
        approvals: dict[int, RunInterruption],
    ) -> list[int]:
        """Every call's steps 1 to 5 in issue order on this thread (FR-44): the call
        ready for step 6, the outcome of one that stopped before it, or, for one that
        requires approval, its call and its interruption (FR-113). A call already prepared or ended --
        by a recovery's turn record (FR-204) -- is left as it is, its hooks not run again. Returns the
        positions prepared here."""
        control = self._control
        fresh = []
        for index, call in batch:
            if index in prepared or index in outcomes:
                continue
            fresh.append(index)
            control.checkpoint()
            with self._keyed(index):
                item = await self._executor.prepare(call, principal_context)
            if isinstance(item, PreparedCall):
                prepared[index] = item
            elif isinstance(item, ApprovalRequired):
                prepared[index] = item.prepared
                approvals[index] = item.interruption
            else:
                outcomes[index] = item
        return fresh

    async def _lose_workspace_calls(self, fresh: list[int], outcomes: dict[int, ToolExecutionOutcome],
                                    prepared: dict[int, PreparedCall], approvals: dict[int, RunInterruption]) -> None:
        """FR-204 (M60): a recovered run's workspace was lost, so each call of a workspace tool prepared
        now fails WorkspaceLost and none of them asks for approval."""
        from .workspace.tools import NAMES

        for index in fresh:
            if index in prepared and index not in outcomes and prepared[index].tool.spec.name in NAMES:
                approvals.pop(index, None)
                outcomes[index] = await self._finish(index, await self._keyed_call(
                    index, self._executor.workspace_lost, prepared[index]))

    async def _record_prepared(
        self,
        batch: list[tuple[int, ToolCall]],
        outcomes: dict[int, ToolExecutionOutcome],
        prepared: dict[int, PreparedCall],
        fresh: list[int] | None = None,
    ) -> None:
        """FR-202 (M59): a recorded turn's batch, prepared and not awaiting approval, is written --
        each call's post-hook ToolCall and the result of each refused at steps 1 to 5 -- before any of
        it reaches step 6. If the write fails, every call of the batch still to run fails, none runs."""
        if not self._recorded:
            return
        # FR-204 (M60): only the calls prepared now; a recovery's are in the record already.
        mine = [index for index, _ in batch] if fresh is None else fresh
        ready = {index: prepared[index].tool_call for index in mine if index in prepared and index not in outcomes}
        refused = {index: outcomes[index].result for index in mine if index in outcomes}
        if not ready and not refused:
            return
        try:
            await self._control.store(self._paused_turns.prepared, ready, refused,
                                      stages={index: stage_of(outcomes[index]) for index in refused})
        except RunLeaseLost:
            raise asyncio.CancelledError() from None  # FR-191: taken over, so the run stops writing
        except Exception as exc:  # noqa: BLE001 - not recorded, so none of the batch runs (NFR-30)
            self._control.checkpoint()
            for index in ready:
                outcomes[index] = await self._keyed_call(index, self._executor.check_failed, prepared[index],
                                                         describe_exception(exc))

    async def _run_ready(
        self,
        batch: list[tuple[int, ToolCall]],
        outcomes: dict[int, ToolExecutionOutcome],
        prepared: dict[int, PreparedCall],
    ) -> None:
        """Steps 6 to 9 of a batch's prepared calls that have no outcome yet, concurrently
        under the run's slots (FR-44), filling `outcomes` by index.

        Each call yields its own outcome through the executor's total boundary,
        so one failing changes no other. A BaseException escaping a call, or the
        cancellation of this batch, cancels the other calls and waits for them:
        none is left running behind a run that has moved on. The outcomes of calls
        that finished are kept, so a cancelled batch pairs only the rest.
        """
        control = self._control
        ready = [index for index, _ in batch if index in prepared and index not in outcomes]
        if not ready:
            return
        # A cancellation that arrived while a failure above was being recorded
        # stops the batch here, before any of its calls reaches step 6.
        control.checkpoint()
        if len(ready) == 1:
            index = ready[0]
            with self._keyed(index):
                outcomes[index] = await self._run_one(index, prepared[index])
            return
        tasks = {}
        for index in ready:
            with self._keyed(index):  # FR-203: each task copies its call's key when created
                tasks[index] = asyncio.ensure_future(self._run_one(index, prepared[index]))
        try:
            await _wait_all_or_cancel(list(tasks.values()))
        finally:
            for index, task in tasks.items():
                if task.done() and not task.cancelled() and task.exception() is None:
                    outcomes[index] = task.result()

    async def _continue_paused(
        self,
        run_id: str,
        resumed: Any,
        tool_calls: Sequence[ToolCall],
        outcomes: dict[int, ToolExecutionOutcome],
        prepared: dict[int, PreparedCall],
        approvals: dict[int, RunInterruption],
    ) -> bool:
        """FR-197, FR-198 (M57): the rest of a turn whose process stopped. Its finished results are
        kept in position; each prepared call is resolved again with no before_tool hook; one left
        started is reported OutcomeUnknown unless its tool is idempotent, when it runs again. A paused
        row's pending decisions are then awaited as the turn's own wait awaits them, and the rest run
        in issue order: True. An unpaused row (FR-204, M60) returns False once its calls are resolved,
        and the caller prepares and runs the rest, batch by batch."""
        control = self._control
        paused = resumed.paused
        self._pause_seq, self._recorded = paused["sequence_no"], True
        self._paused = bool(paused.get("paused", True))  # FR-202: RunControl.paused follows the row's flag
        self._turn_number = paused["sequence_no"]  # FR-203: the keys the turn's calls had
        marks = paused.get("stages") or {}
        for index, result in paused["finished"].items():
            mark = marks.get(index)  # FR-211 (M63): its stage and hash, as recorded; none before M63
            outcomes[index] = Completed(result=result, stage=None if mark is None else mark.stage,
                                        call_hash=None if mark is None else mark.call_hash)
        interruptions = self._interruptions()
        # FR-203 (M59): the run's MCP tools as its manifest recorded them (`mcp`), not by their names.
        mcp_tools = set(getattr(resumed, "mcp_tools", ()) or ())
        for index, (call, interruption_id) in sorted(paused["prepared"].items()):
            if index in outcomes:
                continue
            request = None
            if interruption_id is not None:
                view = await control.store(interruptions.interruption, resumed.tenant_id, resumed.project_id,
                                           interruption_id)
                approvals[index] = view.interruption
                request = view.interruption.request_payload
            # FR-203 (M59): a started MCP call whose tool cannot be resolved again -- not connected, or
            # blocked -- may have run: resumed reports it OutcomeUnknown, once.
            unknown = index in paused["started"] and call.name in mcp_tools
            item = await self._keyed_call(index, self._executor.resumed, call, interruption_id, request, unknown)
            if isinstance(item, PreparedCall):
                prepared[index] = item
            elif unknown:
                outcomes[index] = item
                approvals.pop(index, None)
                await control.store(self._events.emit, EventType.TOOL_OUTCOME_UNKNOWN,
                                    {"tool_call_id": call.id, "tool": call.name})
                await self._finish(index, outcomes[index])
            else:
                outcomes[index] = await self._finish(index, item)
                waiting = approvals.pop(index, None)
                if waiting is not None and waiting.interruption_id in resumed.pending:
                    await self._cancel_approvals({index: waiting})  # pre-review F4-3: no call waits for it
        lost = getattr(resumed, "workspace_lost", False)
        if lost:
            # FR-199 (M57): its workspace is gone, so each prepared call of a workspace tool, approved
            # or not, fails WorkspaceLost; one still awaiting its decision is decided cancel.
            from .workspace.tools import NAMES

            started = set(paused["started"])
            for index in sorted(prepared):
                if index in started and not prepared[index].tool.spec.idempotent:
                    continue  # pre-review F4-2: it may have run -- OutcomeUnknown, below
                if index not in outcomes and prepared[index].tool.spec.name in NAMES:
                    outcomes[index] = await self._finish(index, await self._keyed_call(index, self._executor.workspace_lost, prepared[index]))
                    item = approvals.pop(index, None)
                    if item is not None and item.interruption_id in resumed.pending:
                        await self._cancel_approvals({index: item})
        asked = set(getattr(resumed, "input_calls", ()))
        for index in paused["started"]:
            if index in outcomes:
                continue
            if index not in prepared:
                if index not in paused["prepared"] and index < len(tool_calls):
                    # FR-204 (M60): started with no prepared entry -- it may have run, and nothing
                    # records what it was run as.
                    call = tool_calls[index]
                    outcomes[index] = await self._keyed_call(index, self._executor.outcome_unknown_call, call)
                    await control.store(self._events.emit, EventType.TOOL_OUTCOME_UNKNOWN,
                                        {"tool_call_id": call.id, "tool": call.name})
                    await self._finish(index, outcomes[index])
                continue
            spec = prepared[index].tool.spec
            recorded = getattr(resumed, "idempotent", None) or {}
            # FR-203 (M59): an MCP tool is compared through its server, not the resume's check, so a
            # started call of one whose idempotent differs from its manifest's is not run again.
            is_mcp = (spec.configuration or {}).get("mcp_server") is not None
            changed = is_mcp and recorded.get(spec.name) is not None and recorded[spec.name] != spec.idempotent
            if spec.idempotent and not changed and prepared[index].issued.id not in asked:
                continue  # FR-198: an idempotent tool's started call runs again, unless it asked for input
            outcomes[index] = await self._keyed_call(index, self._executor.outcome_unknown, prepared[index])
            approvals.pop(index, None)
            await control.store(self._events.emit, EventType.TOOL_OUTCOME_UNKNOWN,
                                {"tool_call_id": prepared[index].issued.id, "tool": prepared[index].tool.spec.name})
            await self._finish(index, outcomes[index])  # after its event: a second resume repeats neither
        self._announced = set(getattr(resumed, "announced", ()))  # pre-review F4-1
        if not self._paused:
            return False
        decisions = await self._approve(run_id, approvals, prepared, outcomes, recorded=True) if approvals else {}
        for batch in self._batches(list(enumerate(tool_calls))):
            for index, _ in batch:
                decision = decisions.get(index)
                if decision is not None and decision.decision == "reject" and index not in outcomes:
                    outcomes[index] = await self._finish(index, await self._keyed_call(index, self._executor.rejected, 
                        prepared[index], _rejection_text(decision), f"urn:agentsdk:decision:{decision.decision_id}"))
            if self._confirm is not None and any(index not in outcomes for index, _ in batch):
                await self._confirm()
            await self._run_ready(batch, outcomes, prepared)
        return True

    async def _append_tool(self, run_id: str, outcomes: Sequence[ToolExecutionOutcome], lost: str | None = None) -> None:
        """FR-196, FR-193: a turn's TOOL message removes its paused_turns row in its own transaction,
        so the paused flag is cleared first, and aclose() never detaches a run left without its row.
        The loop's only TOOL message write (M57 round 1 F1: every site, the cancelled turn's too).
        With `lost`, a recovered run's lost workspace (FR-204, M60) is recorded in its transaction."""
        self._paused = False
        self._recorded = False  # FR-202 (M59): the TOOL message removes the turn's row, paused or not
        message = Message(role=Role.TOOL, tool_results=tuple(outcome.result for outcome in outcomes))
        # FR-211 (M63): each result's stage and call hash, written whenever the combined write is chosen;
        # a turn whose results were finished before M63 has none, so none of its results carries one.
        stages = None
        if hasattr(self._sessions, "append_turn") and all(outcome.stage is not None for outcome in outcomes):
            stages = [stage_of(outcome) for outcome in outcomes]
        if lost is not None:
            await self._record_lost(run_id, [message], lost, stages=stages)
            return
        if stages is None:
            await self._control.store(self._sessions.append, run_id, message)
            return
        await self._control.store(self._sessions.append, run_id, message, stages=stages)

    async def _record_lost(self, run_id: str, messages: list[Message], workspace_id: str | None, *,
                           notice: bool = True, stages: list[Any] | None = None) -> None:
        """FR-199 (M57), FR-204 (M60): the model's next turn is told its workspace was lost, in a message
        the SDK writes -- on Postgres with the loss itself, in one transaction, so a second recovery
        writes no second notice. A run ending from its stored message records the loss alone."""
        messages = [*messages, Message(role=Role.USER, content=WORKSPACE_LOST)] if notice else list(messages)
        combined = getattr(self._sessions, "append_lost", None)
        marked = {} if stages is None else {"stages": stages}
        if combined is not None and workspace_id is not None:
            await self._control.store(combined, run_id, messages, workspace_id, **marked)
            return
        for message in messages:
            await self._control.store(self._sessions.append, run_id, message,
                                      **(marked if message.role is Role.TOOL else {}))

    async def _finish(self, index: int, outcome: ToolExecutionOutcome) -> ToolExecutionOutcome:
        """FR-196: an outcome decided without running -- rejected, failed re-resolution, workspace lost,
        outcome unknown -- recorded finished while the turn is paused, so a later resume keeps it and
        writes none of its events again (M57 round 1 F4). Not recorded, a resume decides it again.
        FR-202 (M59): whenever the turn has its row, paused or not."""
        if self._recorded:
            try:
                await self._control.store(self._paused_turns.finished, index, outcome.result,
                                          stages=stage_of(outcome))
            except Exception:  # noqa: BLE001 - decided again on resume, as before
                pass
        return outcome

    async def _run_one(self, index: int, prepared: PreparedCall) -> ToolExecutionOutcome:
        """One call's steps 6 to 9. In a paused turn (FR-196) the call is marked started once it
        has its slot and before step 6, and its result recorded as finished when it ends.
        FR-202 (M59): in every recorded turn, paused or not."""
        if not self._recorded:
            return await self._executor.run_prepared(prepared, self._tool_slot)
        marks = self._paused_turns

        @asynccontextmanager
        async def slot(name: str) -> Any:
            async with (self._tool_slot(name) if self._tool_slot is not None else nullcontext()):
                try:
                    await self._control.store(marks.started, index)
                except RunLeaseLost:
                    # FR-191: taken over, so the call never starts and the run stops writing.
                    raise asyncio.CancelledError() from None
                # Any other failure leaves the call unmarked, so it is not run: the executor
                # fails it before step 6, as it fails a slot it could not take.
                yield

        outcome = await self._executor.run_prepared(prepared, slot)
        if prepared.state.ran:
            try:
                await self._control.store(marks.finished, index, outcome.result, stages=stage_of(outcome))
            except Exception:  # noqa: BLE001 - left started: a resume reports it unknown (FR-198)
                pass
        return outcome

    async def _approve(
        self,
        run_id: str,
        approvals: dict[int, RunInterruption],
        prepared: dict[int, PreparedCall],
        outcomes: dict[int, ToolExecutionOutcome],
        recorded: bool = False,
    ) -> dict[int, Any]:
        """FR-114: records the turn's interruptions, applies standing decisions to the ones
        the tool's policy flagged (P4-D15), and waits until every one is decided or has
        expired. The run acts only on what the store holds: it re-reads on each wake, at
        least every five seconds, and at the earliest expiry (FR-115). Returns each
        call's decision by index. A call whose interruption cannot be recorded fails, and
        is neither waited on nor run (NFR-30)."""
        if self._interruptions is None:
            for index in list(approvals):
                outcomes[index] = await self._keyed_call(index, self._executor.check_failed, 
                    prepared[index], "no interruption store: a call that requires approval cannot run")
                del approvals[index]
            return {}
        store = self._interruptions()
        # Registered before any is recorded: an interruption is listed as pending from the
        # moment it is recorded, so it must be decidable from that moment too.
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        ids = [item.interruption_id for item in approvals.values()]
        waits = self._approval_waits
        if waits is not None:
            waits.register(ids, loop, event, run_id)
        try:
            return await self._approved(run_id, store, event, approvals, prepared, outcomes, recorded)
        finally:
            if waits is not None:
                waits.unregister(ids)

    async def _approved(
        self,
        run_id: str,
        store: Any,
        event: asyncio.Event,
        approvals: dict[int, RunInterruption],
        prepared: dict[int, PreparedCall],
        outcomes: dict[int, ToolExecutionOutcome],
        recorded: bool = False,
    ) -> dict[int, Any]:
        """_approve's body, run while the turn's interruptions are registered as waited on."""
        from datetime import datetime, timedelta, timezone

        from .interruptions import InterruptionAlreadyDecided, InterruptionDecision

        control = self._control
        now = datetime.now(timezone.utc)
        first = approvals[min(approvals)]
        tenant_id, project_id = first.tenant_id, first.project_id
        decided: dict[int, Any] = {}

        async def standing_for(candidates: list[RunInterruption]) -> dict[str, Any]:
            """P4-D15: each candidate's decision by the run's latest standing decision for
            its agent and tool -- only for a call the tool's own policy flagged, and (FR-128,
            M34) only one made for the version of the tool this call would run: a standing
            decision on an MCP tool never carries over to a changed one (NFR-36)."""
            policy = [c for c in candidates if c.trigger == "policy"]
            if not policy:
                return {}
            latest = {}
            for row in await control.store(store.standing, tenant_id, project_id, run_id):
                latest[(row.agent_id, row.tool_name, row.tool_hash)] = row
            found = {}
            for item in policy:
                row = latest.get((item.agent_id, item.tool_name, item.request_payload.get("tool_hash")))
                if row is not None:
                    found[item.interruption_id] = InterruptionDecision(
                        decision_id=str(uuid.uuid4()), interruption_id=item.interruption_id,
                        tenant_id=tenant_id, project_id=project_id, decision=row.decision, source="standing",
                        message=row.message, standing_id=row.standing_id, decided_at=datetime.now(timezone.utc))
            return found

        if recorded:
            # FR-197 (M57): a resumed turn's interruptions, recorded before its process stopped.
            items: dict[int, RunInterruption] = dict(approvals)
        else:
            # Recorded in issue order. One a standing decision covers is recorded with that
            # decision in one step, so it is never listed as pending (FR-114).
            # FR-211 (M63): on Postgres each names its assistant message and its call's position.
            placed = hasattr(self._sessions, "append_turn") and self._pause_seq is not None
            staged = {index: replace(approvals[index], created_at=now,
                                     expires_at=now + timedelta(seconds=self._approval_timeout),
                                     message_seq=self._pause_seq if placed else None,
                                     position=index if placed else None)
                      for index in sorted(approvals)}
            try:
                covered = await standing_for(list(staged.values()))
            except Exception:  # noqa: BLE001 - unread standing decisions: each call is asked instead
                covered = {}
            items: dict[int, RunInterruption] = {}
            paused: dict[int, RunInterruption] = {}
            if self._paused_turns is not None and self._pause_seq is not None:
                # FR-196 (M57): the pause's interruptions and its paused turn in one transaction. If it
                # fails, every call awaiting approval fails and nothing of the pause is kept (NFR-30).
                # DECISION-7b17c266: under way until `paused` is set, so aclose() never judges in between.
                self._control.pausing = True
                try:
                    stored = await control.store(
                        store.append_pause, [(item, covered.get(item.interruption_id)) for item in staged.values()],
                        self._pause_seq, {index: outcome.result for index, outcome in outcomes.items()},
                        {index: (call.tool_call, staged[index].interruption_id if index in staged else None)
                         for index, call in prepared.items() if index not in outcomes},
                        stages={index: stage_of(outcome) for index, outcome in outcomes.items()},
                        **self._owned())
                except Exception as exc:  # noqa: BLE001 - not recorded, so none waits or runs
                    self._control.pausing = False
                    control.checkpoint()  # FR-191: a run taken over stops rather than fail the calls
                    # FR-202 (M59): every call the pause would have recorded fails, those awaiting approval
                    # and the rest of their batches alike, so none runs unrecorded.
                    for index in sorted(i for i in prepared if i not in outcomes):
                        outcomes[index] = await self._keyed_call(index, self._executor.check_failed, prepared[index], describe_exception(exc))
                except BaseException:  # a cancel: not judged paused, and aclose() no longer waits for it
                    self._control.pausing = False
                    raise
                else:
                    self._paused = self._recorded = True
                    self._control.pausing = False
                    paused = dict(zip(staged, stored))
                    # M58: each recorded one is what a cancel decides, before any further await -- a
                    # cancel landing in an ApprovalRequested emit below left the turn's pause undecided.
                    approvals.update(paused)
            for index, item in staged.items():
                standing = covered.get(item.interruption_id)
                if self._paused_turns is not None and self._pause_seq is not None:
                    if index not in paused:
                        continue
                    item = paused[index]
                else:
                    try:
                        # FR-192: the item as stored -- on Postgres its expiry the database's -- times the wait
                        # and is carried in ApprovalRequested; the store, by its own clock, says whether the
                        # interruption has expired. A store that returns nothing keeps the item asked.
                        item = await control.store(store.append_interruption, item, standing, **self._owned()) or item
                    except Exception as exc:  # noqa: BLE001 - not recorded, so it neither waits nor runs
                        control.checkpoint()  # FR-191: a run taken over stops rather than fail the call
                        outcomes[index] = await self._keyed_call(index, self._executor.check_failed, prepared[index], describe_exception(exc))
                        continue
                items[index] = item
                approvals[index] = item  # M58: recorded, so a cancel from here decides it
                if standing is not None:
                    decided[index] = standing
                else:
                    # Asked as soon as it is recorded (M30 review caveat 3): an approver who
                    # decides before the run first reads still finds it asked (FR-114).
                    await self._emit_approval(EventType.APPROVAL_REQUESTED, _requested(item), item.node_id)
        approvals.clear()
        approvals.update(items)
        if not items:
            return {}

        async def apply_standing() -> None:
            """A sticky decision made while the turn waits decides its siblings (P4-D15)."""
            open_items = [items[i] for i in items if i not in decided]
            for interruption_id, decision in (await standing_for(open_items)).items():
                try:
                    await control.store(store.append_decision, decision, **self._owned())
                except InterruptionAlreadyDecided:
                    pass  # decided meanwhile: the store's row is read below

        # The wait: until every interruption of the turn is decided or has expired.
        late = 0.05  # the first re-read once past the expiry by this process's clock (M55 r2 NB1)
        while True:
            event.clear()
            try:
                await apply_standing()
            except Exception:  # noqa: BLE001 - a store failure leaves the calls undecided
                pass
            for index, item in items.items():
                if index in decided:
                    continue
                try:
                    view = await control.store(store.interruption, tenant_id, project_id, item.interruption_id)
                except Exception:  # noqa: BLE001 - unread is undecided: the call waits (NFR-30)
                    continue
                if view.decision is not None:
                    decided[index] = view.decision
                elif view.state == "expired":
                    # FR-192 (M55): expired as the store's clock reads it -- the database's on
                    # Postgres -- and decided `expiry` once, whoever writes it first.
                    try:
                        expiry = await control.store(store.expire, tenant_id, project_id, item.interruption_id,
                                                     **self._owned())
                    except Exception:  # noqa: BLE001 - unrecorded, so still undecided
                        control.checkpoint()  # FR-191: a run taken over stops here
                        expiry = None
                    if expiry is not None:
                        decided[index] = expiry
            if len(decided) == len(items):
                break
            pending = [items[i].expires_at for i in items if i not in decided]
            wait = min([4.5] + [(e - datetime.now(timezone.utc)).total_seconds() for e in pending])
            if wait <= 0:
                # Past the expiry by this process's clock but not yet by the store's (clocks apart,
                # or a read just before it): soon, then backing off to once a second, never a spin
                # (M55 r1 F10, r2 NB1).
                wait, late = late, min(late * 2, 1.0)
            control.checkpoint()
            try:
                # Re-read within 4.5 s (FR-192's 5 s, less a read).
                await asyncio.wait_for(event.wait(), timeout=max(wait, 0.01))
            except asyncio.TimeoutError:
                pass
        for index in sorted(decided):
            if recorded and items[index].interruption_id in self._announced:
                continue  # pre-review F4-1: announced before the run's process stopped
            await self._emit_approval(EventType.APPROVAL_DECIDED, _decided(items[index], decided[index]),
                                      items[index].node_id)
        return decided

    async def _emit_approval(self, event_type: str, payload: dict[str, Any], node_id: str | None) -> None:
        """An approval event, with the node id as task_id, on this run's stream and, for a
        run beneath another, on its top-level run's stream (FR-120)."""
        await self._control.store(self._events.emit, event_type, payload, task_id=node_id)
        if self._emit_top is not None:
            await self._emit_top(event_type, payload, node_id)

    async def _cancel_approvals(self, approvals: dict[int, RunInterruption], resumed: Any = None) -> None:
        """FR-116: each recorded interruption of the turn not yet decided is decided
        cancel, and of a resumed turn each it found pending (M58). A store that refuses --
        one decided already -- leaves it as it is; the cancellation goes on."""
        if self._interruptions is None:
            return
        from datetime import datetime, timezone

        from .interruptions import InterruptionDecision

        # never recorded: no expiry
        targets = [(i.interruption_id, i.tenant_id, i.project_id) for i in approvals.values() if i.expires_at is not None]
        if resumed is not None:
            known = {t[0] for t in targets}
            targets += [(i, resumed.tenant_id, resumed.project_id) for i in resumed.pending if i not in known]
        store = self._interruptions()
        for interruption_id, tenant_id, project_id in targets:
            try:
                await self._control.store(store.append_decision, InterruptionDecision(
                    decision_id=str(uuid.uuid4()), interruption_id=interruption_id, tenant_id=tenant_id,
                    project_id=project_id, decision="reject", source="cancel",
                    decided_at=datetime.now(timezone.utc)), **self._owned())
            except Exception:  # noqa: BLE001 - decided already, or the store refused: the cancellation decides
                pass

    def _price(self, request: ModelRequest, usage: Usage) -> Decimal | None:
        """One call's cost, or None. The pricer is the caller's, so it is
        guarded: accounting never fails a run (NFR-11)."""
        if self._cost_of is None:
            return None
        try:
            return self._cost_of(request, usage)
        except Exception:  # noqa: BLE001
            return None

    # NOTE ON RETRY (FR-15): the loop does not retry.
    #
    # It used to, as a "backstop" for a client that does not retry -- but the
    # adapter retries too, and the two layers multiplied: 3 outer attempts times
    # 3 inner ones meant 9 HTTP calls where FR-15 permits 3. Neither layer knew
    # about the other and both were on by default.
    #
    # Retry belongs to the ModelClient, because that is where ModelTimeout and
    # ModelRateLimited are classified in the first place and where FR-15's
    # numbers live. A client that chooses not to retry is making a policy
    # decision the loop must not silently override.


def sent_model(request: ModelRequest, recorded: str | None) -> str | None:
    """The model a request was sent with (FR-57, FR-30): the text model_settings names, which a
    before_model hook may have changed, or else the run's recorded model (FR-32).

    One function decides it for ModelCalled.model and for the call's price alike, so the two
    cannot name different models. Before round 2 the event accepted only an exact str while
    the price accepted any, and a StrEnum member was recorded as the run's model but priced as
    the one it named (M14 review round 1, C2). A str subclass is the text it holds, as a client
    sends it on the wire; a value that is not non-empty text names no model.
    """
    settings = getattr(request, "model_settings", None)
    named = settings.get("model") if isinstance(settings, dict) else None
    if isinstance(named, str):
        text = named if type(named) is str else str.__getitem__(named, slice(None))
        if text:
            return text
    return recorded


def _recordable(model: str | None) -> str | None:
    """A model name as ModelCalled records it: one no column can hold is unknown, never
    replaced by another model's name."""
    return model if model is None or unstorable_reason(model) is None else None


def _copied(value: Any) -> Any:
    """A deep copy of what a recording keeps, or the value itself when it cannot be copied."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - recorded as it is rather than failing the run
        return value


def _settled(outcomes: dict[int, ToolExecutionOutcome], count: int) -> list[ToolExecutionOutcome]:
    """Each call's outcome in issue order. By here every call has a Completed or Failed
    outcome: one that required approval ran, was rejected, or was cancelled (FR-114)."""
    results = []
    for index in range(count):
        outcome = outcomes[index]
        if isinstance(outcome, (Completed, Failed)):
            results.append(outcome)
        else:  # pragma: no cover - the loop settles every approval before its results
            raise AssertionError(
                f"ToolExecutor returned {type(outcome).__name__} with no result; "
                "only Completed and Failed carry one"
            )
    return results


def _rejection_text(decision: Any) -> str:
    """FR-114: what a rejected call returns to the model."""
    if decision.source == "expiry":
        return "approval expired"
    return f"rejected: {decision.message}" if decision.message else "rejected"


def _requested(item: RunInterruption) -> dict[str, Any]:
    """ApprovalRequested: the interruption, never the arguments (FR-114)."""
    return {"interruption": item.interruption_id, "tool_call_id": item.tool_call_id, "tool_name": item.tool_name,
            "agent_id": item.agent_id, "node_id": item.node_id, "trigger": item.trigger,
            "expires_at": _when(item.expires_at)}


def _when(at: Any) -> str | None:
    """An interruption's expiry as an event carries it: as stored, ISO 8601 (FR-192)."""
    return None if at is None else at.isoformat()


def _decided(item: RunInterruption, decision: Any) -> dict[str, Any]:
    principal = decision.principal
    return {"interruption": item.interruption_id, "tool_call_id": item.tool_call_id, "tool_name": item.tool_name,
            "decision": decision.decision, "source": decision.source,
            "decided_by": None if principal is None else (principal.user_principal or principal.service_principal)}


async def _wait_all_or_cancel(tasks: list[asyncio.Future[Any]]) -> None:
    """Wait for every task. If one ends by raising or by being cancelled, or this
    wait is itself cancelled, cancel the rest and return only once every one has
    finished, then raise (FR-44).

    The executor's boundary is total over Exception, so only a BaseException,
    CancelledError included, ends a task this way. The wait wakes on every
    completion because asyncio.wait(FIRST_EXCEPTION) does not wake for a task
    that ends cancelled: M11 review round 1 (R1) found the siblings of a call that
    raised CancelledError running on to their own end, without bound for a tool
    with no timeout, and still running after the run had failed.
    """
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.cancelled():
                    raise asyncio.CancelledError()
                error = task.exception()
                if error is not None:
                    raise error
    except BaseException:
        await _cancel_and_wait(pending)
        raise


async def _cancel_and_wait(tasks: set[asyncio.Future[Any]]) -> None:
    """Cancel `tasks` and return only once every one of them has finished.

    A further cancellation of this wait is absorbed rather than obeyed. Obeying
    it ended the run while its cancelled calls were still cleaning up (R2); the
    exception already on its way out is raised as soon as they finish.
    """
    for task in tasks:
        task.cancel()
    remaining = {task for task in tasks if not task.done()}
    while remaining:
        try:
            await asyncio.wait(remaining)
        except asyncio.CancelledError:
            pass
        remaining = {task for task in remaining if not task.done()}


def schema_problem(text: str | None, schema: dict[str, Any]) -> str | None:
    """Why `text` is not a JSON document matching `schema`, or None when it is.

    Total by intent: this runs on the path that ends a run, and a checker that can
    raise would fail a node for its own reasons rather than the model's (FR-71).
    """
    if text is None:
        return "the answer was empty"
    try:
        document = json.loads(text)
    except Exception as exc:  # noqa: BLE001 - whatever cannot be read is not the schema
        return f"it is not JSON ({type(exc).__name__})"
    try:
        jsonschema.validate(document, schema)
    except jsonschema.ValidationError as exc:
        where = "/".join(str(part) for part in exc.absolute_path)
        return f"{exc.message}{f' at {where}' if where else ''}"
    except Exception as exc:  # noqa: BLE001 - a schema that cannot judge judges nothing
        return f"the schema could not be applied ({type(exc).__name__})"
    return None


def _stop(value: str | None) -> StopReason:
    """A stored ModelCalled's stop reason (FR-204); one this version does not know is a finished stop."""
    try:
        return StopReason(value)
    except ValueError:
        return StopReason.END_TURN


def _outcome(meter: RunMeter, output: str | None, turns: int, **fields: Any) -> LoopOutcome:
    """An outcome carrying the meter's totals, so no exit reports its own."""
    return LoopOutcome(output, meter.usage, turns, cost_usd=meter.cost_usd, **fields)
