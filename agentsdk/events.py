"""Runtime events (ADR-21, LLD 2.3, 4.12).

`RunEvent` is the ordered audit/telemetry stream. It is NOT the source of
execution truth: `runs` + `messages` are authoritative, and a trace reconstructs
from persisted state PLUS ordered events together (NFR-3).

The envelope carries identifiers Phase 0 never populates -- agent_id, task_id,
attempt_id, parent_event_id, correlation_id -- so Phase 2's subagents and
Phase 6's execution attempts add values, not columns.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable

SCHEMA_VERSION = 1


class EventType(str, Enum):
    """The Phase 0 event set. Later phases add members, not a new envelope."""

    RUN_STARTED = "RunStarted"
    MODEL_CALLED = "ModelCalled"
    TOOL_CALLED = "ToolCalled"
    RUN_COMPLETED = "RunCompleted"
    RUN_FAILED = "RunFailed"
    # FR-52 (M12): a cancelled run's last event, carrying the reason.
    RUN_CANCELLED = "RunCancelled"
    # FR-66 (M16): a plan node started, and finished in any final status; the node id
    # travels in the envelope's task_id (DECISION-8f8cc54c).
    PLAN_NODE_STARTED = "PlanNodeStarted"
    PLAN_NODE_FINISHED = "PlanNodeFinished"
    # FR-78 (M20): a history compacted, naming the artifact holding what was replaced.
    CONTEXT_COMPACTED = "ContextCompacted"
    # FR-91 (M22): a fetch recorded a new source version, or was served one -- a cache
    # hit, or a copy made into this tenant and project.
    SOURCE_FETCHED = "SourceFetched"
    SOURCE_SERVED = "SourceServed"
    # FR-99 (M25): a fetch that waited on the claim-lock and was answered with a status
    # that is not 2xx, so recorded no version; it records its wait here.
    SOURCE_UNCACHED = "SourceUncached"
    # FR-93, FR-94 (M23): a claim recorded or contributed to, and a claim superseded.
    CLAIM_RECORDED = "ClaimRecorded"
    CLAIM_SUPERSEDED = "ClaimSuperseded"
    # FR-102 (M26): the gate judged a plan node -- the signals that fired, its outcome
    # and the verification recorded; on the orchestrator run's stream, node in task_id.
    GATE_EVALUATED = "GateEvaluated"
    # FR-105 (M27): a critic's verdict on a gated node -- the critic run, the verdict, the
    # claims it superseded and the verification recorded; on the orchestrator run's stream.
    CRITIC_VERDICT = "CriticVerdict"
    # FR-114 (M30): a call that requires approval, and the decision about it.
    APPROVAL_REQUESTED = "ApprovalRequested"
    APPROVAL_DECIDED = "ApprovalDecided"
    # FR-124, FR-125 (M33): an MCP server connected, or could not be; a listed tool left out,
    # with why. On the run whose need opened or read the connection.
    MCP_SERVER_CONNECTED = "McpServerConnected"
    MCP_SERVER_UNAVAILABLE = "McpServerUnavailable"
    MCP_TOOL_SKIPPED = "McpToolSkipped"
    MCP_TOOL_BLOCKED = "McpToolBlocked"
    # FR-133 (M36): a server asked for more input during a call, and the answer it got -- the
    # interruption id, kind, alias and tool, and the action, never the response. And, on the
    # legacy era, an input request that could not be told from another call's (DECISION-d4a40cfe).
    INPUT_REQUESTED = "InputRequested"
    INPUT_ANSWERED = "InputAnswered"
    INPUT_UNATTRIBUTED = "InputUnattributed"
    # FR-140 (M38): a run's workspace was created, ran a command, refused one past a bound (named),
    # waited for a slot (FR-152, M41) or was removed. Names and ids only, never an env value.
    WORKSPACE_CREATED = "WorkspaceCreated"
    WORKSPACE_COMMAND_STARTED = "WorkspaceCommandStarted"
    WORKSPACE_COMMAND_ENDED = "WorkspaceCommandEnded"
    WORKSPACE_REFUSED = "WorkspaceRefused"
    WORKSPACE_WAITING = "WorkspaceWaiting"
    WORKSPACE_REMOVED = "WorkspaceRemoved"
    # FR-162 (M44): a connection through a workspace's egress proxy, allowed or refused.
    WORKSPACE_CONNECTION = "WorkspaceConnection"
    # FR-197 (M57): a paused run resumed by another acquisition -- `previous_owner`, `owner`, and
    # `pending_interruption_ids`, the interruptions still undecided when it was claimed.
    RUN_RESUMED = "RunResumed"
    # FR-198 (M57): a call started before its run's process stopped, of a tool not idempotent,
    # reported OutcomeUnknown and never run again -- `tool_call_id` and `tool`.
    TOOL_OUTCOME_UNKNOWN = "ToolOutcomeUnknown"


@dataclass(frozen=True)
class RunEvent:
    event_type: EventType
    tenant_id: str
    project_id: str
    run_id: str
    sequence_no: int
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    schema_version: int = SCHEMA_VERSION
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Unpopulated in Phase 0 -- no subagents, plan nodes or retry attempts yet.
    agent_id: str | None = None
    task_id: str | None = None
    tool_call_id: str | None = None
    attempt_id: str | None = None
    parent_event_id: str | None = None
    correlation_id: str | None = None


@runtime_checkable
class EventSink(Protocol):
    def emit(
        self, event_type: EventType, payload: dict[str, Any], **identifiers: Any
    ) -> RunEvent: ...

    def events(self) -> tuple[RunEvent, ...]: ...


class InMemoryEventSink:
    """Phase 0 sink. M5 adds the Postgres-backed one behind the same protocol.

    Owns sequence numbering so ordering can never depend on the caller
    remembering to increment something.
    """

    def __init__(self, tenant_id: str, project_id: str, run_id: str) -> None:
        self._tenant_id = tenant_id
        self._project_id = project_id
        self._run_id = run_id
        self._events: list[RunEvent] = []
        # FR-52. Emits arrive on worker threads, and numbering is a read of the
        # length followed by an append: with the thread switch interval at a
        # microsecond, 8 threads produced about 600 duplicate numbers per 1600
        # events before this lock (KNOWLEDGE-93fa7f44).
        self._lock = threading.Lock()

    @property
    def scope(self) -> tuple[str, str, str]:
        """The tenant, project and run this sink writes to, so a writer can check it
        is writing to the run it means (M19, F2)."""
        return (self._tenant_id, self._project_id, self._run_id)

    def emit(
        self, event_type: EventType, payload: dict[str, Any] | None = None, **identifiers: Any
    ) -> RunEvent:
        with self._lock:
            event = RunEvent(
                event_type=event_type,
                tenant_id=self._tenant_id,
                project_id=self._project_id,
                run_id=self._run_id,
                sequence_no=len(self._events) + 1,
                payload=payload or {},
                **identifiers,
            )
            self._events.append(event)
        return event

    def events(self) -> tuple[RunEvent, ...]:
        with self._lock:
            return tuple(self._events)
