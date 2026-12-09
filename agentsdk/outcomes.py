"""Future-seam types (FR-16).

These exist now so later phases add implementations rather than replace central
contracts. Phase 0 constructs only `Completed` and `Failed`; the rest are types
with no producer yet, and `reachable_in_phase0` says so explicitly rather than
leaving it to a comment nobody greps.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from .errors import ToolError
from .primitives import ToolCall, ToolResult


class InterruptionKind(str, Enum):
    TOOL_APPROVAL = "tool_approval"
    ADDITIONAL_USER_INPUT = "additional_user_input"
    EXTERNAL_TOOL_INPUT = "external_tool_input"
    CREDENTIAL_REQUIRED = "credential_required"
    EXTERNAL_TASK_WAIT = "external_task_wait"


@dataclass(frozen=True)
class RunInterruption:
    """One generic pause/resume abstraction (ADR-29).

    Approval is one *kind* of interruption, not its own mechanism. Phase 0
    defines the type and never persists or raises one; Phase 4 handles it in
    process; Phase 6 makes it durable across restarts.

    FR-112 (M29) adds the fields its row holds, all defaulted so Phase 0's
    construction still works: the interruption store requires them on append.
    `request_payload` is the request (FR-113); `resume_token` stays None.
    """

    kind: InterruptionKind
    run_id: str
    request_payload: dict[str, Any] = field(default_factory=dict)
    interruption_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str | None = None
    tool_call_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    resume_token: str | None = None
    tenant_id: str | None = None
    project_id: str | None = None
    top_run_id: str | None = None
    node_id: str | None = None
    tool_name: str | None = None
    agent_id: str | None = None
    trigger: str | None = None
    expires_at: datetime | None = None
    # FR-211 (M63): on Postgres, the assistant message's sequence_no and the call's position among its
    # calls. None in memory, for an input request (FR-133), and on rows written before M63.
    message_seq: int | None = None
    position: int | None = None


@dataclass(frozen=True)
class ExternalTaskRef:
    """A long-running external task. Phase 4+."""

    task_ref: str
    poll_after_seconds: int | None = None


class ToolExecutionOutcome:
    """Base of the outcome union returned by ToolExecutor (FR-5, FR-16)."""

    reachable_in_phase0: bool = False


@dataclass(frozen=True)
class Completed(ToolExecutionOutcome):
    result: ToolResult
    # FR-211 (M63): how far the call got, and the post-hook call its hash is taken of (or, read back
    # from a turn record, the hash itself). They travel with the outcome, never on the ToolResult.
    stage: str | None = None
    call: ToolCall | None = None
    call_hash: str | None = None
    reachable_in_phase0 = True


@dataclass(frozen=True)
class Failed(ToolExecutionOutcome):
    error: ToolError
    result: ToolResult
    stage: str | None = None  # FR-211 (M63), as Completed's
    call: ToolCall | None = None
    call_hash: str | None = None
    reachable_in_phase0 = True


@dataclass(frozen=True)
class InputRequired(ToolExecutionOutcome):
    interruption: RunInterruption


@dataclass(frozen=True)
class ApprovalRequired(ToolExecutionOutcome):
    """FR-113 (M30): a call that passed steps 1 to 5 and requires approval. `prepared` is
    the call ready for step 6, which runs only once an approve decision is recorded."""

    interruption: RunInterruption
    prepared: Any = None


@dataclass(frozen=True)
class Pending(ToolExecutionOutcome):
    external_task: ExternalTaskRef


@dataclass(frozen=True)
class Cancelled(ToolExecutionOutcome):
    reason: str | None = None
