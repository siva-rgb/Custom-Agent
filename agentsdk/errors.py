"""Stable exception hierarchy (FR-13, master design 4.11).

Three families under one root, so callers can catch at whatever altitude they
mean: `AgentSDKError` for anything this SDK raised, `ToolError` for anything a
tool call did, or one concrete class.

Names are prefixed (`ModelTimeout`, `ToolTimeout`) because the design lists a
`Timeout` under both `ModelError` and `ToolError`; the prefix keeps the two
distinguishable at an import site without nesting classes.
"""

from __future__ import annotations


class AgentSDKError(Exception):
    """Root of every error this SDK raises deliberately."""


def describe_exception(exc: BaseException) -> str:
    """Render any exception for an error message, unconditionally.

    Shared by every total boundary in the SDK. `str(exc)` runs inside an except
    block at each of those call sites, and a hostile `__str__` that raises (or
    returns a non-string) would escape the very mechanism built to contain it.
    A boundary whose error path can raise is not a boundary.
    """
    try:
        try:
            detail = str(exc)
            if not isinstance(detail, str):
                detail = ""
        except Exception:  # noqa: BLE001
            detail = "<unrenderable>"
        # type(exc).__name__ can raise too (a metaclass may define it as a
        # property); the outer guard below covers that without a dead inner one.
        name = type(exc).__name__
        return f"{name}: {detail}" if detail else name
    except Exception:  # noqa: BLE001 - the last line of defence
        return "unrenderable exception"


# --- Model layer ------------------------------------------------------------


class ModelError(AgentSDKError):
    """A model provider failed to produce a usable response."""


class ModelTimeout(ModelError):
    """Transient. Retried with backoff (FR-15)."""


class ModelRateLimited(ModelError):
    """Transient. Retried with backoff (FR-15)."""


class ModelProviderUnavailable(ModelError):
    """Not retried -- no side effects have occurred, but retrying will not help."""


class InvalidStructuredOutput(ModelError):
    """Raised once Phase 2 populates ModelRequest.output_schema. Unused in Phase 0."""


# --- Tool layer -------------------------------------------------------------


class ToolError(AgentSDKError):
    """A tool call failed. Surfaced to the model as an error tool result rather
    than failing the run (LLD 4.2, 4.3)."""


class ToolNotFound(ToolError):
    """Resolve step: no such tool in the registry."""


class ToolValidationError(ToolError):
    """Validate step: arguments do not satisfy the tool's input schema.

    Reaching this means the tool implementation was never invoked.
    """


class ToolPermissionDenied(ToolError):
    """Permission step: the checker returned DENY."""


class ToolApprovalRequired(ToolError):
    """Defined for Phase 4 and kept for compatibility; M30 reports a call that requires
    approval as the ApprovalRequired outcome, and its rejection as ToolApprovalRejected."""


class ToolApprovalRejected(ToolError):
    """FR-114 (M30): a call that required approval was rejected, its approval expired, or
    a standing decision rejected it. It never reached step 6."""


class ToolApprovalCheckFailed(ToolError):
    """FR-113 (M30): whether a call needs approval could not be decided -- a predicate or
    a describe that raised, or a request no store can hold -- so it failed with no
    interruption."""


class ToolTimeout(ToolError):
    """Execute step: the tool implementation exceeded its deadline."""


class ToolExecutionError(ToolError):
    """Execute step: the tool implementation raised."""


class ToolBlocked(ToolError):
    """Resolve step (FR-127, M34): an MCP tool whose current version is not accepted for the
    run's tenant and project -- it changed, or was first seen, after its model was shown it."""


class OutcomeUnknown(ToolError):
    """FR-198 (M57): a call started before its run's process stopped, of a tool not idempotent:
    it may or may not have happened, so it is never run again."""


class WorkspaceLost(ToolError):
    """FR-199 (M57): a resumed run's workspace was gone, so a call prepared for it did not run."""


class WorkspaceRefused(ToolError):
    """FR-144: a workspace past one of its measured bounds refuses every later command and
    write; the message names the bound."""


class WorkspaceUnavailable(AgentSDKError):
    """FR-137, FR-138 (M38): a run's workspace cannot be had -- no provider, a provider that
    failed, an image absent from the host, or a workspace already removed."""


class UnknownMcpServer(LookupError):
    """FR-123, FR-127 (M34): an MCP server alias the Runner was not given."""


class UnknownToolVersion(LookupError):
    """FR-127 (M34): a tool hash with no version row in the tenancy, exactly as for one in
    another tenancy."""


class ToolCancelled(ToolError):
    """The run was cancelled before this tool call finished (FR-50).

    Every tool call of a response the run had begun to execute is paired with a
    result, so the conversation stays well formed. A call that had reached step 6
    carries its tool's declared provenance, as every error after a tool ran does
    (DECISION-ea6e1daf); one that had not carries the executor's own.
    """


# --- Artifacts --------------------------------------------------------------


class InvalidPlan(AgentSDKError, ValueError):
    """FR-64, FR-65: a plan, a node or a planner's document that cannot be a plan.

    A ValueError, as every refusal at construction is. `path` is where a planner's
    document failed, its location joined with "/" ("nodes/1"), or None when the
    refusal is not about a place in a document.
    """

    def __init__(self, message: str, *, path: str | None = None) -> None:
        super().__init__(message)
        self.path = path


class PlanNotFound(AgentSDKError):
    """FR-65, FR-66: no such plan version, or node, in this store's scope."""


class PlanIntegrityError(AgentSDKError):
    """FR-65, AC-51: a stored plan no longer matches the hash it was stored with, so it
    was changed outside the SDK and is not returned (DECISION-6d073ac0, F3)."""


class ArtifactNotFound(AgentSDKError):
    """No artifact with this id is visible to the store's tenant and project (FR-54).

    Raised alike for another tenant's or project's artifact, a deleted one, an
    expired one and an id that never existed, with a message naming only the id,
    so a caller cannot learn which of those it was.
    """


class ArtifactIntegrityError(AgentSDKError):
    """An artifact's stored content no longer matches its content hash (FR-54)."""


# --- Workflow layer ---------------------------------------------------------


class WorkflowError(AgentSDKError):
    """The run itself cannot continue."""


class BudgetExceeded(WorkflowError):
    """ADR-06: a budget cannot cover what was asked of it (M17)."""


class UnpricedModel(AgentSDKError, ValueError):
    """FR-69: a USD ceiling on a model no pricing covers, refused at the call site.

    A configuration error, not a run failure: a USD budget that cannot be measured is
    not a budget. A token ceiling applies to any model, priced or not.
    """


class MaxTurnsExceeded(WorkflowError):
    """A defined terminal state, not an exception that escapes to the caller.

    `Runner` converts this into RunStatus.MAX_TURNS_EXCEEDED (FR-14, LLD 4.4).
    """


class MaxDepthExceeded(WorkflowError):
    """Defined for Phase 2 (subagent recursion)."""


class DependencyFailed(WorkflowError):
    """Defined for Phase 2 (DAG node dependencies)."""


class ReplanLimitExceeded(WorkflowError):
    """Defined for Phase 2 (ADR-03 replanning policy)."""


class Cancelled(WorkflowError):
    """Defined for Phase 2 (RunHandle.cancel)."""


class ClaimLeaseLost(AgentSDKError):
    """FR-195 (M56): a write under a claim-lock key whose lease its holder no longer holds -- it
    lapsed, or another holder took the key. The write kept nothing; it counts as one of the key's
    attempts (FR-98)."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"claim-lock key {key!r}: this holder's lease lapsed or was taken; nothing was written")


class RunNotResumable(AgentSDKError):
    """FR-197 (M57): Runner.resume refused, before any row is written. `reason` names why:
    `in-memory store`, `unknown`, `ended`, `child`, `plan`, `budget_lease`, `no lease`,
    `no turn record` (M60, which removed `not paused`), `live lease`, `claimed`, or
    `mismatch: <field>`. Runner.abandon (FR-205) refuses with the same reasons. The message names no run, so a refusal
    never names another tenancy's run (NFR-58)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"the run cannot be resumed: {reason}")


class RunNotFound(AgentSDKError):
    """FR-208 (M62): no run of that id in the caller's tenancy. The message names no run, so it
    never names another tenancy's run (NFR-67)."""

    def __init__(self) -> None:
        super().__init__("no such run in this tenancy")


class RunNotReplayable(AgentSDKError):
    """FR-208, FR-212 (M62): a rebuild or re-run refused before anything runs. `reason` names why:
    `in-memory store` (M62); from M64 `child`, `plan`, `budget_lease`, `not ended`, `mcp` and
    `not recorded`. The message names no run (NFR-67)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"the run cannot be replayed: {reason}")


class RunDetached(AgentSDKError):
    """FR-193 (M57): the Runner driving a paused run was closed with aclose(), so the run was
    detached, writing nothing; it stays `running` and is resumable once its lease lapses."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"run {run_id} was detached by aclose(): it stays running and is resumable")


class RunLeaseLost(AgentSDKError):
    """FR-191 (M55): the run was taken over by another owner while this Runner drove it. The
    run stopped its work and wrote nothing more; it stays `running` under its new owner."""

    def __init__(self, run_id: str, owner: object = None) -> None:
        self.run_id, self.owner = run_id, owner
        super().__init__(f"run {run_id} was taken over by {owner!r}: this Runner no longer drives it")
