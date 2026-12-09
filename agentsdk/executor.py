"""The tool-call lifecycle (FR-5, FR-44, LLD 3.5).

Nine steps, fixed order:

    1 resolve  2 validate  3 permission  4 approval (stub)  5 before_tool
    6 execute  7 assign provenance  8 after_tool  9 emit ToolCalled

INVARIANT: a call that fails validation never reaches the permission check, and
a denied call never reaches execution. That ordering is the difference between
"we checked" and "we checked in time", so it is asserted in the tests rather
than trusted to code reading.

Since M11 the steps are also reachable as two halves: `prepare` runs 1 to 5 and
`run_prepared` runs 6 to 9, because a parallel batch prepares every one of its
calls before any of them executes (FR-44). `execute` is the two halves in a row,
which is the lifecycle it always was. Each half is a total boundary of its own.

A failed tool call is a normal turn outcome, not a run failure: every failure
below still produces a ToolResult with is_error=True so the model sees it and
can react on its next turn (LLD 4.2, 4.3).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import inspect
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import jsonschema

from .errors import (
    OutcomeUnknown,
    WorkspaceLost,
    ToolApprovalCheckFailed,
    ToolApprovalRejected,
    ToolBlocked,
    ToolCancelled,
    ToolError,
    ToolExecutionError,
    ToolNotFound,
    ToolPermissionDenied,
    ToolTimeout,
    ToolValidationError,
    WorkspaceRefused,
    describe_exception,
)
from .hooks import HookAction, RuntimeHook
from .identity import PrincipalContext
from .outcomes import ApprovalRequired, Completed, Failed, InterruptionKind, RunInterruption, ToolExecutionOutcome
from .permissions import PermissionChecker
from .primitives import (
    ContentProvenance,
    Origin,
    ToolCall,
    ToolResult,
    checked_provenance,
    unstorable_reason,
)


# FR-203 (M59): the idempotency key of the call being prepared or run, set by the run's loop around
# each call (a batch's tasks copy it when created) and read here and by the MCP client. Unset for a
# ToolExecutor driven without the loop, whose calls carry none.
CALL_KEY: ContextVar[str | None] = ContextVar("agentsdk_call_key", default=None)
_KEY_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "agentsdk:idempotency-key:v1")


def idempotency_key(run_id: str, number: int, position: int) -> str:
    """FR-203: a call's key, from its run, its assistant message's number (sequence_no on Postgres, its
    1-based place in the history in memory) and its 0-based position among that message's calls."""
    return str(uuid.uuid5(_KEY_NAMESPACE, f"{run_id}/{number}/{position}"))
from .timings import elapsed_ms, now_ns, wall_clock
from .tools import DEFAULT_MAX_OUTPUT_CHARS, ApprovalPolicy, ApprovedCall, Tool, ToolOutput, ToolRegistry


@dataclass
class _CallState:
    """How far one call got, for the paths that must know.

    `ran` is set the moment the implementation is invoked. A failure after that
    point -- the tool raised, timed out, returned something unstorable, or a hook
    broke afterwards -- may carry what the tool read in its error text, so the
    error keeps the tool's declared provenance (FR-40). Before it, the executor
    wrote every byte of the error itself. The last-resort handlers read this
    too, which is why it is state rather than an argument.
    """

    tool: Tool | None = None
    ran: bool = False
    # FR-57: when step 6 was asked for, the wait from then until the call's slots were
    # granted, and when step 6 began. A call that never reaches step 6 records None and 0.
    received_ns: int | None = None
    queued_ms: float = 0.0
    started_at: str | None = None
    started_ns: int | None = None
    # FR-211 (M63): the step entered last, which a failure takes as its stage, and the call after its
    # before_tool hook, once step 5 produced one.
    stage: str = "resolve"
    call: ToolCall | None = None


@dataclass
class PreparedCall:
    """A call that has passed steps 1 to 5 and waits for step 6 (FR-44).

    `issued` is the call the model issued, which a last-resort failure answers,
    as it always did; `tool_call` is the call that runs, which a before_tool hook
    may have replaced; `tool` is the tool step 1 resolved, whose name selects
    the call's slots.
    """

    issued: ToolCall
    tool_call: ToolCall
    tool: Tool
    state: _CallState
    # FR-118 (M31): the request a person approved, for a call that required approval.
    approved: ApprovedCall | None = None


def _with_approved(fn: Any, arguments: dict[str, Any], approved: ApprovedCall | None) -> dict[str, Any]:
    """FR-118: the call's arguments, plus the approved request for a tool that declares a
    parameter annotated ApprovedCall. It overrides anything a model sent under that name."""
    try:
        parameters = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return arguments
    for parameter in parameters:
        annotation = parameter.annotation
        named = isinstance(annotation, str) and "ApprovedCall" in annotation
        typed = annotation is ApprovedCall
        if named or typed:
            return {**arguments, parameter.name: approved}
    return arguments


def _with_scope(fn: Any, arguments: dict[str, Any], scope: Any) -> dict[str, Any]:
    """FR-76: the call's arguments, plus the run's scope for a tool that declares a
    parameter annotated RunScope (or ToolScope). The scope overrides anything a
    model sent under that name, so a model cannot hand a tool another run.
    A tool that declares none is called exactly as before."""
    if scope is None:
        return arguments
    try:
        parameters = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return arguments
    for parameter in parameters:
        annotation = parameter.annotation
        named = isinstance(annotation, str) and annotation.rsplit(".", 1)[-1] in ("RunScope", "ToolScope")
        typed = isinstance(annotation, type) and annotation.__name__ in ("RunScope", "ToolScope")
        if named or typed:
            return {**arguments, parameter.name: scope}
    return arguments


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        permission_checker: PermissionChecker,
        hook: RuntimeHook | None = None,
        emit: Callable[[str, dict[str, Any]], Any] | None = None,
        scope: Any = None,
    ) -> None:
        self._registry = registry
        # FR-76: what a tool that declares a RunScope parameter receives. None
        # outside a run, where such a tool is called exactly as before.
        self._scope = scope
        self._permissions = permission_checker
        self._hook = hook or RuntimeHook()
        # Event emission is injected: ToolExecutor must not know what a
        # RunEvent store is. Wired up for real in M5.
        self._emit = emit or (lambda event_type, payload: None)

    async def execute(
        self,
        tool_call: ToolCall,
        principal_context: PrincipalContext | None = None,
    ) -> ToolExecutionOutcome:
        """Total boundary: a tool call always yields an outcome, never a raise.

        The steps below guard the failures they can name, but naming them all is
        the approach this project already abandoned once (see the ModelClient
        boundary decision). Anything unforeseen -- a hook that raises, a
        malformed input_schema, a registry that misbehaves -- becomes
        Failed(ToolExecutionError) so the loop keeps its own promise of a
        terminal status. BaseException passes through as control flow.
        """
        prepared = await self.prepare(tool_call, principal_context)
        if not isinstance(prepared, PreparedCall):
            return prepared
        return await self.run_prepared(prepared)

    async def prepare(
        self,
        tool_call: ToolCall,
        principal_context: PrincipalContext | None = None,
    ) -> PreparedCall | ToolExecutionOutcome:
        """Steps 1 to 5: the call, ready for step 6, or the outcome of a call that
        stopped before it. Total, as execute is."""
        state = _CallState()
        try:
            return await self._prepare(tool_call, principal_context, state)
        except Exception as exc:  # noqa: BLE001
            return await self._failed(
                tool_call, ToolExecutionError(describe_exception(exc)), state
            )

    async def run_prepared(
        self,
        prepared: PreparedCall,
        slot: Callable[[str], Any] | None = None,
    ) -> ToolExecutionOutcome:
        """Steps 6 to 9, holding the call's slots (FR-44). Total, as execute is.

        `slot(tool_name)` gives an async context manager entered immediately
        before step 6 and left after step 9. Waiting for it is no part of the
        tool's timeout, and until it is granted the tool has not run, so an error
        before then is still wholly the executor's own (FR-40).
        """
        # FR-57: the executor receives the call for step 6 here; it waits from now until
        # its slots are granted.
        prepared.state.received_ns = now_ns()
        prepared.state.stage = "ready"  # FR-211: passed steps 1 to 5; a slot failure is `ready`
        try:
            async with slot(prepared.tool.name) if slot is not None else contextlib.nullcontext():
                prepared.state.queued_ms = elapsed_ms(prepared.state.received_ns)
                try:
                    return await self._run(prepared)
                except Exception as exc:  # noqa: BLE001
                    return await self._failed(
                        prepared.issued, ToolExecutionError(describe_exception(exc)), prepared.state
                    )
        except Exception as exc:  # noqa: BLE001 - a slot that could not be taken or left
            return await self._failed(
                prepared.issued, ToolExecutionError(describe_exception(exc)), prepared.state
            )

    async def cancelled(self, item: PreparedCall | ToolCall) -> Failed:
        """The result of a call its run's cancellation left unfinished (FR-50).

        Every call of a response the run had begun to execute is paired with a
        result, and its ToolCalled event is emitted, so the recorded conversation
        stays well formed. A call that reached step 6 carries its tool's declared
        provenance, as every error after a tool ran does (DECISION-ea6e1daf); one
        that did not -- still waiting for a slot, or never prepared -- carries the
        executor's own. Total, like _failed, which it is.
        """
        if isinstance(item, PreparedCall):
            return await self._failed(
                item.issued,
                ToolCancelled("the run was cancelled before this tool call finished"),
                item.state,
            )
        return await self._failed(
            item, ToolCancelled("the run was cancelled before this tool call started"), _CallState()
        )

    async def _prepare(
        self,
        tool_call: ToolCall,
        principal_context: PrincipalContext | None,
        state: _CallState,
    ) -> PreparedCall | ToolExecutionOutcome:
        issued = tool_call

        # --- 1. resolve -----------------------------------------------------
        try:
            tool = self._registry.get(tool_call.name)
        except ToolNotFound as exc:
            return await self._failed(tool_call, exc, state)
        # Set before the block below, so a refusal there carries the tool's labels, as the same
        # refusal at the sink does (M34 round 2 review).
        state.tool = tool
        # FR-127 (M34): a registry that can block a tool its model was shown -- a run's MCP view,
        # whose server changed it since -- says so here. Asked of the connection as it is now;
        # an answer that cannot be had blocks the call (NFR-36).
        blocked = getattr(self._registry, "blocked", None)
        if blocked is not None:
            try:
                reason = await blocked(tool_call.name)
            except Exception as exc:  # noqa: BLE001 - fail closed
                reason = f"{tool_call.name} could not be checked against the catalog: {type(exc).__name__}"
            if reason is not None:
                return await self._failed(tool_call, ToolBlocked(reason), state)

        # --- 2. validate arguments ------------------------------------------
        state.stage = "validate"
        # Must precede the permission check: an unparseable call is rejected on
        # its shape, before any policy question is even asked.
        #
        # Undecodable arguments fail here explicitly rather than arriving as {}
        # and being waved through by any schema without required properties.
        if tool_call.arguments_error is not None:
            return await self._failed(
                tool_call,
                ToolValidationError(
                    f"could not decode tool arguments: {tool_call.arguments_error}"
                ),
                state,
                tool_reached=False,
            )
        try:
            if tool.spec.result_provenance.origin is Origin.MCP_RESOURCE:
                # FR-125 (M33): a server's schema, so checked in a process of its own, ended at a
                # deadline: validating against one can take time exponential in what the server
                # chose, and Python's `re` holds the GIL, so no thread here would contain it.
                from .mcp import validate_untrusted

                invalid, unreadable = await asyncio.to_thread(
                    validate_untrusted, tool_call.arguments, tool.spec.input_schema)
                if invalid is not None:
                    raise jsonschema.ValidationError(invalid)
                if unreadable is not None:
                    raise jsonschema.SchemaError(unreadable)
            else:
                jsonschema.validate(tool_call.arguments, tool.spec.input_schema)
        except jsonschema.ValidationError as exc:
            return await self._failed(
                tool_call, ToolValidationError(exc.message), state, tool_reached=False
            )
        except jsonschema.SchemaError as exc:
            # The TOOL's schema is invalid, not the model's arguments -- a typo
            # in a ToolSpec, which is a developer error rather than a model one.
            # It still must not crash the run: the model sees an error result
            # and can try something else, and the operator sees the reason.
            return await self._failed(
                tool_call,
                ToolValidationError(
                    f"tool {tool_call.name!r} has an invalid input_schema: {exc.message}"
                ),
                state,
                tool_reached=False,
            )

        # --- 3. permission check --------------------------------------------
        state.stage = "permission"
        result = self._permissions.check(tool_call, principal_context)
        if not result.allowed:
            return await self._failed(
                tool_call, ToolPermissionDenied(result.reason), state, tool_reached=False
            )

        # --- 4. approval ------------------------------------------------------
        # Decided below, after step 5 (FR-113): a hook may itself require approval, and
        # the request must describe the call as it would run, a hook's MODIFY included.

        # --- 5. before_tool hook ----------------------------------------------
        state.stage = "hook"
        outcome = self._hook.before_tool(tool_call)
        if outcome.action is HookAction.REJECT:
            return await self._failed(
                tool_call, ToolPermissionDenied(outcome.reason or "rejected by hook"), state
            )
        if outcome.action is HookAction.MODIFY and outcome.replacement is not None:
            tool_call = outcome.replacement

        state.call, state.stage = _kept(tool_call), "approval"
        prepared = PreparedCall(issued=issued, tool_call=tool_call, tool=tool, state=state)
        try:
            interruption = await self._approval(prepared, outcome.action is HookAction.REQUIRE_APPROVAL)
        except Exception as exc:  # noqa: BLE001 - whatever cannot be decided fails the call
            return await self._failed(
                issued, ToolApprovalCheckFailed(describe_exception(exc)), state, tool_reached=False
            )
        state.call = _kept(prepared.tool_call)  # the approved copy, for one that requires approval
        if interruption is not None:
            return ApprovalRequired(interruption=interruption, prepared=prepared)
        state.stage = "ready"
        return prepared

    async def _approval(self, prepared: PreparedCall, hooked: bool) -> RunInterruption | None:
        """FR-113: the interruption a call requires, or None. The first source that applies
        is its trigger: the tool's declared policy, its predicate over the arguments, then
        the hook. The request is checked storable before any store sees it, and the loop
        sets its times and records it (FR-114)."""
        tool, call = prepared.tool, prepared.tool_call
        trigger = None
        if tool.spec.approval_policy is ApprovalPolicy.REQUIRE_APPROVAL:
            trigger = "policy"
        elif tool.needs_approval is not None:
            flagged = tool.needs_approval(copy.deepcopy(call.arguments))
            if inspect.isawaitable(flagged):
                flagged = await flagged
            # Fail closed (M30 review caveat 2): an answer that is not a bool is not a no.
            if type(flagged) is not bool:
                raise ValueError(f"needs_approval must answer True or False, got {flagged!r}")
            if flagged:
                trigger = "predicate"
        if trigger is None and hooked:
            trigger = "hook"
        if trigger is None:
            return None
        scope = self._scope
        # What runs is exactly what was approved (M30 review caveat 1): the arguments are
        # copied once, deeply, and the call runs that copy; the request holds another, so
        # neither a hook keeping its replacement nor a reader of the record can change it.
        frozen = copy.deepcopy(call.arguments)
        prepared.tool_call = dataclasses.replace(call, arguments=frozen)
        call = prepared.tool_call
        request: dict[str, Any] = {
            "tool": tool.spec.name, "arguments": copy.deepcopy(frozen), "risk_class": tool.spec.risk_class.value,
            "agent_id": getattr(scope, "agent_id", None), "node_id": getattr(scope, "node_id", None),
            "trigger": trigger,
        }
        # FR-128 (M34): an MCP tool's request names its server and the version asked about --
        # the tool hash a standing decision is bound to, and its description as accepted.
        configuration = tool.spec.configuration or {}
        if "mcp_server" in configuration:
            request.update(alias=configuration["mcp_server"], tool_hash=configuration["tool_hash"],
                           description=tool.spec.description)
        if tool.describe is not None:
            described = await tool.describe(copy.deepcopy(frozen))
            if not isinstance(described, dict):
                raise ValueError(f"describe must return a JSON object, got {type(described).__name__}")
            request["describe"] = described
        reason = unstorable_reason(request)
        if reason is not None:
            raise ValueError(f"the approval request cannot be stored: {reason}")
        run_id = getattr(scope, "run_id", None) or ""
        interruption = RunInterruption(
            kind=InterruptionKind.TOOL_APPROVAL, run_id=run_id, request_payload=request,
            tool_call_id=prepared.issued.id, tenant_id=getattr(scope, "tenant_id", None),
            project_id=getattr(scope, "project_id", None),
            top_run_id=getattr(scope, "ledger_run_id", None) or run_id or None,
            node_id=getattr(scope, "node_id", None), tool_name=tool.spec.name,
            agent_id=getattr(scope, "agent_id", None) or "unknown", trigger=trigger,
        )
        prepared.approved = ApprovedCall(interruption_id=interruption.interruption_id, request=copy.deepcopy(request))
        return interruption

    async def resumed(self, call: ToolCall, interruption_id: str | None = None,
                      request: dict[str, Any] | None = None, started: bool = False) -> PreparedCall | Failed:
        """FR-197 (M57): a prepared call of a paused turn, ready for step 6 again. `call` is its
        post-hook call as recorded; only step 1 runs again -- resolved by name and, for an MCP tool,
        checked against the catalog -- so no before_tool hook runs twice. An approved MCP call whose
        tool's hash is no longer the one approved is blocked (NFR-36). FR-203 (M59): a `started` call
        that cannot be resolved again may have run, so it is OutcomeUnknown -- one result, one ToolCalled."""
        state = _CallState(call=_kept(call))  # FR-211: its post-hook call as recorded
        try:
            tool = self._registry.get(call.name)
        except ToolNotFound as exc:
            return await (self.outcome_unknown_call(call, recorded=True) if started else self._failed(call, exc, state))
        state.tool = tool
        blocked = getattr(self._registry, "blocked", None)
        reason = None
        if blocked is not None:
            try:
                reason = await blocked(call.name)
            except Exception as exc:  # noqa: BLE001 - fail closed
                reason = f"{call.name} could not be checked against the catalog: {type(exc).__name__}"
        approved_hash = (request or {}).get("tool_hash")
        if reason is None and approved_hash is not None \
                and (tool.spec.configuration or {}).get("tool_hash") != approved_hash:
            reason = f"{call.name} changed since this call was approved"
        if reason is not None:
            return await (self.outcome_unknown_call(call, recorded=True) if started
                          else self._failed(call, ToolBlocked(reason), state))
        # FR-211: one awaiting its decision is at step 4; any other passed steps 1 to 5.
        state.stage = "approval" if interruption_id is not None else "ready"
        approved = None if interruption_id is None else ApprovedCall(interruption_id=interruption_id,
                                                                     request=copy.deepcopy(request or {}))
        return PreparedCall(issued=call, tool_call=call, tool=tool, state=state, approved=approved)

    async def outcome_unknown(self, prepared: PreparedCall) -> Failed:
        """FR-198 (M57): a call started before its run's process stopped, of a tool not idempotent."""
        return await self._failed(prepared.issued, OutcomeUnknown(
            "this call was started before the run's process stopped; it may or may not have happened"),
            prepared.state, tool_reached=False)

    async def outcome_unknown_call(self, call: ToolCall, recorded: bool = False) -> Failed:
        """FR-203 (M59): a started MCP call whose tool is not connected when its run resumes: it may have
        run, and nothing here can run it again. FR-211: `recorded` when `call` is its post-hook call as its
        turn record holds it, so its hash is taken; else it has none."""
        return await self._failed(call, OutcomeUnknown(
            "this call was started before the run's process stopped; it may or may not have happened"),
            _CallState(call=call if recorded else None), tool_reached=False)

    async def workspace_lost(self, prepared: PreparedCall) -> Failed:
        """FR-199 (M57): a prepared call of a workspace tool whose run's workspace was lost."""
        return await self._failed(prepared.issued, WorkspaceLost(
            "this run's workspace was lost while it was stopped: a new one was started, and this call did not run"),
            prepared.state, tool_reached=False)

    async def check_failed(self, prepared: PreparedCall, reason: str) -> Failed:
        """FR-113, NFR-30: a call that requires approval but whose interruption could not
        be recorded fails, never reaching step 6."""
        return await self._failed(prepared.issued, ToolApprovalCheckFailed(reason), prepared.state, tool_reached=False)

    async def rejected(self, prepared: PreparedCall, text: str, source_uri: str) -> Failed:
        """FR-114: the result of a call whose approval was rejected, expired or refused by a
        standing decision. It never reached step 6. Its text is the decision's, labelled by
        that decision with the SDK's own trust: a principal wrote it, not the model."""
        result = ToolResult(
            tool_call_id=prepared.issued.id, content=text,
            provenance=ContentProvenance.internal_tool(source_uri), is_error=True,
        )
        await self._safe_emit(
            {
                "tool_call_id": prepared.issued.id,
                "name": prepared.issued.name,
                "is_error": True,
                "error_type": ToolApprovalRejected.__name__,
                "original_length": len(text),
                "truncated": False,
                **_timings(prepared.state),
            }
        )
        return Failed(error=ToolApprovalRejected(text), result=result, stage="approval", call=prepared.state.call)

    async def _run(self, prepared: PreparedCall) -> ToolExecutionOutcome:
        tool_call, tool, state = prepared.tool_call, prepared.tool, prepared.state

        # --- 6. execute --------------------------------------------------------
        state.ran = True
        state.started_at, state.started_ns = wall_clock(), now_ns()
        state.stage = "ran"  # FR-211: the tool's own code is invoked
        try:
            value = await self._invoke(tool, tool_call.arguments, prepared.approved, tool_call.id)
        except asyncio.TimeoutError:
            return await self._failed(
                tool_call, ToolTimeout(f"tool {tool_call.name!r} exceeded its timeout"), state
            )
        except ToolBlocked as exc:
            # FR-127 (M34): refused as the call left for its server -- the same refusal as step 1's,
            # for a call whose tool changed while it waited (an approval, a slot). FR-211: not begun.
            state.stage = "ready"
            return await self._failed(tool_call, exc, state)
        except WorkspaceRefused as exc:
            # FR-144: a workspace past a bound refuses by name, which the model reads.
            return await self._failed(tool_call, exc, state)
        except _Unbindable as exc:
            # M63 r1 N1: arguments the tool's own signature cannot take -- its code was never entered.
            state.stage = "ready"
            return await self._failed(tool_call, ToolExecutionError(str(exc)), state)
        except Exception as exc:  # noqa: BLE001 - any tool failure is a tool error
            return await self._failed(tool_call, ToolExecutionError(str(exc)), state)

        # --- 7. assign provenance ----------------------------------------------
        source, taken_in = None, ()
        if isinstance(value, ToolOutput):
            source, taken_in, value = value.source_uri, value.taken_in, value.content
            if not isinstance(taken_in, (tuple, list)) or not all(
                isinstance(p, ContentProvenance) for p in taken_in
            ):
                return await self._failed(
                    tool_call,
                    ToolExecutionError(f"tool {tool_call.name!r} returned taken_in that is not ContentProvenance"),
                    state,
                )
        if isinstance(source, str):
            # The text it holds, read with str's own methods: a subclass decides
            # its own truthiness and length (FR-47, KNOWLEDGE-739aca22).
            source = _exact(source)
        content = value if isinstance(value, str) else repr(value)
        # A tool's own output reaches the same JSONB column the model's does, so
        # it can diverge the same way: a tool returning a NUL completed in
        # memory and failed the run against Postgres. It becomes an ordinary
        # tool error instead -- the mechanism this executor already has for
        # "the tool produced something unusable" -- so the run continues and
        # the model is told, identically on both backends.
        unstorable = unstorable_reason(content)
        if unstorable is not None:
            return await self._failed(
                tool_call,
                ToolExecutionError(
                    f"tool {tool_call.name!r} returned a result that cannot be stored: "
                    f"{unstorable}"
                ),
                state,
            )
        # The tool's declared labels (FR-40); undeclared, internal_tool as before.
        provenance = tool.spec.result_provenance.for_source(
            source if isinstance(source, str) and source else tool.spec.schema_hash()
        ).taking_in(*taken_in)
        tool_result = ToolResult(
            tool_call_id=tool_call.id,
            content=content,
            provenance=provenance,
        )

        # --- 8. after_tool hook -------------------------------------------------
        after = self._hook.after_tool(tool_result)
        modified = after.action is HookAction.MODIFY and after.replacement is not None
        returned = after.replacement if modified else tool_result
        # What the hook leaves to be returned is shaped by caller code -- a
        # replacement, or the result the hook was handed, which it can change in
        # place -- so it is checked as if it were built here. Round 1 (C4) found
        # anything that was not a ToolResult passing uncapped; round 2 found a
        # ToolResult passing with values set past its constructor
        # (object.__setattr__, or a subclass without __post_init__): a NUL that
        # failed the run on Postgres, and an id for another call. Only a
        # ToolResult answering this call is accepted, and it is rebuilt through
        # the constructors, which apply the storability rule step 7 applies.
        if not isinstance(returned, ToolResult):
            return await self._failed(
                tool_call,
                ToolExecutionError(
                    "the after_tool hook replaced the result with something that is not a ToolResult"
                ),
                state,
            )
        # Each field is read exactly once, into a local that is then checked and
        # is the only thing used. Round 3 checked is_error on one read and built
        # the result from a second, and a result built past its constructor can
        # answer every read differently (rejected, KNOWLEDGE-96063b68).
        answers = returned.tool_call_id
        content = returned.content
        provenance = checked_provenance(returned.provenance)
        is_error = returned.is_error
        if type(answers) is not str or not str.__eq__(answers, tool_call.id) or type(is_error) is not bool:
            return await self._failed(
                tool_call,
                ToolExecutionError(
                    "the after_tool hook returned a result for another call, or one whose is_error is not a bool"
                ),
                state,
            )
        if isinstance(provenance, str):  # the reason it cannot be provenance
            return await self._failed(tool_call, ToolExecutionError(provenance), state)
        tool_result = ToolResult(
            tool_call_id=tool_call.id,
            content=_text(content),
            provenance=provenance,
            is_error=is_error,
        )

        # The cap applies to what is returned, so it comes after the hook: a
        # substitution is capped too, and a redacting hook sees the whole text
        # before any of it is cut (KNOWLEDGE-294f2901).
        content, original_length, truncated = _cap(tool_result.content, tool.spec.max_output_chars)
        if truncated:
            tool_result = dataclasses.replace(tool_result, content=content)

        # --- 9. emit ------------------------------------------------------------
        await self._safe_emit(
            {
                "tool_call_id": tool_call.id,
                "name": tool_call.name,
                # The state of what is returned: a replacement may be an error,
                # or be made one by its constructor (M10 review round 2, caveat 3).
                "is_error": tool_result.is_error,
                "original_length": original_length,
                "truncated": truncated,
                **_timings(state),
            }
        )
        return Completed(result=tool_result, stage="ran", call=state.call)

    async def _safe_emit(self, payload: dict[str, Any]) -> None:
        """Telemetry must never be able to fail the thing it observes.

        `emit` is caller-supplied, and it is called from inside the failure path
        below -- an exception there would escape the total boundary through the
        one route the boundary cannot catch.

        It may return an awaitable, and the Runner's does. Persisting ToolCalled
        is a store write, and before M7 round 1 this was the one store write
        still made ON the event loop after every other had been moved off it:
        the executor called its sink synchronously, so the Runner could not
        offload it. The executor cannot know whether its sink does I/O, so it
        awaits whatever it is handed -- the rule _invoke already applies to
        tools, for the same reason.
        """
        key = CALL_KEY.get()
        if key is not None and "tool_call_id" in payload:
            payload = {**payload, "idempotency_key": key}  # FR-203 (M59)
        try:
            outcome = self._emit("ToolCalled", payload)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # noqa: BLE001
            pass

    async def _invoke(self, tool: Any, arguments: dict[str, Any], approved: ApprovedCall | None = None,
                      call_id: str | None = None) -> Any:
        # FR-133 (M36): a tool's scope names the call it was handed to.
        scope = self._scope
        if (call_id is not None and dataclasses.is_dataclass(scope)
                and any(f.name == "tool_call_id" for f in dataclasses.fields(scope))):
            scope = dataclasses.replace(scope, tool_call_id=call_id)
            if CALL_KEY.get() is not None and any(f.name == "idempotency_key" for f in dataclasses.fields(scope)):
                scope = dataclasses.replace(scope, idempotency_key=CALL_KEY.get())  # FR-203 (M59)

        async def _run() -> Any:
            # Await whatever is awaitable rather than inspecting the callable:
            # iscoroutinefunction() is False for a wrapper or a class with an
            # async __call__, which would silently return an un-awaited
            # coroutine as if it were the tool's result.
            kwargs = _with_approved(tool.fn, _with_scope(tool.fn, arguments, scope), approved)
            _bindable(tool.fn, kwargs)
            value = tool.fn(**kwargs)
            if inspect.isawaitable(value):
                value = await value
            return value

        # Sync tools run inline. Phase 5's sandbox is what moves genuinely
        # blocking work off the loop; a thread pool here would only hide it.
        # FR-195: the call's bound, which no claim lease taken inside it is renewed past.
        from .claimlock import within

        with within(tool.spec.timeout_seconds):
            if tool.spec.timeout_seconds is None:
                return await _run()
            return await asyncio.wait_for(_run(), timeout=tool.spec.timeout_seconds)

    async def _failed(
        self,
        tool_call: ToolCall,
        error: ToolError,
        state: _CallState,
        tool_reached: bool = True,
    ) -> Failed:
        """Every failure still yields a ToolResult, so the model sees the error.

        Reached from the last-resort handlers, so it must not raise: what it
        reads off the tool is read under a guard.
        """
        provenance = ContentProvenance.executor_error(type(error).__name__)
        cap = DEFAULT_MAX_OUTPUT_CHARS
        try:
            if state.tool is not None:
                cap = state.tool.spec.max_output_chars
                # An MCP tool's schemas are its server's, so any failure of it may quote what
                # the server chose, before it ran too (M33 round 6, NFR-35).
                if state.ran or state.tool.spec.result_provenance.origin is Origin.MCP_RESOURCE:
                    # The tool ran, so this text may carry what it read (M8
                    # review caveat 3): the declared labels apply. The bytes are
                    # still the executor's rendering, so the source stays its
                    # error URN.
                    provenance = state.tool.spec.result_provenance.for_source(
                        provenance.source_uri_or_hash
                    )
        except Exception:  # noqa: BLE001 - a registry may hand back anything
            provenance = ContentProvenance.executor_error(type(error).__name__)
            cap = DEFAULT_MAX_OUTPUT_CHARS
        content, original_length, truncated = _cap(describe_exception(error), cap)
        result = ToolResult(
            tool_call_id=tool_call.id,
            content=content,
            provenance=provenance,
            is_error=True,
        )
        await self._safe_emit(
            {
                "tool_call_id": tool_call.id,
                "name": tool_call.name,
                "is_error": True,
                "error_type": type(error).__name__,
                "original_length": original_length,
                "truncated": truncated,
                **_timings(state),
            }
        )
        # FR-211: the stage of the step entered last, or the error's own.
        stage = _STAGE_OF_ERROR.get(type(error), state.stage)
        return Failed(error=error, result=result, stage=stage, call=state.call)


# FR-211 (M63): failures whose stage is their own, whichever step was entered last.
class _Unbindable(TypeError):
    """Arguments a tool's signature refuses, found before its code is entered (FR-211 `ready`)."""


def _bindable(fn: Any, kwargs: dict[str, Any]) -> None:
    """Raise _Unbindable when `fn`'s own signature cannot take `kwargs`. A wrapper's own signature is
    read, not the wrapped one's, so a call Python would accept is never refused; a signature that
    cannot be read is not checked, and the call goes ahead as before."""
    try:
        signature = inspect.signature(fn, follow_wrapped=False)
    except (TypeError, ValueError):
        return
    try:
        signature.bind(**kwargs)
    except TypeError as exc:
        raise _Unbindable(str(exc)) from None


def _kept(call: ToolCall) -> ToolCall | None:
    """FR-211 (M63 r1 F1): the post-hook call as it was before the tool ran, copied so a tool that
    changes its arguments in place cannot change the hash recorded for it. None if it cannot be copied."""
    try:
        return copy.deepcopy(call)
    except Exception:  # noqa: BLE001 - no hash rather than a failed call
        return None


_STAGE_OF_ERROR = {ToolCancelled: "cancelled", OutcomeUnknown: "unknown", WorkspaceLost: "lost"}


def _timings(state: _CallState) -> dict[str, Any]:
    """FR-57: a call that reached step 6 records when it began, how long it took to its
    event, and its wait for slots; one that did not records None and 0."""
    if state.started_ns is None:
        return {"started_at": None, "duration_ms": 0.0, "queued_ms": 0.0}
    return {"started_at": state.started_at, "duration_ms": elapsed_ms(state.started_ns), "queued_ms": state.queued_ms}


def _exact(text: str) -> str:
    """The characters `text` holds, as an exact str.

    A str subclass can report any length and return anything from a slice: one
    reporting 3 put 200000 characters through a 40-character cap (M10 review
    round 2, caveat 1). A full slice taken with str.__getitem__ copies the
    characters actually held into a plain str.
    """
    return text if type(text) is str else str.__getitem__(text, slice(None))


def _text(value: Any) -> str:
    """A result's content as exact text, read with str's own methods (see _exact)."""
    return _exact(value if isinstance(value, str) else repr(value))


def _cap(content: str, limit: Any) -> tuple[str, int, bool]:
    """FR-41: cut `content` to `limit` characters and say so where the model reads.

    Characters are code points, so the cut can never fall inside one: a non-BMP
    character is one code point in a str, and cutting on UTF-16 units instead
    would leave half a surrogate pair that no store can hold.
    """
    original = len(content)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        limit = DEFAULT_MAX_OUTPUT_CHARS
    if original <= limit:
        return content, original, False
    marker = f"\n[truncated by the SDK: the result was {original} characters; the first {limit} are shown]"
    return content[:limit] + marker, original, True
