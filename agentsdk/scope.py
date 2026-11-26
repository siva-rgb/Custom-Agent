"""FR-76 (M19): how a tool reaches the run that called it.

A tool that declares a parameter annotated `RunScope` (or `ToolScope`) receives one; a
tool that declares none is called exactly as before, so no existing tool changes and no
`schema_hash` moves. The scope is an explicit argument rather than a context variable
because an explicit argument is what a test can pin (P2-D26).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .artifacts import canonical_id
from .postgres import RunScope
from .primitives import unstorable_reason

__all__ = ["AttributedArtifacts", "ToolScope"]


@dataclass(frozen=True)
class ToolScope(RunScope):
    """A RunScope for a tool: the run's ids, the plan node when one applies, and the
    artifact store bound to that run.

    A subclass rather than more fields on RunScope, because RunScope checks every one of
    its fields for storability (DECISION-53461588) and a store is not a value. The
    underscored fields are the orchestrator's (M19): its plan tool needs the run's event
    stream, control, Runner and budget lease, and an ordinary tool has no use for them.
    The lease alone is also read through `budget_lease`, for a tool that delegates.
    """

    node_id: str | None = None
    artifacts: Any = field(default=None, compare=False, repr=False)
    # FR-90, FR-92 (M22): the top-level run this run belongs to -- its own id for a
    # top-level run, set by the pool on every child -- and the run's resource cache.
    # None ledger_run_id means this run's own id.
    ledger_run_id: str | None = None
    evidence: Any = field(default=None, compare=False, repr=False)
    # FR-93 (M23): the agent running, and the run's way into its top-level ledger.
    agent_id: str | None = None
    ledger: Any = field(default=None, compare=False, repr=False)
    _events: Any = field(default=None, compare=False, repr=False)
    _control: Any = field(default=None, compare=False, repr=False)
    _runner: Any = field(default=None, compare=False, repr=False)
    _lease: Any = field(default=None, compare=False, repr=False)
    # FR-133 (M36): the call this scope was handed to, set by the executor for each call, and
    # the run's approval_timeout, which bounds a wait for a server's input request as it bounds
    # an approval's.
    tool_call_id: str | None = None
    _approval_timeout: float | None = field(default=None, compare=False, repr=False)
    # FR-203 (M59): the call's idempotency key, set with tool_call_id for a call the run's loop drives;
    # None for a ToolExecutor driven without it.
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        # The ids are refused exactly as RunScope refuses them.
        RunScope(run_id=self.run_id, tenant_id=self.tenant_id, project_id=self.project_id)
        if self.node_id is not None and (
            type(self.node_id) is not str or not self.node_id or unstorable_reason(self.node_id) is not None
        ):
            raise ValueError(f"node_id must be None or a non-empty storable str, got {self.node_id!r}")
        # M22 review caveat 5: only the canonical form, as RunConfig takes it, so every
        # store finds the same ledger.
        if self.ledger_run_id is not None and canonical_id(self.ledger_run_id) is None:
            raise ValueError(f"ledger_run_id must be None or a canonical UUID as text, got {self.ledger_run_id!r}")

    @property
    def budget_lease(self) -> Any:
        """The lease governing the calling run, None for a run without one (M48 round 1, F-A).

        A tool that spawns a child through `SubagentPool.spawn` passes this as its `lease`, so
        the child spends from the run's ceiling; a spawn passed no lease runs the child
        ungoverned. Read-only: the lease is the run's, set when the run starts.
        """
        return self._lease


class AttributedArtifacts:
    """A run's artifact store that writes every artifact as this run's and node's.

    FR-76: "the artifact it writes through that scope is attributed to the run and node
    that wrote it". The attribution is set here, over anything the tool passed, so a tool
    cannot write an artifact in another run's name. Reads go to the store unchanged.

    The store is built on first use, so a run whose tools never touch it is exactly the
    run it was before M19 (NFR-12's rule).
    """

    def __init__(self, store: Callable[[], Any], run_id: str, node_id: str | None) -> None:
        self._make, self._store, self._run_id, self._node_id = store, None, run_id, node_id

    def _bound(self) -> Any:
        if self._store is None:
            self._store = self._make()
        return self._store

    async def put(self, content: Any, **options: Any) -> Any:
        options["source_run"] = self._run_id
        options["source_task"] = self._node_id
        return await self._bound().put(content, **options)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bound(), name)
