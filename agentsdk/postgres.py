"""Postgres-backed stores (FR-9, FR-10, FR-11, NFR-2, LLD 2, 3.9).

One database, several stores. NOT one connection pool: every method opens its
own connection and closes it, which is fine for Phase 0's one-run-at-a-time
profile and is the first thing to change before any real load -- see the
recorded limitation. The protocols these
implement are defined in `session.py` and `events.py`, so the loop cannot tell
whether it is talking to memory or Postgres.

ADR-11 is enforced by the schema, not by these classes remembering: every table
declares tenant_id and project_id NOT NULL, so a row that cannot say who it
belongs to fails at the database rather than being caught by review.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from psycopg_pool import ConnectionPool

import psycopg
from psycopg.types.json import Jsonb

from .artifacts import (
    DEFAULT_MAX_CONTENT_BYTES,
    ArtifactRef,
    canonical_id,
    checked_cap,
    integrity_error,
    not_found,
    prepare_put,
    refuse_bad_scope,
    utc_now,
)
from .errors import InvalidPlan, PlanIntegrityError, PlanNotFound
from .events import SCHEMA_VERSION, EventSink, EventType, RunEvent
from .migrate import apply_migrations
from .model import Usage
from .plan import (
    PlanVersion,
    canonical_text,
    checked_status,
    emit_transition,
    plan_from_document,
    refuse_foreign_sink,
    refuse_transition,
)
from .primitives import (
    UNSTORABLE,
    refuse_unstorable_fields,
    ContentProvenance,
    InstructionAuthority,
    Message,
    Origin,
    Role,
    TaintFlag,
    ToolCall,
    ToolResult,
    TrustZone,
    unstorable_reason,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


# One pool per DSN, shared by every store built on it (FR-20).
#
# Before this, every store method opened its own connection: a short run cost
# 40 separate connect / authenticate / close cycles, each a TCP handshake and
# an authentication round trip to do a single INSERT. That is affordable when
# one run happens at a time and is the first thing to collapse under Phase 2's
# fan-out.
#
# Keyed by DSN string rather than held on the store, because PostgresRunStore,
# PostgresSessionStore and PostgresEventStore are constructed separately for
# the same database and would otherwise each hold their own pool.
_POOLS: dict[str, ConnectionPool] = {}
_POOLS_LOCK = threading.Lock()

# Sized against the thread pool that will be calling in: asyncio.to_thread uses
# min(32, cpu_count + 4) workers by default, so a smaller pool would simply
# move the queue from one place to another.
POOL_MAX_SIZE = 32


def _pool(dsn: str) -> ConnectionPool:
    """The pool for this DSN, created once.

    Double-checked under a lock: two threads racing to create the pool for the
    same DSN would otherwise both build one, and whichever lost would leak its
    connections with nothing holding a reference to close them.
    """
    pool = _POOLS.get(dsn)
    if pool is not None:
        return pool
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            pool = ConnectionPool(
                dsn,
                min_size=1,
                max_size=POOL_MAX_SIZE,
                # A caller that waits forever for a connection is a hang with
                # no error; one that waits 30 seconds is a slow request with a
                # message naming the pool.
                timeout=30.0,
                # Validate on checkout (M7 round 2). Without it the pool handed
                # out connections the server had already closed -- a restart, a
                # failover, an idle kill -- and every run that drew one failed:
                # five dead connections, five failed runs, where the per-call
                # connections this pool replaced had simply reconnected. The
                # check is a round trip per checkout, made on a worker thread.
                #
                # A connection that dies DURING a write still fails that write,
                # and deliberately so: the insert may have committed before the
                # reply was lost, and retrying a MAX + 1 append would duplicate
                # the message rather than recover it.
                check=ConnectionPool.check_connection,
                open=True,
            )
            _POOLS[dsn] = pool
    return pool


# FR-82 (M18a): whether a checkout from a thread running an event loop is refused.
# Off in production, where a latent violation should cost latency rather than a run;
# tests/conftest.py turns it on for every test, where it must fail loudly
# (DECISION-53ee27f6).
REFUSE_ON_EVENT_LOOP = False
_LOGGED: set[str] = set()


def _checkout(dsn: str) -> contextlib.AbstractContextManager[Any]:
    """A pooled connection for a store method, never taken on the event loop (FR-20).

    Every store method reaches the database through here, so a call site added
    tomorrow is covered without anyone listing it -- the lesson of
    KNOWLEDGE-c0f23fea, which enumerated call sites three times and missed one each
    time. The context manager is built before the check and checks out only when
    entered, so a refused call takes no connection but is still visible to anything
    wrapping the pool.
    """
    connection = _pool(dsn).connection()
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return connection  # a worker thread, or synchronous code with no loop
    method = sys._getframe(1).f_code.co_qualname
    message = (
        f"{method} checked out a database connection on the event loop thread; "
        "store calls made from a coroutine go through asyncio.to_thread (FR-20)"
    )
    if REFUSE_ON_EVENT_LOOP:
        raise RuntimeError(message)
    if method not in _LOGGED:
        _LOGGED.add(method)
        logging.getLogger(__name__).warning(message)
    return connection


def _check_claim_lease(conn: Any, lease: tuple[str, str] | None) -> None:
    """FR-195: inside a write's transaction, that its holder still holds the key's lease unlapsed.
    FOR SHARE, so a taker of the key waits for the write in progress; ClaimLeaseLost otherwise,
    and the transaction keeps nothing. No lease, no check."""
    if lease is None:
        return
    key, holder = lease
    if conn.execute("SELECT 1 FROM claim_leases WHERE lock_key = %s AND holder = %s AND expires_at > now()"
                    " FOR SHARE", (key, holder)).fetchone() is None:
        from .errors import ClaimLeaseLost

        raise ClaimLeaseLost(key)


def close_pools() -> None:
    """Close every pool. For process shutdown and for tests that count
    connections; not needed during normal operation."""
    with _POOLS_LOCK:
        while _POOLS:
            _, pool = _POOLS.popitem()
            pool.close()


def apply_schema(dsn: str) -> None:
    """Create the baseline, then bring it forward (FR-17) -- under one lock.

    schema.sql alone can only ever CREATE. On a database that already exists it
    is a no-op for anything new, so a column added to it would be silently
    absent and the code would fail later at insert time. Migrations run behind
    the same call, so every existing call site gets them without knowing.

    Both halves run inside apply_migrations' advisory lock. The first version
    ran schema.sql here, in autocommit and outside that lock, so workers
    initialising an empty database together raced on CREATE and all but one
    failed (M7 review rounds 1 and 2). This module now opens no connection of
    its own at all, which is what lets the event-loop test watch the pool
    alone.
    """
    apply_migrations(dsn, baseline=SCHEMA_PATH)


# --- serialisation ----------------------------------------------------------
# Provenance is persisted in full. A stored ToolResult that lost its provenance
# would break the invariant precisely where it matters most -- after the fact,
# when someone is trying to establish where a claim came from.


def _provenance_to_json(p: ContentProvenance) -> dict[str, Any]:
    return {
        "origin": p.origin.value,
        "instruction_authority": p.instruction_authority.value,
        "trust_zone": p.trust_zone.value,
        "taint_flags": sorted(flag.value for flag in p.taint_flags),
        "source_uri_or_hash": p.source_uri_or_hash,
    }


def _provenance_from_json(raw: dict[str, Any]) -> ContentProvenance:
    return ContentProvenance(
        origin=Origin(raw["origin"]),
        instruction_authority=InstructionAuthority(raw["instruction_authority"]),
        trust_zone=TrustZone(raw["trust_zone"]),
        taint_flags=frozenset(TaintFlag(f) for f in raw.get("taint_flags") or ()),
        source_uri_or_hash=raw.get("source_uri_or_hash"),
    )


def _calls_json(message: Message) -> list[dict[str, Any]] | None:
    return ([{"id": c.id, "name": c.name, "arguments": c.arguments, "arguments_error": c.arguments_error}
             for c in message.tool_calls] if message.tool_calls else None)


def _message_to_columns(message: Message, stages: Sequence[Any] | None = None,
                        conn: Any = None) -> tuple[Any, Any]:
    """`stages` (FR-211, M63): each result's CallStage, in order, hashed with `conn`'s normalisation."""
    tool_calls = _calls_json(message)
    marks = _stages_json(conn, stages) if stages is not None else None
    tool_results = ([_result_to_json(r, None if marks is None else marks[i]) for i, r in enumerate(message.tool_results)]
                    if message.tool_results else None)
    return (Jsonb(tool_calls) if tool_calls else None, Jsonb(tool_results) if tool_results else None)


def _result_to_json(result: ToolResult, mark: dict[str, Any] | None = None) -> dict[str, Any]:
    """One tool result as a TOOL message's row holds it (and FR-196's paused turn); with `mark`, its
    FR-211 `stage` and `call_hash` (M63)."""
    return {"tool_call_id": result.tool_call_id, "content": result.content, "is_error": result.is_error,
            "provenance": _provenance_to_json(result.provenance), **(mark or {})}


def _normaliser(conn: Any) -> Callable[[list[Any]], list[Any]]:
    """FR-211 (M63): argument documents as the store returns them -- round-tripped through jsonb, so
    JSONB's normalisation of numbers is the hash's too. Inside the caller's transaction."""
    def normalise(documents: list[Any]) -> list[Any]:
        if not documents:
            return []
        [back] = conn.execute("SELECT %s::jsonb", (Jsonb(documents),)).fetchone()
        return list(back)
    return normalise


def _stages_json(conn: Any, stages: Sequence[Any]) -> list[dict[str, Any]]:
    """FR-211: each CallStage as a stored result carries it, its call hashed as the store returns it."""
    normalise = _normaliser(conn)
    return [{"stage": mark.stage, "call_hash": mark.hashed(normalise)} for mark in stages]


def _stage_from_json(raw: dict[str, Any]) -> Any:
    """FR-211: a stored result's CallStage, read back with its hash, or None for one written before M63."""
    from .recording import CallStage

    return CallStage(raw["stage"], None, raw.get("call_hash")) if "stage" in raw else None


def _insert_answer(conn: Any, run_id: str, answer: Any, event_seq: int | None, message_seq: int | None) -> None:
    """FR-211 (M63): one model call's model_answers row, inside the caller's transaction, after its
    ModelCalled (whose events lock it holds, so `ordinal` is MAX + 1 for the run). Its tenancy is the
    run row's. The request's hash, taken here on the store's worker thread, covers its calls'
    arguments as the store returns them."""
    from .recording import request_hash

    _serialise_writers(conn, run_id, _LOCK_EVENTS)
    message = answer.message
    tool_calls, tool_results = _message_to_columns(message)
    cursor = conn.execute(
        "INSERT INTO model_answers (run_id, tenant_id, project_id, ordinal, event_seq, message_seq, turn,"
        " purpose, request_hash, stop_reason, usage, cost_usd, message, structured_output)"
        " SELECT r.run_id, r.tenant_id, r.project_id,"
        " COALESCE((SELECT MAX(ordinal) FROM model_answers WHERE run_id = r.run_id), 0) + 1,"
        " %s, %s, %s, %s, %s, %s, %s, %s, %s, %s FROM runs r WHERE r.run_id = %s",
        (event_seq, message_seq, answer.turn, answer.purpose, request_hash(answer.request, _normaliser(conn)),
         answer.stop_reason, Jsonb(answer.usage), None if answer.cost_usd is None else Decimal(answer.cost_usd),
         Jsonb({"role": message.role.value, "content": message.content,
                "tool_calls": None if tool_calls is None else tool_calls.obj,
                "tool_results": None if tool_results is None else tool_results.obj}),
         None if answer.structured_output is None else Jsonb(answer.structured_output), run_id))
    if cursor.rowcount != 1:
        raise ValueError(f"no run {run_id!r}: its model answer cannot be recorded")


def _message_from_row(row: tuple) -> Message:
    role, content, tool_calls, tool_results = row
    return Message(
        role=Role(role),
        content=content,
        tool_calls=tuple(
            ToolCall(
                id=c["id"],
                name=c["name"],
                arguments=c.get("arguments") or {},
                arguments_error=c.get("arguments_error"),
            )
            for c in (tool_calls or ())
        ),
        tool_results=tuple(
            ToolResult(
                tool_call_id=r["tool_call_id"],
                content=r["content"],
                provenance=_provenance_from_json(r["provenance"]),
                is_error=r.get("is_error", False),
            )
            for r in (tool_results or ())
        ),
    )


# --- stores -----------------------------------------------------------------


@dataclass(frozen=True)
class RunScope:
    """Everything a row needs to be tenant-scoped. Passed, never inferred."""

    run_id: str
    tenant_id: str
    project_id: str
    # FR-191 (M55): the run's owner while a Runner on Postgres drives it, so its owned writes
    # land only while it still owns the run. None for every other scope. Not part of equality.
    owner: str | None = field(default=None, compare=False)
    # And how long its lease lasts, by the database's clock: set with `owner`, else None.
    lease_seconds: float | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        # These reach NOT NULL columns on every table, so an unstorable one
        # fails the write with an opaque psycopg error at some later point.
        # Refused here instead, where the caller can see which field it was.
        # The shared helper walks dataclasses.fields() rather than the three
        # names this used to list -- a field added here is covered.
        refuse_unstorable_fields(self)


# --- column fitness (M5 round 8) --------------------------------------------
#
# `unstorable_reason` answers "can this be serialised". That is not the same
# question as "does this fit the column it is going to", and round 8 rejected
# on the difference: max_turns was checked with the serialisability predicate
# while runs.max_turns is INTEGER, so 2**31 -- an ordinary int that passes
# RunConfig's own validation -- passed the guard and blew up at the write.
#
# A check that runs and returns the wrong answer is invisible to a test that
# only asks whether a check runs, which is exactly what the round-7 test did.
# So the checks below are keyed by the COLUMN TYPE each value is headed for.

_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1


def column_rejection_reason(value: Any, sql_type: str) -> str | None:
    """Why `value` cannot go into a column of this declared type."""
    if sql_type == "UUID" and isinstance(value, uuid.UUID):
        # Before the serialisability test, which refuses a uuid.UUID as a
        # TypeError -- and uuid.UUID is exactly what get_run and PostgresTrace
        # hand back for a run id, so passing one straight back as parent_run_id
        # was refused by the SDK's own output type (M7 round 2). A UUID object
        # cannot be malformed or non-canonical.
        return None
    reason = unstorable_reason(value)
    if reason is not None:
        return reason
    if sql_type == "UUID":
        # Refused HERE rather than at the write, for the same reason max_turns
        # is: a malformed id completes in memory and fails against Postgres
        # with a DataError several frames away from the caller that supplied
        # it. None is allowed -- a top-level run has no parent, which is the
        # common case rather than an exception.
        if value is not None:
            if not isinstance(value, str):
                return f"a {type(value).__name__} is not a UUID"
            try:
                canonical = str(uuid.UUID(value))
            except ValueError:
                return f"{value!r} is not a well-formed UUID"
            if value != canonical:
                # uuid.UUID() is more permissive than a Postgres uuid column:
                # it strips a "urn:uuid:" prefix the column refuses, so the
                # first version of this guard waved that form through and the
                # write failed with a DataError -- a guard answering a different
                # question from the column it protects, M5 round 8's shape,
                # found by a differential probe rather than by review. Only the
                # canonical form is accepted. That also refuses uppercase,
                # braced and unhyphenated forms the column WOULD take, which is
                # the safe direction: every run id this SDK issues is canonical.
                return f"{value!r} is not a canonical UUID (expected {canonical!r})"
    if sql_type == "INTEGER":
        if isinstance(value, bool):
            # The carve-out this replaces was the last surviving instance of
            # round 8's shape: a bool IS an int in Python, so it passed the
            # `int` test, and excluding it from the range check looked
            # harmless because True is trivially in range. But psycopg adapts
            # it to SQL boolean, and the column is integer -- DatatypeMismatch
            # at the write, after completing happily in memory. Copied from
            # token_count without re-asking what the exclusion was FOR.
            return "a bool is not an integer: an INTEGER column refuses it"
        if isinstance(value, int) and not (_INT32_MIN <= value <= _INT32_MAX):
            return (
                f"{value} is outside the range of an INTEGER column "
                f"({_INT32_MIN}..{_INT32_MAX})"
            )
    return None


def _insert_message(conn: Any, scope: RunScope, run_id: str, message: Message,
                    stages: Sequence[Any] | None = None) -> int:
    """One message row, on the caller's connection and inside its transaction, with
    the messages lock already taken (FR-9; M20a lets one transaction hold it with an
    event). `stages`: a TOOL message's results' FR-211 stages (M63)."""
    tool_calls, tool_results = _message_to_columns(message, stages, conn)
    _owned(conn, run_id, scope.owner)  # FR-191: an owned write
    # sequence_no is computed INSIDE the insert's transaction, so
    # two concurrent appends cannot both read the same max and
    # produce a duplicate. The UNIQUE (run_id, sequence_no)
    # constraint is what makes the race a visible error instead of
    # a silently reordered history.
    #
    # tenant_id and project_id are taken from the RUN ROW, not from
    # the caller's scope. Trusting the scope let a caller file a
    # message under a tenant the run does not belong to, which
    # silently defeats the reason messages.tenant_id is
    # denormalised: isolation without a join is only worth having
    # if the denormalised copy cannot disagree with the original.
    # The scope is still matched in the WHERE, so a caller that
    # thinks it is writing for another tenant gets an error rather
    # than a quietly corrected row.
    cursor = conn.execute(
        """
        INSERT INTO messages (
            message_id, run_id, tenant_id, project_id, sequence_no,
            role, content, tool_calls, tool_results
        )
        SELECT %s, r.run_id, r.tenant_id, r.project_id,
               COALESCE(MAX(m.sequence_no), 0) + 1,
               %s, %s, %s, %s
        FROM runs r LEFT JOIN messages m ON m.run_id = r.run_id
        WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s
        GROUP BY r.run_id, r.tenant_id, r.project_id
        RETURNING sequence_no
        """,
        (
            uuid.uuid4(),
            message.role.value,
            message.content,
            tool_calls,
            tool_results,
            run_id,
            scope.tenant_id,
            scope.project_id,
        ),
    )
    if cursor.rowcount != 1:
        raise ValueError(
            f"no run {run_id!r} for tenant {scope.tenant_id!r} / project "
            f"{scope.project_id!r}: a message cannot be filed against a "
            "run that does not exist or belongs to someone else"
        )
    [sequence_no] = cursor.fetchone()
    if message.role is Role.TOOL:
        # FR-196 (M57): a turn's TOOL message ends its pause, in this same transaction.
        conn.execute("DELETE FROM paused_turns WHERE run_id = %s", (run_id,))
    return sequence_no


def _prepared_json(prepared: dict[int, Any]) -> Any:
    """By position: (post-hook ToolCall, interruption id or None), as paused_turns.prepared holds it."""
    return Jsonb({str(i): {"call": {"id": c.id, "name": c.name, "arguments": c.arguments},
                           "interruption_id": interruption_id}
                  for i, (c, interruption_id) in prepared.items()})


def _finished_json(conn: Any, finished: dict[int, Any], stages: dict[int, Any] | None) -> Any:
    """By position, each finished result as paused_turns.finished holds it, with its FR-211 stage."""
    stages = {i: mark for i, mark in (stages or {}).items() if mark is not None}
    marks = dict(zip(stages, _stages_json(conn, list(stages.values())))) if stages else {}
    return Jsonb({str(i): _result_to_json(r, marks.get(i)) for i, r in finished.items()})


def _insert_paused_turn(conn: Any, run_id: str, sequence_no: int, finished: dict[int, Any],
                        prepared: dict[int, Any], paused: bool = True, merge: bool = True,
                        stages: dict[int, Any] | None = None) -> None:
    """FR-196 (M57), FR-202 (M59): a run's turn record, inside the caller's transaction, its tenancy the
    run row's. By position: `finished` a ToolResult, `prepared` (post-hook ToolCall, interruption id or
    None). A pause (`merge`) on a turn already recorded merges into its row and marks it paused; a
    turn's first write does not, so a row left by an earlier turn fails it rather than be reused."""
    # FR-196: at the pause, `prepared` holds each call still to run, so a call a batch's prepare write
    # (M59) put there and that has finished since is left out, as M57's pause row left it out.
    conflict = (" ON CONFLICT (run_id) DO UPDATE SET finished = paused_turns.finished || EXCLUDED.finished,"
                " prepared = (paused_turns.prepared || EXCLUDED.prepared)"
                " - ARRAY(SELECT jsonb_object_keys(paused_turns.finished || EXCLUDED.finished)),"
                " paused = paused_turns.paused OR EXCLUDED.paused") if merge else ""
    cursor = conn.execute(
        "INSERT INTO paused_turns (run_id, tenant_id, project_id, sequence_no, finished, prepared, paused)"
        " SELECT run_id, tenant_id, project_id, %s, %s, %s, %s FROM runs WHERE run_id = %s" + conflict,
        (sequence_no, _finished_json(conn, finished, stages), _prepared_json(prepared), paused, run_id))
    if cursor.rowcount != 1:
        raise ValueError(f"no run {run_id!r}: its paused turn cannot be recorded")


class PostgresSessionStore:
    """FR-9. Insert-only; no update, no delete."""

    def __init__(self, dsn: str, scope: RunScope | None = None) -> None:
        self._dsn = dsn
        self._scope = scope

    def bind(self, scope: RunScope) -> PostgresSessionStore:
        """A per-run view. Runner binds this so append() knows the tenant."""
        return PostgresSessionStore(self._dsn, scope)

    def _bound(self, run_id: str) -> RunScope:
        scope = self._scope
        if scope is None or scope.run_id != run_id:
            raise ValueError(
                "PostgresSessionStore must be bound to the run's scope before appending; "
                "tenant_id and project_id are mandatory on every row (ADR-11)"
            )
        return scope

    def append(self, run_id: str, message: Message, *, stages: Sequence[Any] | None = None) -> int:
        """Returns the message's sequence_no (FR-196). `stages` (FR-211, M63): a TOOL message's
        results' stages, each stored with its result."""
        scope = self._bound(run_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _serialise_writers(conn, run_id, _LOCK_MESSAGES)
                return _insert_message(conn, scope, run_id, message, stages)

    def append_with_event(
        self, run_id: str, message: Message, sink: Any, event_type: EventType, payload: dict[str, Any]
    ) -> RunEvent:
        """FR-86 (M20a): a message and the event that explains it, in one transaction,
        so both are stored or neither is -- a compaction's summary and its
        ContextCompacted. The messages lock, then the events lock: the one order any
        writer takes both in.

        A sink that names no scope, or cannot write inside this transaction, gets the
        two writes in turn, as before M20a; that is a custom sink's limit, declared. A
        sink that names a scope must name this run, by tenant and project as well, or
        it is refused before anything is written (FR-87, M21).
        """
        scope = self._bound(run_id)
        named = getattr(sink, "scope", None)
        if named is not None and tuple(named) != (scope.tenant_id, scope.project_id, run_id):
            raise ValueError("the event sink does not write to this run; message and event must be one run's")
        if named is None or not (hasattr(sink, "write") and hasattr(sink, "stored")):
            self.append(run_id, message)
            return sink.emit(event_type, payload)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _serialise_writers(conn, run_id, _LOCK_MESSAGES)
                _insert_message(conn, scope, run_id, message)
                event = sink.write(conn, event_type, payload)
        # After the commit, as emit does: the stored event reaches the run's buffer and
        # its handle only once it is stored.
        sink.stored(event)
        return event

    def append_turn(self, run_id: str, message: Message, record: bool, sink: Any, event_type: EventType,
                    payload: dict[str, Any], *, answer: Any = None) -> int:
        """FR-202 (M59): an assistant message, with `record` its turn's paused_turns row, and its
        ModelCalled, in one transaction. A sink that names no scope, or cannot write inside it, gets
        the event in a separate write after the message and row, as append_with_event does, declared.
        FR-211 (M63): with `answer`, the call's model_answers row, in the event's transaction -- or,
        under a sink that cannot join, in a write after it, with no event_seq. Returns the message's
        sequence_no."""
        scope = self._bound(run_id)
        joined = self._joins(sink, scope, run_id)
        event = None
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _serialise_writers(conn, run_id, _LOCK_MESSAGES)
                sequence_no = _insert_message(conn, scope, run_id, message)
                if record:
                    _insert_paused_turn(conn, run_id, sequence_no, {}, {}, paused=False, merge=False)
                if joined:
                    event = sink.write(conn, event_type, payload)
                    if answer is not None:
                        _insert_answer(conn, run_id, answer, event.sequence_no, sequence_no)
        if joined:
            sink.stored(event)
        else:
            sink.emit(event_type, payload)
            if answer is not None:
                self._answer_alone(run_id, answer, sequence_no)
        return sequence_no

    def append_answer(self, run_id: str, sink: Any, event: dict[str, Any], answer: Any) -> None:
        """FR-211 (M63): a ModelCalled written alone -- an after_model HALT or raise, a compaction's
        call -- with its model_answers row, in one transaction, as one store call. `event` is the
        ModelCalled payload. A sink that cannot join gets the event first, then the row with no
        event_seq, as append_turn does."""
        scope = self._bound(run_id)
        if not self._joins(sink, scope, run_id):
            sink.emit(EventType.MODEL_CALLED, event)
            self._answer_alone(run_id, answer, None)
            return
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                written = sink.write(conn, EventType.MODEL_CALLED, event)
                _owned(conn, run_id, scope.owner)  # FR-191: an owned write
                _insert_answer(conn, run_id, answer, written.sequence_no, None)
        sink.stored(written)

    def _answer_alone(self, run_id: str, answer: Any, message_seq: int | None) -> None:
        scope = self._bound(run_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, run_id, scope.owner)
                _insert_answer(conn, run_id, answer, None, message_seq)

    @staticmethod
    def _joins(sink: Any, scope: RunScope, run_id: str) -> bool:
        """Whether `sink` writes inside this store's transaction; one naming another run is refused."""
        named = getattr(sink, "scope", None)
        if named is not None and tuple(named) != (scope.tenant_id, scope.project_id, run_id):
            raise ValueError("the event sink does not write to this run; message and event must be one run's")
        return named is not None and hasattr(sink, "write") and hasattr(sink, "stored")

    def append_lost(self, run_id: str, messages: Sequence[Message], workspace_id: str, *,
                    stages: Sequence[Any] | None = None) -> None:
        """FR-204 (M60): a recovered run's lost workspace, recorded once -- its `workspaces` row removed
        with reason `lost` -- with `messages` (the turn's TOOL message, if any, then the notice to the
        model), in one transaction. A second recovery finds the workspace removed and writes neither.
        `stages` (FR-211): the TOOL message's results' stages."""
        scope = self._bound(run_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _serialise_writers(conn, run_id, _LOCK_MESSAGES)
                for message in messages:
                    _insert_message(conn, scope, run_id, message, stages if message.role is Role.TOOL else None)
                conn.execute("UPDATE workspaces SET removed_at = now(), removed_reason = 'lost'"
                             " WHERE workspace_id = %s AND run_id = %s AND removed_at IS NULL", (workspace_id, run_id))

    def history(self, run_id: str) -> list[Message]:
        """Tenant-scoped on READ as well as write.

        A bound store used to return any tenant's messages given a run id.
        Defensible on the grounds that run ids are UUIDv4 and FR-9's signature
        is history(run_id) -- but NFR-2's premise is that tenancy is enforced,
        not merely unguessable, and an id is a capability only until one leaks
        into a log or a support ticket. Enforcing it here costs one WHERE
        clause; the index on (tenant_id, project_id) already exists.
        """
        scope = self._scope
        if scope is None or scope.run_id != run_id:
            raise ValueError(
                "PostgresSessionStore must be bound to the run's scope before reading; "
                "tenancy is enforced on read as well as write (NFR-2)"
            )
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                """
                SELECT role, content, tool_calls, tool_results
                FROM messages
                WHERE run_id = %s AND tenant_id = %s AND project_id = %s
                ORDER BY sequence_no
                """,
                (run_id, scope.tenant_id, scope.project_id),
            ).fetchall()
        return [_message_from_row(row) for row in rows]


# The two sequence spaces one run owns. Separate keys so appending a message
# does not make an event wait behind it -- they are different sequences and
# have no reason to contend.
_LOCK_MESSAGES = 1
_LOCK_EVENTS = 2


def _serialise_writers(conn: Any, run_id: str, space: int) -> None:
    """Make concurrent writers to one run queue instead of race (FR-19).

    Both write paths compute their sequence number as MAX + 1 inside the
    insert. That is SAFE -- two writers cannot produce the same number
    unnoticed, because UNIQUE (run_id, sequence_no) turns the race into an
    error. It is not AVAILABLE: the loser's row is simply not written, and the
    caller gets a psycopg exception for a write that would have succeeded a
    millisecond later. Measured before this: 12 concurrent appends to one run,
    9 committed and 3 died.

    A bounded retry was the obvious alternative and is the wrong one here. Each
    round of contention lets exactly one writer through, so N simultaneous
    writers need N rounds, and any cap small enough to be safe is too small to
    help at the concurrency Phase 2 introduces.

    An advisory lock inverts that: writers queue, every one of them commits,
    and the number of round trips does not grow with contention. It is
    transaction-scoped, so it is released on commit, on rollback, and if this
    process dies -- a crashed writer cannot wedge a run. hashtext() may collide
    across different run ids, which costs two unrelated runs a moment of
    serialisation and can never cost correctness.

    The UNIQUE constraint stays exactly where it is. This lock is about
    availability; the constraint is what makes the invariant true at rest, and
    it still holds if a future writer forgets to take the lock.
    """
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), %s)", (run_id, space))


# FR-204, FR-205 (M60): a run's last stored step, for a run aliased `r` -- its last message, its last
# ModelCalled that is not a compaction's, its assistant messages and whether it has a turn record.
_LAST_STEP_COLUMNS = ("EXISTS (SELECT 1 FROM paused_turns t WHERE t.run_id = r.run_id), lm.role,"
                      " lm.tool_calls IS NOT NULL, mc.turn, mc.stop_reason, ac.n")
_LAST_STEP_JOINS = (
    " LEFT JOIN LATERAL (SELECT role, tool_calls FROM messages WHERE run_id = r.run_id"
    " ORDER BY sequence_no DESC LIMIT 1) lm ON true"
    " LEFT JOIN LATERAL (SELECT (payload->>'turn')::int AS turn, payload->>'stop_reason' AS stop_reason"
    " FROM run_events WHERE run_id = r.run_id AND event_type = 'ModelCalled'"
    " AND payload->>'purpose' IS DISTINCT FROM 'compaction' ORDER BY sequence_no DESC LIMIT 1) mc ON true"
    " LEFT JOIN LATERAL (SELECT count(*) AS n FROM messages WHERE run_id = r.run_id AND role = 'assistant') ac"
    " ON true")
_UNFINISHED_STOPS = ("max_tokens", "content_filter")  # FR-26


def _last_step(columns: Any) -> dict[str, Any]:
    """FR-204 (M60): the columns of _LAST_STEP_COLUMNS read. A last assistant message with no
    ModelCalled of its own -- more assistant messages than turns, possible only with a sink that is not
    the SDK's (FR-202) -- counts its turn from the assistant messages, its stop reason finished if it
    carries tool calls and `end_turn` (a stop) otherwise, declared."""
    has_row, role, has_calls, turn, stop, assistants = columns
    turn, assistants = turn or 0, assistants or 0
    if role == "assistant" and assistants > turn:
        stop = "tool_calls" if has_calls else "end_turn"
    calls = role == "assistant" and bool(has_calls)
    return {"has_row": bool(has_row), "role": role, "has_calls": calls, "turn": max(turn, assistants),
            "stop_reason": stop if role == "assistant" else None,
            # written before M59: a turn whose calls would run, with no record of them
            "no_record": calls and not has_row and stop not in _UNFINISHED_STOPS}


def _claim(conn: Any, run_id: str, tenant_id: str, project_id: str, owner: str, lease_seconds: float, *,
           unleased: bool) -> tuple[str | None, list[str]] | None:
    """FR-197's claim, inside the caller's transaction: the run, its lease lapsed (or null, when
    `unleased`: abandon's, FR-205), and its descendants still running, for `owner`."""
    # The row locked first, so the owner read is the one this claim replaces.
    before = conn.execute("SELECT owner FROM runs WHERE run_id = %s AND tenant_id = %s"
                          " AND project_id = %s FOR UPDATE", (run_id, tenant_id, project_id)).fetchone()
    taken = conn.execute(
        "UPDATE runs SET owner = %s, lease_expires_at = now() + make_interval(secs => %s::float8)"
        " WHERE run_id = %s AND tenant_id = %s AND project_id = %s AND status = 'running'"
        " AND (lease_expires_at < now() OR (%s AND lease_expires_at IS NULL)) RETURNING run_id",
        (owner, lease_seconds, run_id, tenant_id, project_id, unleased)).fetchone()
    if taken is None or before is None:
        return None
    orphans = conn.execute(
        "WITH RECURSIVE tree AS (SELECT run_id FROM runs WHERE parent_run_id = %s"
        " UNION SELECT r.run_id FROM runs r JOIN tree t ON r.parent_run_id = t.run_id)"
        " UPDATE runs SET owner = %s, lease_expires_at = now() + make_interval(secs => %s::float8)"
        " WHERE run_id IN (SELECT run_id FROM tree) AND status = 'running' RETURNING run_id",
        (run_id, owner, lease_seconds)).fetchall()
    return before[0], [str(r[0]) for r in orphans]


# FR-198: a run's pending interruptions decided `cancel` (a tool approval `reject`), source `cancel`.
_DECIDE_CANCEL = (
    "INSERT INTO interruption_decisions (decision_id, interruption_id, tenant_id, project_id, decision,"
    " source, decided_at) SELECT gen_random_uuid(), i.interruption_id, i.tenant_id, i.project_id,"
    " CASE WHEN i.kind = 'tool_approval' THEN 'reject' ELSE 'cancel' END, 'cancel', clock_timestamp()"
    " FROM interruptions i WHERE i.run_id = %s AND {only} NOT EXISTS (SELECT 1 FROM interruption_decisions d"
    " WHERE d.interruption_id = i.interruption_id) RETURNING (SELECT tool_call_id FROM interruptions j"
    " WHERE j.interruption_id = interruption_decisions.interruption_id)")


def _end_orphans(conn: Any, orphans: list[str], owner: str) -> None:
    """FR-197: each orphan a claim took ends `cancelled`, its pending interruptions decided `cancel`."""
    for orphan in orphans:
        _owned(conn, orphan, owner)
        conn.execute(_DECIDE_CANCEL.format(only=""), (orphan,))
        conn.execute("UPDATE runs SET status = 'cancelled', completed_at = now(), lease_expires_at = NULL"
                     " WHERE run_id = %s AND owner = %s AND status = 'running'", (orphan, owner))


_TERMINAL_EVENTS = ("RunCompleted", "RunFailed", "RunCancelled")


def _stored_end(conn: Any, run_id: str) -> dict[str, Any] | None:
    """FR-204 (M60 review A1): the run's terminal event, when it is the run's last event -- written by a
    process that stopped before its terminal row -- else None."""
    row = conn.execute("SELECT event_type, payload FROM run_events WHERE run_id = %s"
                       " ORDER BY sequence_no DESC LIMIT 1", (run_id,)).fetchone()
    return dict(row[1]) if row is not None and row[0] in _TERMINAL_EVENTS else None


def _finish_stored(conn: Any, run_id: str, owner: str, counts: list[Any], orphans: list[str]) -> Any:
    """FR-204 (M60 review A1): in the claim's transaction, the terminal row written from a stored
    terminal event -- its status, these usage counts, cost_usd NULL -- the turn record deleted and the
    orphans ended, with no event written (FR-50). Returns (status, reason, output), or None with no
    stored terminal event."""
    ended = _stored_end(conn, run_id)
    if ended is None:
        return None
    status = ended.get("status")
    conn.execute("UPDATE runs SET status = %s, completed_at = now(), "
                 + ", ".join(f"{name} = %s" for name in PostgresRunStore._USAGE_COLUMNS)
                 + ", cost_usd = NULL, lease_expires_at = NULL WHERE run_id = %s AND owner = %s",
                 (status, *counts, run_id, owner))
    conn.execute("DELETE FROM paused_turns WHERE run_id = %s", (run_id,))
    _end_orphans(conn, orphans, owner)
    last = conn.execute("SELECT role, content FROM messages WHERE run_id = %s ORDER BY sequence_no DESC LIMIT 1",
                        (run_id,)).fetchone()
    output = last[1] if last is not None and last[0] == "assistant" and status != "cancelled" else None
    return status, ended.get("reason"), output


class _Spared(set):
    """FR-205 (M60): the runs reaping spares, with `released`, those of them to release."""

    released: set[str] = frozenset()  # type: ignore[assignment]


class _ReleaseHold:
    """FR-204 (M61 amendment): a run's row held locked while its workspace is released; `close` ends the
    transaction and returns the connection, on a worker thread, whatever the release did."""

    def __init__(self, checkout: Any, transaction: Any) -> None:
        self._checkout, self._transaction = checkout, transaction

    def close(self) -> None:
        try:
            self._transaction.__exit__(None, None, None)
        finally:
            self._checkout.__exit__(None, None, None)


def _owned(conn: Any, run_id: str, owner: str | None) -> None:
    """FR-191 (M55): an owned write lands only while `owner` still owns the run. Reads the run's
    row FOR SHARE inside the caller's transaction, so a claim that replaces the owner waits for
    this write, and no owned write commits after it. No owner, no check: the in-memory store,
    a custom recorder, and every write a run makes as no owner."""
    if owner is None:
        return
    found = conn.execute("SELECT owner FROM runs WHERE run_id = %s FOR SHARE", (run_id,)).fetchone()
    # Only another owner is a takeover. A run with no row (its start failed) is left to the
    # write itself, which refuses it as it always has (M55 regression).
    if found is not None and found[0] != owner:
        from .errors import RunLeaseLost

        raise RunLeaseLost(str(run_id), found[0])


class PostgresEventStore:
    """FR-10. Owns sequence numbering, like the in-memory sink it replaces."""

    def __init__(self, dsn: str, tenant_id: str, project_id: str, run_id: str, owner: str | None = None) -> None:
        self._dsn = dsn
        self._tenant_id = tenant_id
        self._project_id = project_id
        self._run_id = run_id
        # FR-191 (M55): the run's owner, so each event lands only while it still owns the run.
        self._owner = owner
        self._buffer: list[RunEvent] = []

    @property
    def scope(self) -> tuple[str, str, str]:
        """The tenant, project and run this sink writes to, so a writer can check it
        is writing to the run it means (M19, F2)."""
        return (self._tenant_id, self._project_id, self._run_id)

    def emit(
        self, event_type: EventType, payload: dict[str, Any] | None = None, **identifiers: Any
    ) -> RunEvent:
        with _checkout(self._dsn) as conn:
            event = self.write(conn, event_type, payload, **identifiers)
        self.stored(event)
        return event

    def write(
        self, conn: Any, event_type: EventType, payload: dict[str, Any] | None = None, **identifiers: Any
    ) -> RunEvent:
        """One event row on the caller's connection, inside its transaction, returned
        with its stored sequence_no; `stored` then records it here. emit is the two
        together; M20a's append_with_event writes a message in the same transaction."""
        # sequence_no is assigned by the DATABASE below, not here (FR-18).
        # This process's own count is only ever right when this process is the
        # only writer, which stops being true the moment a run has a subagent
        # or is resumed: a second sink starts counting at 1 again and collides
        # with rows already stored. Measured before the fix -- two sinks on one
        # run, the second died with UniqueViolation and one of the two events
        # was lost. Zero is a placeholder that never reaches the database.
        event = RunEvent(
            event_type=event_type,
            tenant_id=self._tenant_id,
            project_id=self._project_id,
            run_id=self._run_id,
            sequence_no=0,
            payload=payload or {},
            **identifiers,
        )
        _serialise_writers(conn, event.run_id, _LOCK_EVENTS)
        _owned(conn, event.run_id, self._owner)  # FR-191: an owned write
        cursor = conn.execute(
            """
            INSERT INTO run_events (
                event_id, schema_version, sequence_no, event_type,
                tenant_id, project_id, run_id,
                agent_id, task_id, tool_call_id, attempt_id,
                parent_event_id, correlation_id, timestamp, payload
            )
            -- Tenancy from the RUN ROW, as messages already does
            -- (DECISION-aed7e4d8). Taking it from the caller let an event
            -- for tenant A's run be filed as tenant B, where it is
            -- invisible in A's trace -- the same decision made
            -- inconsistently one function over, for three rounds.
            --
            -- And the sequence number from the STORED maximum, computed
            -- inside this insert's transaction, exactly as
            -- PostgresSessionStore.append already does (FR-18). Two
            -- concurrent emits cannot both read the same max, and a second
            -- sink continues the sequence instead of restarting it.
            SELECT %s,%s,
                   COALESCE(MAX(e.sequence_no), 0) + 1,
                   %s, r.tenant_id, r.project_id, r.run_id,
                   %s,%s,%s,%s,%s,%s,%s,%s
            FROM runs r LEFT JOIN run_events e ON e.run_id = r.run_id
            WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s
            GROUP BY r.run_id, r.tenant_id, r.project_id
            RETURNING sequence_no
            """,
            (
                event.event_id,
                event.schema_version,
                event.event_type.value,
                event.agent_id,
                event.task_id,
                event.tool_call_id,
                event.attempt_id,
                event.parent_event_id,
                event.correlation_id,
                event.timestamp,
                Jsonb(_json_safe(event.payload)),
                event.run_id,
                self._tenant_id,
                self._project_id,
            ),
        )
        row = cursor.fetchone()
        if row is None:
            # Zero rows means the run does not exist or belongs to another
            # tenant. Raising rather than returning quietly: an event that
            # was not written is an entry the audit trail silently lacks,
            # which is the failure mode this whole milestone is about.
            raise ValueError(
                f"no run {event.run_id!r} for tenant {self._tenant_id!r} / project "
                f"{self._project_id!r}: an event cannot be filed against a run that "
                "does not exist or belongs to someone else"
            )
        # The stored number, not the one this process guessed. events() and the
        # returned RunEvent must agree with the row, or an in-memory trace and
        # a reconstructed one disagree about order -- which is the thing NFR-3
        # exists to prevent.
        return dataclasses.replace(event, sequence_no=row[0])

    def stored(self, event: RunEvent) -> None:
        """An event this store has written and committed, into the run's buffer."""
        # FR-52. Another writer can commit and append between this insert's commit
        # and this append, so arrival order is not sequence order: widened to 6 ms,
        # that window read back [1, 2, 4, 6, 3, 5, ...]. The buffer is kept in
        # sequence_no order instead, under a lock, so RunResult.events and a
        # RunHandle's stream agree with the stored rows.
        with self._order_lock:
            position = len(self._buffer)
            while position and self._buffer[position - 1].sequence_no > event.sequence_no:
                position -= 1
            self._buffer.insert(position, event)

    def events(self) -> tuple[RunEvent, ...]:
        with self._order_lock:
            return tuple(self._buffer)

    # One lock shared by every store: it is held for a few list operations, never
    # across a database call, so sharing it costs nothing measurable.
    _order_lock = threading.Lock()


def _json_safe(value: Any) -> Any:
    """Payloads carry enums and datetimes; JSONB does not.

    Also the last line of defence for the audit trail. The primitives refuse
    unstorable values upstream, but a payload is assembled here from many
    sources -- ids, model names, a stringified object -- and an event that
    cannot be written is an event the trail simply lacks, which is strictly
    worse than one marked as unstorable. So a value that would fail the write
    is replaced with a marker naming the reason, rather than taking the run
    down with it.
    """
    if isinstance(value, dict):
        return {_json_safe(str(k)): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "value") and hasattr(value, "name"):  # Enum
        return _json_safe(value.value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        reason = unstorable_reason(value)
        return value if reason is None else f"{UNSTORABLE}: {reason}"
    rendered = str(value)
    reason = unstorable_reason(rendered)
    return rendered if reason is None else f"{UNSTORABLE}: {reason}"


class PostgresRunStore:
    """The `runs` and `execution_manifests` tables (FR-11)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def start_run(
        self,
        scope: RunScope,
        *,
        agent_spec_id: str,
        max_turns: int,
        model_id: str | None,
        principal_context: dict[str, Any] | None,
        manifest: dict[str, Any],
        parent_run_id: str | None = None,
        task: str | None = None,
    ) -> None:
        """The run row and its manifest are one transaction, not two. With `task` (FR-202, M59)
        the task's USER message is written in it too. With `scope.owner` and
        `scope.lease_seconds` (FR-191, M55) the row also takes its owner and a lease of that many
        seconds by the database's clock, in the same statement.

        AC-6 requires exactly one manifest per run. Written over two
        connections that held only while nothing failed in between: an ordinary
        transient error after the first write left a `runs` row nothing could
        explain -- no manifest, and no RunStarted event either, because the
        emit is sequenced after both writes.

        The manifest is a parameter rather than a follow-up call, so "a run
        exists without its manifest" stops being a state this API can express.
        Either both rows commit or neither does.
        """
        # Every value this statement writes, not the two that were named in a
        # review caveat. Round 6's caveat listed tenant_id, project_id,
        # agent_spec_id and model_id; the repair implemented that list, and
        # round 7 rejected on principal_context -- the one caller-supplied
        # value the caveat had not enumerated. Keyed by column so a new column
        # is added here in the same edit that adds it to the INSERT.
        # Keyed by the column's declared type, not by one predicate for
        # everything: see column_rejection_reason.
        for name, value, sql_type in (
            ("agent_spec_id", agent_spec_id, "TEXT"),
            ("model_id", model_id, "TEXT"),
            ("max_turns", max_turns, "INTEGER"),
            ("principal_context", principal_context, "JSONB"),
            ("manifest", manifest, "JSONB"),
            ("parent_run_id", parent_run_id, "UUID"),
            ("task", task, "TEXT"),  # FR-202 (M59): messages.content
        ):
            reason = column_rejection_reason(value, sql_type)
            if reason is not None:
                raise ValueError(f"{name} cannot be stored: {reason}")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                cursor = conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, tenant_id, project_id, agent_spec_id, status,
                        principal_context, max_turns, model_id, parent_run_id,
                        owner, lease_expires_at
                    )
                    SELECT %s,%s,%s,%s,'running',%s,%s,%s,%s,%s,
                           CASE WHEN %s::float8 IS NULL THEN NULL
                                ELSE now() + make_interval(secs => %s::float8) END
                    -- A parent link may only point INSIDE the child's own
                    -- tenant and project (FR-21, ADR-11). The foreign key
                    -- alone would happily let a run in tenant B name a parent
                    -- in tenant A, which puts one tenant's run id in another
                    -- tenant's row and makes A's lineage readable from B.
                    -- Checked in the same statement as the insert, so there is
                    -- no window between the check and the write.
                    WHERE %s::uuid IS NULL
                       OR EXISTS (
                            SELECT 1 FROM runs parent
                            WHERE parent.run_id = %s::uuid
                              AND parent.tenant_id = %s
                              AND parent.project_id = %s
                          )
                    """,
                    (
                        scope.run_id,
                        scope.tenant_id,
                        scope.project_id,
                        agent_spec_id,
                        Jsonb(principal_context) if principal_context else None,
                        max_turns,
                        model_id,
                        parent_run_id,
                        scope.owner,
                        None if scope.owner is None else scope.lease_seconds,
                        None if scope.owner is None else scope.lease_seconds,
                        parent_run_id,
                        parent_run_id,
                        scope.tenant_id,
                        scope.project_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        f"parent run {parent_run_id!r} does not exist in tenant "
                        f"{scope.tenant_id!r} / project {scope.project_id!r}: a run "
                        "may only descend from one its own tenant can see"
                    )
                self._insert_manifest(conn, scope, manifest)
                if task is not None:
                    # FR-202 (M59): the task with the run, so no run exists without it.
                    _serialise_writers(conn, scope.run_id, _LOCK_MESSAGES)
                    _insert_message(conn, scope, scope.run_id, Message(role=Role.USER, content=task))

    # FR-202 (M59): start_run takes the task and writes it with the run's row, so the loop does not.
    writes_task = True

    # FR-31: the Runner hands this store a run's usage and cost with its status.
    # Declared rather than inferred from finish_run's signature: see Runner._finish.
    records_accounting = True
    # FR-68: and the budget a run held, beside its usage and cost (M17).
    records_budget = True

    # FR-31: the columns migration 0003 created, one per Usage field. Named
    # here rather than read off Usage because they are what the migration made;
    # the M9 persistence test compares every one of them with the RunResult.
    _USAGE_COLUMNS = (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
    )

    def finish_run(
        self,
        scope: RunScope,
        status: str,
        usage: Usage | None = None,
        cost_usd: Decimal | None = None,
        budget_spend: dict[str, Any] | None = None,
        price_table_date: str | None = None,
    ) -> None:
        """Tenant-scoped, like every other statement here.

        history() was scoped by DECISION-e692386f on the premise that NFR-2
        means tenancy is enforced rather than unguessable. Leaving the writes
        and the trace unscoped answered the same question the other way one
        function over, which is worse than either answer consistently applied.

        The run's token totals and cost go in the same statement as its status
        (FR-31), so a terminal row never exists without them. A value no column
        can hold is written NULL rather than failing the write -- accounting
        never fails a run (NFR-11) -- and a caller that passes neither, as every
        caller before M9 did, writes NULL: unknown, not zero.
        """
        counts = [self._bigint_or_null(getattr(usage, name, None)) for name in self._USAGE_COLUMNS]
        self._write_terminal_row(scope, status, counts, cost_usd)
        # The budget columns are accounting, and accounting never fails a run (NFR-11).
        # They are written after the status row is committed, in their own statements,
        # so a value this database cannot hold costs the manifest its budget and never
        # the run its status (round 4, J1).
        if budget_spend is not None or price_table_date is not None:
            try:
                self._write_budget_columns(scope, budget_spend, price_table_date)
            except Exception:  # noqa: BLE001 - the run's status is already recorded
                pass

    def _write_terminal_row(
        self, scope: RunScope, status: str, counts: list[int | None], cost_usd: Decimal | None
    ) -> None:
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                # FR-191 (M55): an owned write, which also clears the lease. Of a run another owner
                # took, it matches nothing, and the run's end is not recorded over its new owner's.
                cursor = conn.execute(
                    "UPDATE runs SET status = %s, completed_at = %s, "
                    + ", ".join(f"{name} = %s" for name in self._USAGE_COLUMNS)
                    + ", cost_usd = %s, lease_expires_at = NULL"
                    " WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
                    " AND (%s::text IS NULL OR owner = %s)",
                    (
                        status,
                        datetime.now(timezone.utc),
                        *counts,
                        self._numeric_or_null(cost_usd),
                        scope.run_id,
                        scope.tenant_id,
                        scope.project_id,
                        scope.owner,
                        scope.owner,
                    ),
                )
                if scope.owner is not None and cursor.rowcount == 0:
                    from .errors import RunLeaseLost

                    found = conn.execute("SELECT owner FROM runs WHERE run_id = %s", (scope.run_id,)).fetchone()
                    if found is not None and found[0] != scope.owner:  # only another owner is a takeover
                        raise RunLeaseLost(scope.run_id, found[0])
                if cursor.rowcount == 1:
                    # FR-202 (M59): a run that ended keeps no turn record -- one a cancel or a failure
                    # left between its assistant message and its TOOL message included.
                    conn.execute("DELETE FROM paused_turns WHERE run_id = %s", (scope.run_id,))

    def _write_budget_columns(
        self, scope: RunScope, budget_spend: dict[str, Any] | None, price_table_date: str | None
    ) -> None:
        with _checkout(self._dsn) as conn:
            _owned(conn, scope.run_id, scope.owner)  # FR-191: an owned write
            if price_table_date is not None:
                # FR-69: the shipped table priced at least one call of this run, which
                # a before_model hook can make true of a run whose recorded model the
                # table does not list (round 3, H5). Only ever filled in, never cleared.
                conn.execute(
                    "UPDATE execution_manifests SET price_table_date = %s"
                    " WHERE run_id = %s AND tenant_id = %s AND project_id = %s AND price_table_date IS NULL",
                    (price_table_date, scope.run_id, scope.tenant_id, scope.project_id),
                )
            if budget_spend is not None:
                # FR-68: the run's final spend, known only now, beside the policy and
                # reservations its manifest already holds.
                conn.execute(
                    "UPDATE execution_manifests SET budget_spend = %s"
                    " WHERE run_id = %s AND tenant_id = %s AND project_id = %s",
                    (Jsonb(budget_spend), scope.run_id, scope.tenant_id, scope.project_id),
                )

    def lease_connection(self, lease_seconds: float) -> Any:
        """P6-D14: the renewer's connection of its own, outside the shared pool, so a pool that
        the runs' own writes fill never starves a renewal. Autocommit; a connect or a statement
        that hangs gives up within one renewal period, and the renewer reconnects: the statement
        within a third of the lease to the millisecond, the connect within it rounded down to a
        whole second (libpq's unit), at least 1 (M55 round 2 F-D). Never on an event loop's
        thread (FR-20), as `_checkout` refuses (M55 round 2 F-C): only the renewer's thread calls it."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            period = lease_seconds / 3
            return psycopg.connect(self._dsn, autocommit=True, connect_timeout=max(1, int(period)),
                                   options=f"-c statement_timeout={int(period * 1000)}")
        raise RuntimeError("lease_connection connects on the event loop thread; only the lease renewer's "
                           "own thread calls it (P6-D14, FR-20)")

    def renew(self, held: list[tuple[str, str]], lease_seconds: float, *, conn: Any = None) -> set[str]:
        """FR-191 (M55): renews, in one statement, the lease of each held (run id, owner) that its
        owner still owns while it runs; returns the ids renewed. A lease that lapsed while still
        owned is renewed too. A row that ended, or that another owner took, is not touched. The
        renewer passes its own `conn` (P6-D14); without one, a pooled connection."""
        if not held:
            return set()
        with contextlib.nullcontext(conn) if conn is not None else _checkout(self._dsn) as conn:
            rows = conn.execute(
                "UPDATE runs r SET lease_expires_at = now() + make_interval(secs => %s::float8)"
                " FROM unnest(%s::uuid[], %s::text[]) AS h(run_id, owner)"
                " WHERE r.run_id = h.run_id AND r.owner = h.owner AND r.status = 'running'"
                " AND r.lease_expires_at IS NOT NULL RETURNING r.run_id",
                (lease_seconds, [run_id for run_id, _ in held], [owner for _, owner in held])).fetchall()
        return {str(r[0]) for r in rows}

    def renew_claims(self, held: list[tuple[str, str, Any]], lease_seconds: float, *, conn: Any = None) -> set[str]:
        """FR-195 (M56): renews, in one statement, each held (key, holder, bound) claim lease its
        holder still holds unlapsed, to a lease from now or its bound if nearer (a NULL bound is
        none); returns the keys renewed. One lapsed or taken is not touched: it stays lost."""
        if not held:
            return set()
        with contextlib.nullcontext(conn) if conn is not None else _checkout(self._dsn) as conn:
            rows = conn.execute(
                "UPDATE claim_leases l SET expires_at = LEAST(now() + make_interval(secs => %s::float8), h.bound)"
                " FROM unnest(%s::text[], %s::uuid[], %s::timestamptz[]) AS h(lock_key, holder, bound)"
                " WHERE l.lock_key = h.lock_key AND l.holder = h.holder AND l.expires_at > now()"
                # A row a write under its key holds FOR SHARE is skipped this tick, never waited
                # on, so one slow write delays no other lease (F1, DECISION-66f9b517).
                " AND l.lock_key IN (SELECT lock_key FROM claim_leases WHERE lock_key = ANY(%s::text[])"
                " FOR UPDATE SKIP LOCKED) RETURNING l.lock_key",
                (lease_seconds, [k for k, _, _ in held], [h for _, h, _ in held], [b for _, _, b in held],
                 [k for k, _, _ in held])).fetchall()
        return {r[0] for r in rows}

    def owners(self, run_ids: list[str], *, conn: Any = None) -> dict[str, str | None]:
        """Each run's owner now, for naming who took a run over (FR-191); on the renewer's `conn`."""
        with contextlib.nullcontext(conn) if conn is not None else _checkout(self._dsn) as conn:
            rows = conn.execute("SELECT run_id, owner FROM runs WHERE run_id = ANY(%s::uuid[])",
                                (list(run_ids),)).fetchall()
        return {str(r[0]): r[1] for r in rows}

    # FR-197 (M57): the manifest fields a resume is compared against, as stored.
    RESUME_COMPARED = ("agent_spec_hash", "instructions_hash", "model_id", "tools_sent", "workspace",
                       "budget_policy", "budget_reservations", "gate_policy", "mcp_servers", "max_output_tokens",
                       "reasoning_effort", "scheduler_limits", "approval_timeout", "role_turns")

    def resume_state(self, run_id: str, tenant_id: str, project_id: str) -> dict[str, Any] | None:
        """FR-197 (M57): what a resume of the run checks before it writes anything, or None for a run
        unknown in this tenancy. One read: the row, its manifest's compared fields, whether it has a
        plan or a paused turn, and whether its lease is live by the database's clock."""
        try:
            uuid.UUID(str(run_id))
        except ValueError:
            return None
        fields = ", ".join(f"m.{name}" for name in self.RESUME_COMPARED)
        with _checkout(self._dsn) as conn:
            row = conn.execute(
                f"SELECT r.status, r.parent_run_id, r.owner, COALESCE(r.lease_expires_at > now(), false),"
                f" r.max_turns, r.principal_context,"
                f" EXISTS (SELECT 1 FROM plan_versions p WHERE p.run_id = r.run_id),"
                f" EXISTS (SELECT 1 FROM paused_turns t WHERE t.run_id = r.run_id AND t.paused),"
                f" r.lease_expires_at IS NULL, {_LAST_STEP_COLUMNS}, {fields},"
                # FR-216 (M68): the answer contract the run started with, None before M68 or without one.
                f" (SELECT e.payload -> 'output_contract' FROM run_events e"
                f" WHERE e.run_id = r.run_id AND e.event_type = 'RunStarted' LIMIT 1)"
                f" FROM runs r LEFT JOIN execution_manifests m ON m.run_id = r.run_id{_LAST_STEP_JOINS}"
                f" WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s",
                (run_id, tenant_id, project_id)).fetchone()
            ended = None if row is None else _stored_end(conn, run_id)
        if row is None:
            return None
        status, parent, owner, live, max_turns, principal, plan, paused, unleased = row[:9]
        last = _last_step(row[9:15])
        return {"status": status, "parent_run_id": parent, "owner": owner, "lease_live": live,
                "max_turns": max_turns, "principal_context": principal, "plan": plan, "paused": paused,
                "no_lease": unleased, "last": last, "ended": ended, "output_contract": row[-1],
                "manifest": dict(zip(self.RESUME_COMPARED, row[15:-1]))}

    def recoverable(self, tenant_id: str, project_id: str, limit: int) -> list[dict[str, Any]]:
        """FR-205 (M60): the tenancy's top-level `running` runs whose lease lapsed by the database's
        clock or is null, newest lapse first, null leases last, ties by run_id -- each with the reason
        a resume would refuse it before comparing a spec, from this one query. Writes nothing."""
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT r.run_id::text, r.owner, r.lease_expires_at,"
                f" EXISTS (SELECT 1 FROM paused_turns t WHERE t.run_id = r.run_id AND t.paused),"
                f" EXISTS (SELECT 1 FROM plan_versions p WHERE p.run_id = r.run_id),"
                f" m.budget_reservations, {_LAST_STEP_COLUMNS}"
                f" FROM runs r LEFT JOIN execution_manifests m ON m.run_id = r.run_id{_LAST_STEP_JOINS}"
                f" WHERE r.tenant_id = %s AND r.project_id = %s AND r.parent_run_id IS NULL"
                f" AND r.status = 'running' AND (r.lease_expires_at IS NULL OR r.lease_expires_at < now())"
                f" ORDER BY r.lease_expires_at DESC NULLS LAST, r.run_id LIMIT %s",
                (tenant_id, project_id, limit)).fetchall()
        found = []
        for run_id, owner, lapsed_at, paused, plan, reservations, *step in rows:
            from .budget import SINGLE_RUN

            refusal = ("plan" if plan else "budget_lease" if set(reservations or {}) - {SINGLE_RUN}
                       else "no lease" if lapsed_at is None else "no turn record" if _last_step(step)["no_record"]
                       else None)
            found.append({"run_id": run_id, "owner": owner, "lapsed_at": lapsed_at, "paused": paused,
                          "refusal": refusal})
        return found

    def claim(self, run_id: str, tenant_id: str, project_id: str, owner: str,
              lease_seconds: float) -> tuple[str | None, list[str]] | None:
        """FR-197 (M57), FR-204 (M60): takes a running run whose lease has lapsed, and its descendants
        still running (P6-D18), for `owner`, in one transaction. Returns (the previous owner, the
        orphans' run ids), or None when the run was not there to take -- of two claims at once,
        exactly one gets it. From M60 it needs no paused_turns row."""
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                return _claim(conn, run_id, tenant_id, project_id, owner, lease_seconds, unleased=False)

    def finish_stored(self, run_id: str, tenant_id: str, project_id: str, owner: str, lease_seconds: float,
                      usage: Any) -> Any:
        """FR-204 (M60 review A1): a run whose terminal event was stored and whose terminal row was not,
        claimed and finished from that event in one transaction, writing no event. Returns
        (status, reason, output), or None when the run was not there to take or has no such event."""
        counts = [self._bigint_or_null(getattr(usage, name, None)) for name in self._USAGE_COLUMNS]
        with _checkout(self._dsn) as conn, conn.transaction():
            claimed = _claim(conn, run_id, tenant_id, project_id, owner, lease_seconds, unleased=False)
            if claimed is None:
                return None
            return _finish_stored(conn, run_id, owner, counts, claimed[1])

    def settle_resumed(self, run_id: str, orphans: list[str], owner: str) -> list[str]:
        """FR-197, FR-198 (M57): what a resume settles first, as `owner`, in one transaction. The run's
        own input requests still pending are decided `cancel` (their calls are OutcomeUnknown), and
        each orphan the claim took ends `cancelled`, its pending interruptions decided `cancel`.
        Returns the tool_call_ids of the run's cancelled input requests. An orphan's stream gets no
        terminal event: its row and decisions are its record (declared)."""
        decide = _DECIDE_CANCEL
        with _checkout(self._dsn) as conn, conn.transaction():
            _owned(conn, run_id, owner)
            conn.execute(decide.format(only="i.kind <> 'tool_approval' AND"), (run_id,))
            # Every input request since the turn paused, this resume's or an earlier one's (pre-review N4).
            asked = [r[0] for r in conn.execute(
                "SELECT DISTINCT i.tool_call_id FROM interruptions i JOIN paused_turns t USING (run_id)"
                " WHERE i.run_id = %s AND i.kind <> 'tool_approval' AND i.created_at >= t.created_at",
                (run_id,))]
            for orphan in orphans:
                _owned(conn, orphan, owner)
                conn.execute(decide.format(only=""), (orphan,))
                conn.execute("UPDATE runs SET status = 'cancelled', completed_at = now(), lease_expires_at = NULL"
                             " WHERE run_id = %s AND owner = %s AND status = 'running'", (orphan, owner))
        return asked

    def abandon(self, run_id: str, tenant_id: str, project_id: str, owner: str, lease_seconds: float,
                reason: str, usage: Any, settle: Any) -> tuple[tuple[str | None, list[str]], list[RunEvent], Any] | None:
        """FR-205 (M60): a lapsed or unleased running run ended `cancelled` in one transaction that begins
        with FR-197's claim, written as `owner`: its pending interruptions decided `cancel`, every call
        of its turn without a result given one -- `settle(calls, finished, started)` returns each as
        (ToolResult, ToolCalled payload) -- in one TOOL message, `RunCancelled` with `reason`, the
        terminal row with `cost_usd` NULL, and its running descendants cancelled. Returns what the
        claim returns and the events written, or None when the run was not there to take (nothing
        written)."""
        scope = RunScope(run_id=run_id, tenant_id=tenant_id, project_id=project_id, owner=owner)
        sink = PostgresEventStore(self._dsn, tenant_id, project_id, run_id, owner=owner)
        written = []
        with _checkout(self._dsn) as conn, conn.transaction():
            claimed = _claim(conn, run_id, tenant_id, project_id, owner, lease_seconds, unleased=True)
            if claimed is None:
                return None
            counts = [self._bigint_or_null(getattr(usage, name, None)) for name in self._USAGE_COLUMNS]
            stored = _finish_stored(conn, run_id, owner, counts, claimed[1])
            if stored is not None:
                # FR-205 (M60 review A1): its terminal event stored, it is finished from that, nothing written.
                return claimed, [], stored
            conn.execute(_DECIDE_CANCEL.format(only=""), (run_id,))
            turn = conn.execute("SELECT sequence_no, finished, started, prepared FROM paused_turns WHERE run_id = %s",
                                (run_id,)).fetchone()
            last = conn.execute("SELECT sequence_no, role, tool_calls FROM messages WHERE run_id = %s"
                                " ORDER BY sequence_no DESC LIMIT 1", (run_id,)).fetchone()
            calls, finished, started, number, marks, ready = [], {}, set(), None, {}, {}
            if turn is not None:
                found = conn.execute("SELECT tool_calls FROM messages WHERE run_id = %s AND sequence_no = %s",
                                     (run_id, turn[0])).fetchone()
                calls, number = list((found or [None])[0] or []), turn[0]
                finished = {int(i): ToolResult(tool_call_id=r["tool_call_id"], content=r["content"],
                                               provenance=_provenance_from_json(r["provenance"]),
                                               is_error=r.get("is_error", False)) for i, r in turn[1].items()}
                started = {int(i) for i in turn[2]}
                # FR-211 (M63): a finished result keeps its stage; a prepared call's hash is its recorded call's
                marks = {int(i): _stage_from_json(r) for i, r in turn[1].items()}
                ready = {int(i): ToolCall(id=e["call"]["id"], name=e["call"]["name"], arguments=e["call"]["arguments"])
                         for i, e in (turn[3] or {}).items()}
            elif last is not None and last[1] == "assistant" and last[2] and _last_step(conn.execute(
                    f"SELECT {_LAST_STEP_COLUMNS} FROM runs r{_LAST_STEP_JOINS} WHERE r.run_id = %s",
                    (run_id,)).fetchone())["no_record"]:
                # No turn record (before M59): every call may have run. An unfinished stop reason's calls
                # never ran, and get no results, as the live path gives them none (pre-review F4).
                calls, number = list(last[2]), last[0]
                started = set(range(len(calls)))
            if calls:
                settled = settle([ToolCall(id=c["id"], name=c["name"], arguments=c.get("arguments") or {})
                                  for c in calls], finished, started, number)
                _serialise_writers(conn, run_id, _LOCK_MESSAGES)
                from .recording import CallStage

                # FR-211: a call never finished is `unknown` when started, else `cancelled`; a result
                # finished before M63 has no stage, so the message records none.
                stages = [marks.get(i) if i in finished else CallStage("unknown" if i in started else "cancelled",
                                                                       ready.get(i))
                          for i in range(len(settled))]
                _insert_message(conn, scope, run_id, Message(role=Role.TOOL, tool_results=tuple(r for r, _ in settled)),
                                None if any(mark is None for mark in stages) else stages)
                for result, payload in settled:
                    if payload is not None:
                        written.append(sink.write(conn, EventType.TOOL_CALLED, payload,
                                                  tool_call_id=result.tool_call_id))
            turns = conn.execute("SELECT COALESCE(max((payload->>'turn')::int), 0) FROM run_events WHERE run_id = %s"
                                 " AND event_type = 'ModelCalled' AND payload->>'purpose' IS DISTINCT FROM"
                                 " 'compaction'", (run_id,)).fetchone()[0]
            written.append(sink.write(conn, EventType.RUN_CANCELLED, {"status": "cancelled", "turns": turns, "reason": reason,
                                                        "started_at": None, "duration_ms": 0.0}))
            counts = [self._bigint_or_null(getattr(usage, name, None)) for name in self._USAGE_COLUMNS]
            conn.execute("UPDATE runs SET status = 'cancelled', completed_at = now(), "
                         + ", ".join(f"{name} = %s" for name in self._USAGE_COLUMNS)
                         + ", cost_usd = NULL, lease_expires_at = NULL WHERE run_id = %s AND owner = %s",
                         (*counts, run_id, owner))
            conn.execute("DELETE FROM paused_turns WHERE run_id = %s", (run_id,))
            _end_orphans(conn, claimed[1], owner)
        return claimed, written, None

    def recovered_before(self, run_id: str) -> bool:
        """FR-204 (M60, pre-review F1): whether an earlier recovery made the run's cost unknown -- a
        RunResumed with `recovered` true -- since it stays unknown from then on (P6-D26)."""
        with _checkout(self._dsn) as conn:
            return conn.execute("SELECT EXISTS (SELECT 1 FROM run_events WHERE run_id = %s AND event_type ="
                                " 'RunResumed' AND payload->>'recovered' = 'true')", (run_id,)).fetchone()[0]

    def announced_decisions(self, run_id: str) -> set[str]:
        """FR-197 (pre-review F4-1): the interruptions whose ApprovalDecided is on the run's stream."""
        with _checkout(self._dsn) as conn:
            rows = conn.execute("SELECT payload->>'interruption' FROM run_events WHERE run_id = %s"
                                " AND event_type = 'ApprovalDecided'", (run_id,)).fetchall()
        return {r[0] for r in rows if r[0]}

    def run_workspace(self, run_id: str) -> tuple[str, str] | None:
        """FR-199 (M57): the run's own workspace not yet removed, as (workspace_id, provider), or None."""
        with _checkout(self._dsn) as conn:
            row = conn.execute("SELECT workspace_id::text, provider FROM workspaces WHERE run_id = %s"
                               " AND removed_at IS NULL AND scope <> 'plan' ORDER BY created_at DESC LIMIT 1",
                               (run_id,)).fetchone()
        return None if row is None else (row[0], row[1])

    def paused_turn(self, run_id: str) -> dict[str, Any] | None:
        """FR-197 (M57): the run's paused turn as recorded, with its results and calls decoded."""
        with _checkout(self._dsn) as conn:
            row = conn.execute(
                "SELECT t.sequence_no, t.finished, t.prepared, t.started, ARRAY(SELECT i.interruption_id::text"
                " FROM interruptions i WHERE i.run_id = t.run_id AND NOT EXISTS (SELECT 1 FROM interruption_decisions d"
                " WHERE d.interruption_id = i.interruption_id) ORDER BY i.created_at, i.interruption_id)"
                ", t.paused FROM paused_turns t WHERE t.run_id = %s", (run_id,)).fetchone()
        if row is None:
            return None
        sequence_no, finished, prepared, started, undecided, paused = row
        return {
            "sequence_no": sequence_no,
            "paused": paused,  # FR-202 (M59)
            # FR-211 (M63): each finished result's stage and hash, kept for the turn's TOOL message
            "stages": {int(i): mark for i, r in finished.items() if (mark := _stage_from_json(r)) is not None},
            "finished": {int(i): ToolResult(tool_call_id=r["tool_call_id"], content=r["content"],
                                            provenance=_provenance_from_json(r["provenance"]),
                                            is_error=r.get("is_error", False)) for i, r in finished.items()},
            "prepared": {int(i): (ToolCall(id=p["call"]["id"], name=p["call"]["name"],
                                           arguments=p["call"]["arguments"]), p["interruption_id"])
                         for i, p in prepared.items()},
            "started": [int(i) for i in started],
            "undecided": [i for i in undecided
                          if i in {p["interruption_id"] for p in prepared.values()}],
        }

    def spend_events(self, run_ids: list[str]) -> list[tuple[str, dict[str, Any]]]:
        """FR-197 (M57): the ModelCalled and WorkspaceCommandEnded payloads of these runs, in order,
        from which a resume rebuilds spend, usage and turns."""
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                "SELECT run_id, event_type, payload FROM run_events WHERE run_id = ANY(%s::uuid[])"
                " AND event_type IN ('ModelCalled', 'WorkspaceCommandEnded') ORDER BY run_id, sequence_no",
                (list(run_ids),)).fetchall()
        return [(str(r), t, p) for r, t, p in rows]

    def children(self, run_id: str) -> list[tuple[str, str]]:
        """FR-197 (M57): the run's descendants, for its spend and its delegation task count."""
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                "WITH RECURSIVE tree AS (SELECT run_id, parent_run_id FROM runs WHERE parent_run_id = %s"
                " UNION SELECT r.run_id, r.parent_run_id FROM runs r JOIN tree t ON r.parent_run_id = t.run_id)"
                " SELECT run_id, parent_run_id FROM tree", (run_id,)).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def turn_prepared(self, run_id: str, prepared: dict[int, ToolCall], finished: dict[int, ToolResult], *,
                      owner: str | None, stages: dict[int, Any] | None = None) -> None:
        """FR-202 (M59): a batch of the run's recorded turn is prepared -- each call's post-hook ToolCall,
        and the result of each refused at steps 1 to 5 -- before any of it reaches step 6. An owned write
        (FR-191); a turn with no row fails it, so the batch runs none of its calls."""
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, run_id, owner)
                cursor = conn.execute(
                    "UPDATE paused_turns SET prepared = prepared || %s, finished = finished || %s WHERE run_id = %s",
                    (_prepared_json({i: (c, None) for i, c in prepared.items()}),
                     _finished_json(conn, finished, stages), run_id))
                if cursor.rowcount != 1:
                    raise ValueError(f"run {run_id!r} has no turn record to prepare a batch in")

    def paused_call_started(self, run_id: str, position: int, *, owner: str | None) -> None:
        """FR-196 (M57): a prepared call of the run's paused turn has its slot and is about to
        reach its step 6. An owned write (FR-191)."""
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, run_id, owner)
                conn.execute("UPDATE paused_turns SET started = started || to_jsonb(%s::int)"
                             " WHERE run_id = %s AND NOT started @> to_jsonb(%s::int)", (position, run_id, position))

    def paused_call_finished(self, run_id: str, position: int, result: ToolResult, *, owner: str | None,
                             stages: Any = None) -> None:
        """FR-196 (M57): a started call ended; its result moves from `started` to `finished`.
        An owned write (FR-191). `stages` (FR-211, M63): its one CallStage, stored with it."""
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, run_id, owner)
                # `jsonb - int` drops an element by index, so the position is dropped by value.
                conn.execute("UPDATE paused_turns SET started = (SELECT COALESCE(jsonb_agg(e), '[]'::jsonb)"
                             " FROM jsonb_array_elements(started) e WHERE e <> to_jsonb(%s::int)),"
                             " finished = jsonb_set(finished, ARRAY[%s::text], %s)"
                             " WHERE run_id = %s",
                             (position, str(position),
                              Jsonb(_result_to_json(result, None if stages is None else _stages_json(conn, [stages])[0])),
                              run_id))

    def confirm(self, scope: RunScope, lease_seconds: float) -> None:
        """FR-191's check before acting: renews the run's lease while `scope.owner` still owns
        it, and raises RunLeaseLost otherwise. No owner, no check."""
        if scope.owner is None:
            return
        with _checkout(self._dsn) as conn:
            found = conn.execute(
                "UPDATE runs SET lease_expires_at = now() + make_interval(secs => %s::float8)"
                " WHERE run_id = %s AND owner = %s AND status = 'running' RETURNING run_id",
                (lease_seconds, scope.run_id, scope.owner)).fetchone()
            if found is None:
                from .errors import RunLeaseLost

                now = conn.execute("SELECT owner FROM runs WHERE run_id = %s", (scope.run_id,)).fetchone()
                # Only another owner is a takeover: a run whose row was never written (its start
                # failed) or that has ended under this owner is not (M55 regression).
                if now is not None and now[0] != scope.owner:
                    raise RunLeaseLost(scope.run_id, now[0])

    @staticmethod
    def _bigint_or_null(value: Any) -> int | None:
        """A token count as a BIGINT column holds it, or None if it cannot.

        Usage keeps any int a provider sends, and psycopg refuses one past the
        interpreter's digit limit before the database is even asked.
        """
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if -(2**63) <= value < 2**63 else None

    @staticmethod
    def _numeric_or_null(value: Any) -> Decimal | None:
        """A cost as a NUMERIC column holds it: at most 131072 digits before the
        point and 16383 after. None otherwise, and for anything not a finite
        Decimal."""
        try:
            if not isinstance(value, Decimal) or not value.is_finite():
                return None
            if value.as_tuple().exponent < -16383 or value.adjusted() >= 131072:
                return None
            return value
        except Exception:  # noqa: BLE001 - accounting never fails a run
            return None

    def write_manifest(self, scope: RunScope, manifest: dict[str, Any]) -> None:
        """Write a manifest for a run that already exists.

        Not on the Runner's path -- `start_run` writes the manifest atomically
        with the run row. This one cannot reintroduce that defect: it only ever
        adds a manifest, so it cannot leave a run without one. A second call
        for the same run is refused by the primary key, not by care.
        """
        with _checkout(self._dsn) as conn:
            self._insert_manifest(conn, scope, manifest)

    @staticmethod
    def _insert_manifest(
        conn: psycopg.Connection, scope: RunScope, manifest: dict[str, Any]
    ) -> None:
        """Takes the caller's connection so it can join an open transaction.

        Three columns arrived with migration 0003 (FR-31): the effective output
        limit, the reasoning effort, and the prices the run was costed with.
        The last arrived with 0004 (FR-43): the scheduler limits the run
        executed under. Each is NULL for a manifest built without it.
        """
        pricing = manifest.get("pricing")
        scheduler_limits = manifest.get("scheduler_limits")
        # FR-68, FR-69 (0008): what this run was allowed to spend, and the date of the
        # shipped price table when that table is what priced it. NULL when neither
        # applies, as for every manifest written before 0008.
        budget_policy = manifest.get("budget_policy")
        budget_reservations = manifest.get("budget_reservations")
        # FR-77 (0009): the tools the run was sent; NULL for every manifest before it.
        tools_sent = manifest.get("tools_sent")
        # FR-101 (0012): the gate policy; NULL for an ungated run and every one before it.
        gate_policy = manifest.get("gate_policy")
        # FR-116 (0014): NULL for every manifest before M30.
        approval_timeout = manifest.get("approval_timeout")
        # FR-123 (0016): NULL for every manifest before M33.
        mcp_servers = manifest.get("mcp_servers")
        # FR-140 (0019): NULL for a run without a workspace, and every manifest before M38.
        workspace = manifest.get("workspace")
        # FR-176, FR-177 (0028): NULL for a run without a preset or role_turns, and every manifest before M49.
        preset = manifest.get("preset")
        role_turns = manifest.get("role_turns")
        conn.execute(
            """
                INSERT INTO execution_manifests (
                    run_id, tenant_id, project_id, sdk_version, agent_spec_hash,
                    instructions_hash, model_id, model_version,
                    model_adapter_version, tool_spec_hashes, policy_version,
                    max_output_tokens, reasoning_effort, pricing, scheduler_limits,
                    budget_policy, budget_reservations, price_table_date, tools_sent, gate_policy,
                    approval_timeout, mcp_servers, workspace, preset, role_turns
                )
                -- Tenancy from the run row, as everywhere else. Inside
                -- start_run the row is written in this same transaction, so
                -- the SELECT sees it.
                SELECT r.run_id, r.tenant_id, r.project_id, %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                FROM runs r
                WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s
            """,
            (
                manifest["sdk_version"],
                manifest["agent_spec_hash"],
                manifest["instructions_hash"],
                manifest.get("model_id"),
                manifest.get("model_version"),
                manifest.get("model_adapter_version"),
                Jsonb(manifest.get("tool_spec_hashes") or []),
                manifest.get("policy_version"),
                manifest.get("max_output_tokens"),
                manifest.get("reasoning_effort"),
                Jsonb(pricing) if pricing is not None else None,
                Jsonb(scheduler_limits) if scheduler_limits is not None else None,
                Jsonb(budget_policy) if budget_policy is not None else None,
                Jsonb(budget_reservations) if budget_reservations is not None else None,
                manifest.get("price_table_date"),
                Jsonb(tools_sent) if tools_sent is not None else None,
                Jsonb(gate_policy) if gate_policy is not None else None,
                approval_timeout,
                Jsonb(mcp_servers) if mcp_servers is not None else None,
                Jsonb(workspace) if workspace is not None else None,
                Jsonb(preset) if preset is not None else None,
                Jsonb(role_turns) if role_turns is not None else None,
                scope.run_id,
                scope.tenant_id,
                scope.project_id,
            ),
        )

    def get_run(self, scope: RunScope) -> dict[str, Any] | None:
        # The usage columns and cost_usd are appended after parent_run_id, so
        # no key an earlier caller reads changes (FR-31).
        keys = (
            "run_id", "tenant_id", "project_id", "agent_spec_id", "status",
            "principal_context", "max_turns", "model_id", "started_at",
            "completed_at", "parent_run_id", *self._USAGE_COLUMNS, "cost_usd",
        )
        with _checkout(self._dsn) as conn:
            row = conn.execute(
                f"SELECT {', '.join(keys)} FROM runs"
                " WHERE run_id = %s AND tenant_id = %s AND project_id = %s",
                (scope.run_id, scope.tenant_id, scope.project_id),
            ).fetchone()
        if row is None:
            return None
        return dict(zip(keys, row))


class PostgresTrace:
    """AC-7: reconstruct a run from persisted state PLUS ordered events.

    Events alone were never the source of truth, so this reads all three and
    says so in its shape rather than pretending the event stream is enough.
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._runs = PostgresRunStore(dsn)

    def reconstruct(self, scope: RunScope) -> dict[str, Any]:
        """AC-7's own vehicle, so it enforces tenancy rather than deciding it
        differently from the store it reads beside."""
        run = self._runs.get_run(scope)
        tenancy = (scope.run_id, scope.tenant_id, scope.project_id)
        with _checkout(self._dsn) as conn:
            messages = conn.execute(
                "SELECT sequence_no, role, content, tool_calls, tool_results"
                " FROM messages WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
                " ORDER BY sequence_no",
                tenancy,
            ).fetchall()
            events = conn.execute(
                "SELECT sequence_no, event_type, payload, timestamp"
                " FROM run_events WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
                " ORDER BY sequence_no",
                tenancy,
            ).fetchall()
            manifest = conn.execute(
                "SELECT sdk_version, agent_spec_hash, instructions_hash, model_id,"
                " model_version, model_adapter_version, tool_spec_hashes, policy_version"
                " FROM execution_manifests"
                " WHERE run_id = %s AND tenant_id = %s AND project_id = %s",
                tenancy,
            ).fetchone()
        return {
            "run": run,
            "messages": [
                {"sequence_no": m[0], "role": m[1], "content": m[2],
                 "tool_calls": m[3], "tool_results": m[4]}
                for m in messages
            ],
            "events": [
                {"sequence_no": e[0], "event_type": e[1], "payload": e[2], "timestamp": e[3]}
                for e in events
            ],
            "manifest": manifest,
        }


def run_record(dsn: str, run_id: str, tenant_id: str, project_id: str) -> dict[str, Any] | None:
    """FR-208 (M62): everything stored of one run, read in one REPEATABLE READ, READ ONLY
    transaction so a run still being written is one snapshot. None for a run unknown in this
    tenancy, naming nothing of another (NFR-67). Writes nothing."""
    try:
        wanted = str(uuid.UUID(str(run_id)))
    except ValueError:
        return None
    usage = ", ".join(f"r.{c}" for c in PostgresRunStore._USAGE_COLUMNS)
    with _checkout(dsn) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            row = conn.execute(
                f"SELECT r.status, r.owner, r.lease_expires_at, r.parent_run_id::text, {usage}, r.cost_usd"
                " FROM runs r WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s",
                (wanted, tenant_id, project_id)).fetchone()
            if row is None:
                return None
            tenancy = (wanted, tenant_id, project_id)

            def rows(sql: str) -> list[Any]:
                return conn.execute(sql, tenancy).fetchall()

            scoped = "WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
            manifest = conn.execute(f"SELECT to_jsonb(m) FROM execution_manifests m {scoped}", tenancy).fetchone()
            messages = rows(f"SELECT sequence_no, role, content, tool_calls, tool_results FROM messages {scoped}"
                            " ORDER BY sequence_no")
            events = rows(f"SELECT sequence_no, event_type, payload, tool_call_id FROM run_events {scoped}"
                          " ORDER BY sequence_no")
            interruptions = rows(
                "SELECT to_jsonb(i), to_jsonb(d) FROM interruptions i LEFT JOIN interruption_decisions d"
                " ON d.interruption_id = i.interruption_id WHERE i.run_id = %s AND i.tenant_id = %s"
                " AND i.project_id = %s ORDER BY i.created_at, i.interruption_id")
            commands = rows(f"SELECT to_jsonb(c) FROM workspace_commands c {scoped} ORDER BY c.started_at")
            paused = conn.execute(f"SELECT to_jsonb(t) FROM paused_turns t {scoped}", tenancy).fetchone()
            children = rows("SELECT run_id::text FROM runs WHERE parent_run_id = %s AND tenant_id = %s"
                            " AND project_id = %s ORDER BY started_at, run_id")
            # FR-211 (M63): each model call's recorded answer, joined to its ModelCalled by event_seq.
            answers = rows(f"SELECT to_jsonb(a) FROM model_answers a {scoped} ORDER BY ordinal")
            plans = rows(f"SELECT to_jsonb(p) FROM plan_versions p {scoped} ORDER BY version")
            nodes = rows(f"SELECT to_jsonb(n) FROM plan_node_states n {scoped} ORDER BY version, node_id")
    status, owner, lease, parent, *spent = row
    return {
        "run_id": wanted, "tenant_id": tenant_id, "project_id": project_id,
        "status": status, "owner": owner, "lease_expires_at": lease, "parent_run_id": parent,
        "usage": dict(zip(PostgresRunStore._USAGE_COLUMNS, spent[:-1])), "cost_usd": spent[-1],
        "manifest": None if manifest is None else manifest[0],
        "messages": [{"sequence_no": m[0], "role": m[1], "content": m[2], "tool_calls": m[3] or [],
                      "tool_results": m[4] or []} for m in messages],
        "events": [{"sequence_no": e[0], "event_type": e[1], "payload": e[2] or {}, "tool_call_id": e[3]}
                   for e in events],
        "interruptions": [{"interruption": i, "decision": d} for i, d in interruptions],
        "commands": [c[0] for c in commands],
        "paused_turn": None if paused is None else paused[0],
        "children": [c[0] for c in children],
        "plans": [p[0] for p in plans], "nodes": [n[0] for n in nodes],
        "answers": [a[0] for a in answers],
    }


# --- artifacts (FR-54, FR-55) --------------------------------------------------------


async def _write_then_honour_cancellation(function: Any, *args: Any) -> Any:
    """A write on a worker thread that, once started, finishes before a cancellation
    of the caller is reported.

    Cancelling an asyncio.to_thread call does not stop a thread already running it
    and drops one still queued (KNOWLEDGE-e22f787f), so a caller that gave up could
    see a row appear after it moved on, or not appear at all. The write is shielded
    and awaited to its end, and CancelledError is then raised as the caller asked.
    Unlike a run's store calls (RunControl.store), the cancellation is not absorbed:
    an artifact store has no checkpoint to stop at later.
    """
    future = asyncio.ensure_future(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 - the cancellation is what the caller hears
                break
        raise


_ARTIFACT_COLUMNS = (
    "artifact_id, tenant_id, project_id, uri, mime_type, content_hash, size, created_by_agent,"
    " source_run, source_task, provenance, classification, created_at, expires_at"
)


def _artifact_from_row(row: tuple) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=str(row[0]),
        tenant_id=row[1],
        project_id=row[2],
        uri=row[3],
        mime_type=row[4],
        content_hash=row[5],
        size=int(row[6]),
        created_by_agent=row[7],
        source_run=str(row[8]) if row[8] is not None else None,
        source_task=row[9],
        provenance=_provenance_from_json(row[10]),
        classification=row[11],
        created_at=row[12],
        expires_at=row[13],
    )


class PostgresArtifactStore:
    """FR-55's durable store: the artifacts table (migration 0006), bound to one
    tenant and project.

    Every statement is filtered by the store's tenant and project, and every read
    also by expiry, so another scope's artifact, a deleted one, an expired one and
    an unknown id are the same "no row". I/O runs on worker threads through the
    pool (FR-20), and content is read through a binary cursor, so a 10 MiB read
    does not travel as hex (KNOWLEDGE-b0e097e4).
    """

    def __init__(
        self,
        dsn: str,
        tenant_id: str,
        project_id: str,
        *,
        max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        refuse_bad_scope(tenant_id, project_id)
        self._dsn = dsn
        self._tenant_id = tenant_id
        self._project_id = project_id
        self._cap = checked_cap(max_content_bytes)
        self._clock = clock if clock is not None else utc_now

    def for_scope(self, tenant_id: str, project_id: str) -> PostgresArtifactStore:
        """A store over the same database, bound to another tenant and project."""
        return PostgresArtifactStore(
            self._dsn, tenant_id, project_id, max_content_bytes=self._cap, clock=self._clock
        )

    async def put(
        self,
        content: bytes,
        *,
        mime_type: str,
        provenance: ContentProvenance,
        created_by_agent: str,
        source_run: str | None = None,
        classification: str | None = None,
        expires_at: datetime | None = None,
        source_task: str | None = None,
    ) -> ArtifactRef:
        ref, data = prepare_put(
            content,
            tenant_id=self._tenant_id,
            project_id=self._project_id,
            mime_type=mime_type,
            provenance=provenance,
            created_by_agent=created_by_agent,
            source_run=source_run,
            classification=classification,
            expires_at=expires_at,
            now=self._clock(),
            max_content_bytes=self._cap,
            source_task=source_task,
        )
        try:
            await _write_then_honour_cancellation(self._insert, ref, data)
        except asyncio.CancelledError:
            # The caller never receives this ref, so nothing could reach the artifact
            # by its id: a cancelled put takes back what it wrote, shielded the same
            # way. If the removal fails too, the row stays, and the cancellation is
            # still what the caller hears.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await _write_then_honour_cancellation(self._remove, ref.artifact_id)
            raise
        return ref

    def _remove(self, artifact_id: str) -> None:
        with _checkout(self._dsn) as conn:
            conn.execute(
                "DELETE FROM artifacts WHERE artifact_id = %s AND tenant_id = %s AND project_id = %s",
                (artifact_id, self._tenant_id, self._project_id),
            )

    def _insert(self, ref: ArtifactRef, data: bytes) -> None:
        with _checkout(self._dsn) as conn:
            cursor = conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, tenant_id, project_id, uri, mime_type, content_hash, size,
                    created_by_agent, source_run, source_task, provenance, classification,
                    created_at, expires_at, content
                )
                SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s::uuid, %s, %s, %s, %s, %s, %s
                -- A source run must belong to this artifact's own tenant and project,
                -- checked in the same statement as the insert, as start_run checks a
                -- parent run (FR-21, FR-55).
                WHERE %s::uuid IS NULL
                   OR EXISTS (
                        SELECT 1 FROM runs r
                        WHERE r.run_id = %s::uuid AND r.tenant_id = %s AND r.project_id = %s
                      )
                """,
                (
                    ref.artifact_id,
                    ref.tenant_id,
                    ref.project_id,
                    ref.uri,
                    ref.mime_type,
                    ref.content_hash,
                    ref.size,
                    ref.created_by_agent,
                    ref.source_run,
                    ref.source_task,
                    Jsonb(_provenance_to_json(ref.provenance)),
                    ref.classification,
                    ref.created_at,
                    ref.expires_at,
                    data,
                    ref.source_run,
                    ref.source_run,
                    ref.tenant_id,
                    ref.project_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("source_run must be a run of this store's tenant and project")

    def _select(self, key: str, now: datetime, with_content: bool) -> tuple | None:
        columns = _ARTIFACT_COLUMNS + (", content" if with_content else "")
        with _checkout(self._dsn) as conn:
            with conn.cursor(binary=True) as cursor:
                return cursor.execute(
                    f"SELECT {columns} FROM artifacts"
                    " WHERE artifact_id = %s AND tenant_id = %s AND project_id = %s"
                    " AND (expires_at IS NULL OR expires_at > %s)",
                    (key, self._tenant_id, self._project_id, now),
                ).fetchone()

    async def _visible(self, artifact_id: Any, with_content: bool) -> tuple:
        key = canonical_id(artifact_id)
        row = None if key is None else await asyncio.to_thread(self._select, key, self._clock(), with_content)
        if row is None:
            raise not_found(artifact_id)
        return row

    async def get(self, artifact_id: str) -> bytes:
        row = await self._visible(artifact_id, with_content=True)
        content = bytes(row[14])
        if hashlib.sha256(content).hexdigest() != row[5]:
            raise integrity_error(artifact_id)
        return content

    async def metadata(self, artifact_id: str) -> ArtifactRef:
        return _artifact_from_row(await self._visible(artifact_id, with_content=False))

    def _delete(self, key: str, now: datetime) -> int:
        with _checkout(self._dsn) as conn:
            return conn.execute(
                "DELETE FROM artifacts WHERE artifact_id = %s AND tenant_id = %s AND project_id = %s"
                " AND (expires_at IS NULL OR expires_at > %s)",
                (key, self._tenant_id, self._project_id, now),
            ).rowcount

    async def delete(self, artifact_id: str) -> None:
        key = canonical_id(artifact_id)
        removed = 0 if key is None else await _write_then_honour_cancellation(self._delete, key, self._clock())
        if removed != 1:
            raise not_found(artifact_id)

    def _expire(self, now: datetime) -> int:
        with _checkout(self._dsn) as conn:
            return conn.execute(
                "DELETE FROM artifacts WHERE tenant_id = %s AND project_id = %s AND expires_at <= %s",
                (self._tenant_id, self._project_id, now),
            ).rowcount

    async def expire(self) -> int:
        return await _write_then_honour_cancellation(self._expire, self._clock())


class PostgresRunStateStore:
    """FR-65, FR-66's durable RunStateStore: plan_versions and plan_node_states
    (migration 0007), bound to one tenant and project.

    Every statement is filtered by the store's tenant and project, and they lead every
    key, so another scope's plan and an unknown one are the same "not found", and a
    plan id another scope uses neither blocks nor reveals anything (DECISION-6d073ac0,
    F1). A version is only ever inserted, never updated; its document is stored as the
    exact text it was hashed over, and a row whose text no longer hashes to its stored
    plan_hash is refused on read with PlanIntegrityError (F3). A transition locks its
    node's row, so two transitions of one node cannot both leave a final status; the
    event is emitted after the row is committed, on the same worker thread, through the
    run's own sink. I/O runs on worker threads through the pool (FR-20).
    """

    def __init__(self, dsn: str, tenant_id: str, project_id: str) -> None:
        refuse_bad_scope(tenant_id, project_id)
        self._dsn = dsn
        self._tenant_id = tenant_id
        self._project_id = project_id

    def for_scope(self, tenant_id: str, project_id: str) -> PostgresRunStateStore:
        """A store over the same database, bound to another tenant and project."""
        return PostgresRunStateStore(self._dsn, tenant_id, project_id)

    def _scope(self) -> tuple[str, str]:
        return self._tenant_id, self._project_id

    async def put_plan(self, plan: PlanVersion) -> None:
        if not isinstance(plan, PlanVersion):
            raise InvalidPlan(f"put_plan needs a PlanVersion, got {type(plan).__name__}")
        await _write_then_honour_cancellation(self._insert_plan, plan)

    def _insert_plan(self, plan: PlanVersion) -> None:
        tenant_id, project_id = self._scope()
        with _checkout(self._dsn) as conn, conn.transaction():
            # One plan at a time per scope and plan id, so two runs cannot both find the
            # id unclaimed and both store under it. A hash collision only serialises.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (json.dumps([tenant_id, project_id, plan.plan_id]),),
            )
            if conn.execute(
                "SELECT 1 FROM runs WHERE run_id = %s AND tenant_id = %s AND project_id = %s",
                (plan.run_id, tenant_id, project_id),
            ).fetchone() is None:
                raise InvalidPlan(f"run {plan.run_id} is not a run of this store's tenant and project")
            parent_id, parent_version = plan.parent_plan if plan.parent_plan is not None else (None, None)
            # The parent first: it is what the caller named.
            if parent_id is not None and conn.execute(
                "SELECT 1 FROM plan_versions WHERE plan_id = %s AND version = %s AND run_id = %s"
                " AND tenant_id = %s AND project_id = %s",
                (parent_id, parent_version, plan.run_id, tenant_id, project_id),
            ).fetchone() is None:
                raise InvalidPlan(f"parent_plan {plan.parent_plan} is not a stored version of this run's plans")
            owner = conn.execute(
                "SELECT run_id FROM plan_versions WHERE tenant_id = %s AND project_id = %s AND plan_id = %s LIMIT 1",
                (tenant_id, project_id, plan.plan_id),
            ).fetchone()
            if owner is not None and str(owner[0]) != plan.run_id:
                raise InvalidPlan(f"plan {plan.plan_id} belongs to run {owner[0]}, not run {plan.run_id}")
            inserted = conn.execute(
                "INSERT INTO plan_versions (tenant_id, project_id, plan_id, version, run_id,"
                " parent_plan_id, parent_version, plan_hash, document, created_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (tenant_id, project_id, plan_id, version) DO NOTHING RETURNING 1",
                (tenant_id, project_id, plan.plan_id, plan.version, plan.run_id, parent_id, parent_version,
                 plan.plan_hash, canonical_text(plan.to_document()), plan.created_at),
            ).fetchone()
            if inserted is None:
                raise InvalidPlan(f"plan {plan.plan_id} version {plan.version} is already stored")
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO plan_node_states (plan_id, version, node_id, run_id, tenant_id, project_id, status)"
                    " VALUES (%s, %s, %s, %s, %s, %s, 'pending')",
                    [(plan.plan_id, plan.version, item.node_id, plan.run_id, tenant_id, project_id) for item in plan.nodes],
                )

    @staticmethod
    def _addressable(plan_id: Any, version: Any) -> bool:
        return type(plan_id) is str and column_rejection_reason(plan_id, "UUID") is None and type(version) is int

    async def get_plan(self, plan_id: str, version: int) -> PlanVersion:
        rows = await asyncio.to_thread(self._select_versions, plan_id, version)
        if not rows:
            raise PlanNotFound(f"no plan {plan_id} version {version} in this scope")
        return rows[0]

    async def versions(self, plan_id: str) -> tuple[PlanVersion, ...]:
        return tuple(await asyncio.to_thread(self._select_versions, plan_id, None))

    def _select_versions(self, plan_id: Any, version: int | None) -> list[PlanVersion]:
        if not self._addressable(plan_id, 1 if version is None else version):
            return []
        sql = (
            "SELECT version, run_id, parent_plan_id, parent_version, document, created_at, plan_hash"
            " FROM plan_versions WHERE plan_id = %s AND tenant_id = %s AND project_id = %s"
        )
        params: tuple[Any, ...] = (plan_id, *self._scope())
        if version is not None:
            sql, params = sql + " AND version = %s", params + (version,)
        with _checkout(self._dsn) as conn:
            rows = conn.execute(sql + " ORDER BY version", params).fetchall()
        plans = []
        for number, run_id, parent_id, parent_version, document, created_at, stored_hash in rows:
            try:
                plan = plan_from_document(
                    json.loads(document), plan_id=plan_id, version=number, run_id=str(run_id),
                    parent_plan=None if parent_id is None else (str(parent_id), parent_version),
                    created_at=created_at,
                )
            except (ValueError, InvalidPlan) as exc:
                raise PlanIntegrityError(
                    f"plan {plan_id} version {number} is no longer a valid plan: {type(exc).__name__}"
                ) from None
            if plan.plan_hash != stored_hash:
                raise PlanIntegrityError(f"plan {plan_id} version {number} does not match the hash it was stored with")
            plans.append(plan)
        return plans

    async def node_states(self, plan_id: str, version: int) -> Mapping[str, str]:
        rows = await asyncio.to_thread(self._select_states, plan_id, version)
        if not rows:
            # Every stored version has at least one node, so no rows is no plan.
            raise PlanNotFound(f"no plan {plan_id} version {version} in this scope")
        return MappingProxyType(dict(rows))

    def _select_states(self, plan_id: Any, version: Any) -> list[tuple[str, str]]:
        if not self._addressable(plan_id, version):
            return []
        with _checkout(self._dsn) as conn:
            return conn.execute(
                "SELECT node_id, status FROM plan_node_states"
                " WHERE plan_id = %s AND version = %s AND tenant_id = %s AND project_id = %s ORDER BY node_id",
                (plan_id, version, *self._scope()),
            ).fetchall()

    async def transition(
        self, plan_id: str, version: int, node_id: str, status: str, *, sink: EventSink, reason: str | None = None
    ) -> None:
        checked_status(status)
        await _write_then_honour_cancellation(self._transition, plan_id, version, node_id, status, sink, reason)

    def _transition(
        self, plan_id: Any, version: Any, node_id: Any, status: str, sink: EventSink, reason: str | None = None
    ) -> None:
        if not self._addressable(plan_id, version) or type(node_id) is not str:
            raise PlanNotFound(f"no node {node_id!r} in plan {plan_id} version {version} in this scope")
        with _checkout(self._dsn) as conn, conn.transaction():
            row = conn.execute(
                "SELECT status, run_id FROM plan_node_states"
                " WHERE plan_id = %s AND version = %s AND node_id = %s AND tenant_id = %s AND project_id = %s"
                " FOR UPDATE",
                (plan_id, version, node_id, *self._scope()),
            ).fetchone()
            if row is None:
                raise PlanNotFound(f"no node {node_id!r} in plan {plan_id} version {version} in this scope")
            refuse_foreign_sink(sink, *self._scope(), str(row[1]))
            refuse_transition(node_id, row[0], status)
            conn.execute(
                "UPDATE plan_node_states SET status = %s, updated_at = now()"
                " WHERE plan_id = %s AND version = %s AND node_id = %s AND tenant_id = %s AND project_id = %s",
                (status, plan_id, version, node_id, *self._scope()),
            )
            # Before the commit, while the row lock is held: a racing transition of the
            # same node waits for this event, so the run's events are in the order of the
            # node's rows. After the commit, two racing transitions could record
            # Finished before Started (M16 round 1, F4). An emit that fails rolls the
            # status back with it.
            emit_transition(sink, plan_id, version, node_id, status, reason)


# --- source versions (FR-89, FR-90, M22) ------------------------------------------------------

_VERSION_COLUMNS = (
    "source_version_id, canonical_uri, final_uri, retrieval_time, content_hash, artifact_id, media_type,"
    " cache_scope, auth_scope_hash, prior_version, provenance, tenant_id, project_id, source_run"
)


def _version_from_row(row: tuple) -> Any:
    from .evidence import CacheScope, EvidenceSourceVersion

    return EvidenceSourceVersion(
        source_version_id=str(row[0]), canonical_uri=row[1], final_uri=row[2], retrieval_time=row[3],
        content_hash=row[4], artifact_id=str(row[5]), media_type=row[6], cache_scope=CacheScope(row[7]),
        auth_scope_hash=row[8], prior_version=None if row[9] is None else str(row[9]),
        provenance=_provenance_from_json(row[10]), tenant_id=row[11], project_id=row[12], source_run=str(row[13]),
    )


class PostgresEvidenceStore:
    """FR-89's durable store: the source_versions table (migration 0010).

    Insert-only. A read by id is filtered by the reader's tenant and project. The cache
    lookup is the one statement that reads another tenant's row, and only a
    PUBLIC_GLOBAL one or a same-tenant TENANT one, for the copy FR-90 makes of it
    (NFR-25). Synchronous: callers on an event loop use a worker thread (FR-81).
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def record(self, version: Any, *, ledger_run_id: str, request_variant: str | None = None,
               lease: tuple[str, str] | None = None) -> None:
        """`lease`, the claim-lock's (key, holder) when the write is made under a key (FR-195):
        checked in the write's own transaction, which a stale holder's fails ClaimLeaseLost."""
        from .evidence import EvidenceSourceVersion, _uuid

        if not isinstance(version, EvidenceSourceVersion):
            raise ValueError(f"version must be an EvidenceSourceVersion, got {type(version).__name__}")
        ledger = _uuid("ledger_run_id", ledger_run_id)
        v = version
        with _checkout(self._dsn) as conn, conn.transaction():
            _check_claim_lease(conn, lease)
            conn.execute(
                f"INSERT INTO source_versions ({_VERSION_COLUMNS}, ledger_run_id, request_variant)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (v.source_version_id, v.canonical_uri, v.final_uri, v.retrieval_time, v.content_hash,
                 v.artifact_id, v.media_type, v.cache_scope.value, v.auth_scope_hash, v.prior_version,
                 Jsonb(_provenance_to_json(v.provenance)), v.tenant_id, v.project_id, v.source_run,
                 ledger, request_variant),
            )

    def get(self, tenant_id: str, project_id: str, source_version_id: str) -> Any:
        from .artifacts import canonical_id

        key = canonical_id(source_version_id) if isinstance(source_version_id, str) else None
        row = None
        if key is not None:
            with _checkout(self._dsn) as conn:
                row = conn.execute(
                    f"SELECT {_VERSION_COLUMNS} FROM source_versions"
                    " WHERE source_version_id = %s AND tenant_id = %s AND project_id = %s",
                    (key, tenant_id, project_id),
                ).fetchone()
        if row is None:
            raise LookupError(f"no source version {source_version_id!r} in this tenant and project")
        return _version_from_row(row)

    def reachable(self, key: Any, *, tenant_id: str, project_id: str, ledger_run_id: str) -> list[Any]:
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT {_VERSION_COLUMNS} FROM source_versions"
                " WHERE canonical_uri = %s AND auth_scope_hash IS NOT DISTINCT FROM %s"
                " AND request_variant IS NOT DISTINCT FROM %s AND ("
                "   cache_scope = 'public_global'"
                "   OR (cache_scope = 'tenant' AND tenant_id = %s)"
                "   OR (cache_scope = 'project' AND tenant_id = %s AND project_id = %s)"
                "   OR (cache_scope = 'session' AND tenant_id = %s AND project_id = %s AND ledger_run_id = %s))"
                " ORDER BY retrieval_time DESC, recorded_at DESC",
                (key.canonical_uri, key.auth_scope_hash, key.request_variant, tenant_id, tenant_id, project_id,
                 tenant_id, project_id, ledger_run_id),
            ).fetchall()
        return [_version_from_row(row) for row in rows]


# --- the evidence ledger (FR-92 to FR-94, M23) ----------------------------------------------

_LOCK_CLAIMS = 3
_CLAIM_COLUMNS = "claim_id, ledger_run_id, statement, claim_key, supersedes, tenant_id, project_id"


def _claim_from_row(row: tuple) -> Any:
    from .ledger import EvidenceClaim

    return EvidenceClaim(
        claim_id=str(row[0]), ledger_run_id=str(row[1]), statement=row[2], claim_key=row[3],
        supersedes=None if row[4] is None else str(row[4]), tenant_id=row[5], project_id=row[6],
    )


class PostgresLedgerStore:
    """FR-92's durable store: claims, contributions and citations (migration 0011).

    Insert-only. Every statement is filtered by tenant, project and ledger. A record or
    supersession checks and writes in one transaction under an advisory lock on the
    ledger and the statement's key (DECISION-9de80b77), and UNIQUE (supersedes) keeps the
    chain from forking even without it. Synchronous: callers on an event loop use a
    worker thread (FR-81).
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @staticmethod
    def _lock(conn: Any, tenant_id: str, project_id: str, ledger_run_id: str, *keys: str) -> list[int]:
        """The keys' advisory locks, taken in the order of the lock values themselves,
        each once: two keys whose hashes collide are one lock, so ordering by the keys'
        text could cross two writers' orders and deadlock (M23 review caveat 2)."""
        from .claimlock import lock_key

        # Encoded as claim-lock keys are, so no two ledgers' names collide by a delimiter
        # (M24a review caveat P1).
        names = [lock_key(tenant_id, project_id, ledger_run_id, key) for key in keys]
        values = [row[0] for row in conn.execute(
            "SELECT DISTINCT hashtext(name) AS h FROM unnest(%s::text[]) AS name ORDER BY h", (names,)).fetchall()]
        for value in values:
            conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (value, _LOCK_CLAIMS))
        return values

    @staticmethod
    def _checked(conn: Any, tenant_id: str, project_id: str, contribution: Any) -> Any:
        """M23 review caveat 1: every cited version in the claim's tenant and project, and
        the contribution at least as tainted as each, whoever built it."""
        from .ledger import _SOURCE_URN, ClaimRefused, _covered

        cited = list(dict.fromkeys(contribution.supporting + contribution.contradicting))
        found = {}
        if cited:
            found = {str(row[0]): _provenance_from_json(row[1]) for row in conn.execute(
                "SELECT source_version_id, provenance FROM source_versions WHERE source_version_id = ANY(%s::uuid[])"
                " AND tenant_id = %s AND project_id = %s", (cited, tenant_id, project_id)).fetchall()}
        for vid in cited:
            if vid not in found:
                raise ClaimRefused(f"cited source {_SOURCE_URN}{vid} is not a source version in this tenant and project")
        return _covered(contribution, [found[v] for v in cited])

    @staticmethod
    def _active(conn: Any, tenant_id: str, project_id: str, ledger_run_id: str, key: str) -> Any:
        row = conn.execute(
            f"SELECT {_CLAIM_COLUMNS} FROM claims c WHERE tenant_id = %s AND project_id = %s"
            " AND ledger_run_id = %s AND claim_key = %s"
            " AND NOT EXISTS (SELECT 1 FROM claims s WHERE s.supersedes = c.claim_id)",
            (tenant_id, project_id, ledger_run_id, key),
        ).fetchone()
        return None if row is None else _claim_from_row(row)

    @staticmethod
    def _contribute(conn: Any, claim: Any, new: Any) -> Any:
        from .ledger import _contribution

        made = _contribution(new, claim.claim_id, datetime.now(timezone.utc))
        conn.execute(
            "INSERT INTO claim_contributions (contribution_id, claim_id, tenant_id, project_id, run_id, node_id,"
            " agent_id, confidence, provenance, why, recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (made.contribution_id, claim.claim_id, claim.tenant_id, claim.project_id, made.run_id, made.node_id,
             made.agent_id, made.confidence, Jsonb(_provenance_to_json(made.provenance)), made.why, made.recorded_at),
        )
        for stance in ("supporting", "contradicting"):
            for position, version in enumerate(getattr(made, stance)):
                conn.execute(
                    "INSERT INTO claim_citations (contribution_id, stance, position, source_version_id)"
                    " VALUES (%s, %s, %s, %s)", (made.contribution_id, stance, position, version))
        return made

    @staticmethod
    def _insert_claim(conn: Any, claim: Any) -> None:
        conn.execute(
            f"INSERT INTO claims ({_CLAIM_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (claim.claim_id, claim.ledger_run_id, claim.statement, claim.claim_key, claim.supersedes,
             claim.tenant_id, claim.project_id),
        )

    def record(self, *, tenant_id: str, project_id: str, ledger_run_id: str, statement: str,
               contribution: Any, lease: tuple[str, str] | None = None) -> tuple[Any, Any, bool]:
        """`lease` as PostgresEvidenceStore.record's (FR-195)."""
        from .ledger import MAX_STATEMENT, EvidenceClaim, _text, _uuid, claim_key

        key = claim_key(_text("statement", statement, limit=MAX_STATEMENT))
        ledger = _uuid("ledger_run_id", ledger_run_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _check_claim_lease(conn, lease)
                contribution = self._checked(conn, tenant_id, project_id, contribution)
                self._lock(conn, tenant_id, project_id, ledger, key)
                claim = self._active(conn, tenant_id, project_id, ledger, key)
                new = claim is None
                if new:
                    claim = EvidenceClaim(str(uuid.uuid4()), ledger, statement, key, None, tenant_id, project_id)
                    self._insert_claim(conn, claim)
                made = self._contribute(conn, claim, contribution)
        return claim, made, new

    def supersede(self, *, tenant_id: str, project_id: str, ledger_run_id: str, old_claim_id: str,
                  statement: str, contribution: Any) -> tuple[Any, Any]:
        from .ledger import _CLAIM_URN, MAX_STATEMENT, ClaimRefused, EvidenceClaim, _text, _uuid, claim_key

        key = claim_key(_text("statement", statement, limit=MAX_STATEMENT))
        ledger = _uuid("ledger_run_id", ledger_run_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                contribution = self._checked(conn, tenant_id, project_id, contribution)
                row = conn.execute(
                    f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE claim_id = %s AND tenant_id = %s"
                    " AND project_id = %s AND ledger_run_id = %s", (old_claim_id, tenant_id, project_id, ledger),
                ).fetchone()
                if row is None:
                    raise ClaimRefused(f"no claim {_CLAIM_URN}{old_claim_id} in this ledger")
                old = _claim_from_row(row)
                self._lock(conn, tenant_id, project_id, ledger, old.claim_key, key)
                after = conn.execute("SELECT claim_id FROM claims WHERE supersedes = %s", (old.claim_id,)).fetchone()
                if after is not None:
                    raise ClaimRefused(f"claim {old.uri} is already superseded by {_CLAIM_URN}{after[0]}")
                other = self._active(conn, tenant_id, project_id, ledger, key)
                if other is not None and other.claim_id != old.claim_id:
                    raise ClaimRefused(f"the new statement matches active claim {other.uri}")
                claim = EvidenceClaim(str(uuid.uuid4()), ledger, statement, key, old.claim_id, tenant_id, project_id)
                self._insert_claim(conn, claim)
                made = self._contribute(conn, claim, contribution)
        return claim, made

    def claim(self, tenant_id: str, project_id: str, ledger_run_id: str, claim_id: str) -> tuple[Any, Any, list[Any]]:
        """One claim, what superseded it, and its contributions (M23 review caveat 5)."""
        from .ledger import _uuid

        ledger = _uuid("ledger_run_id", ledger_run_id)
        with _checkout(self._dsn) as conn:
            row = conn.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE claim_id = %s AND tenant_id = %s AND project_id = %s"
                " AND ledger_run_id = %s", (claim_id, tenant_id, project_id, ledger)).fetchone()
            if row is None:
                raise LookupError(f"no claim {claim_id!r} in this ledger")
            after = conn.execute("SELECT claim_id FROM claims WHERE supersedes = %s", (claim_id,)).fetchone()
            contributions = self._contributions(conn, tenant_id, project_id, ledger, claim_id)
        return _claim_from_row(row), None if after is None else str(after[0]), contributions

    def rows(self, tenant_id: str, project_id: str, ledger_run_id: str) -> tuple[list[Any], list[Any]]:
        from .ledger import _uuid

        ledger = _uuid("ledger_run_id", ledger_run_id)
        with _checkout(self._dsn) as conn:
            claims = [_claim_from_row(r) for r in conn.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE tenant_id = %s AND project_id = %s AND ledger_run_id = %s"
                " ORDER BY recorded_at, claim_id", (tenant_id, project_id, ledger)).fetchall()]
            contributions = self._contributions(conn, tenant_id, project_id, ledger, None)
        return claims, contributions

    # --- FR-100 (M26): verifications -----------------------------------------------------------

    def append_verifications(self, rows: Any) -> None:
        """Every row in one transaction, each subject checked in its own tenant, project
        and ledger first: a claim of the ledger, or a plan node stored for a run that is
        the ledger's run or descends from it. One refused row refuses them all."""
        from .gate import EvidenceVerification

        rows = list(rows)
        if not all(isinstance(r, EvidenceVerification) for r in rows):
            raise ValueError("append_verifications takes EvidenceVerification rows")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                for row in rows:
                    self._subject_checked(conn, row)
                    node = None if row.claim_id is not None else row.subject
                    conn.execute(
                        "INSERT INTO verifications (verification_id, tenant_id, project_id, ledger_run_id,"
                        " subject_claim, subject_run, subject_plan, subject_version, subject_node, kind, outcome,"
                        " detail, provenance, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (row.verification_id, row.tenant_id, row.project_id, row.ledger_run_id, row.claim_id,
                         None if node is None else node.run_id, None if node is None else node.plan_id,
                         None if node is None else node.version, None if node is None else node.node_id,
                         row.kind, row.outcome, Jsonb(row.detail), Jsonb(_provenance_to_json(row.provenance)),
                         row.created_at))

    @staticmethod
    def _subject_checked(conn: Any, row: Any) -> None:
        if row.claim_id is not None:
            found = conn.execute(
                "SELECT 1 FROM claims WHERE claim_id = %s AND tenant_id = %s AND project_id = %s"
                " AND ledger_run_id = %s", (row.claim_id, row.tenant_id, row.project_id, row.ledger_run_id),
            ).fetchone()
            if found is None:
                raise LookupError(f"claim {row.subject} is not in ledger {row.ledger_run_id} of this tenant "
                                  "and project")
            return
        node = row.subject
        found = conn.execute(
            "WITH RECURSIVE up (run_id, parent_run_id, depth) AS ("
            "  SELECT run_id, parent_run_id, 0 FROM runs WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
            "  UNION ALL SELECT r.run_id, r.parent_run_id, up.depth + 1 FROM runs r"
            "  JOIN up ON r.run_id = up.parent_run_id"
            "  WHERE r.tenant_id = %s AND r.project_id = %s AND up.depth < 64)"
            " SELECT 1 FROM plan_node_states s WHERE s.tenant_id = %s AND s.project_id = %s AND s.plan_id = %s"
            " AND s.version = %s AND s.node_id = %s AND s.run_id = %s"
            " AND EXISTS (SELECT 1 FROM up WHERE up.run_id = %s)",
            (node.run_id, row.tenant_id, row.project_id, row.tenant_id, row.project_id,
             row.tenant_id, row.project_id, node.plan_id, node.version, node.node_id, node.run_id,
             row.ledger_run_id),
        ).fetchone()
        if found is None:
            raise LookupError(f"node {node} is not a plan node of the runs of ledger {row.ledger_run_id} in this "
                              "tenant and project")

    def verifications(self, tenant_id: str, project_id: str, ledger_run_id: str, *, subject: Any = None,
                      kinds: Any = None) -> list[Any]:
        from .gate import NodeSubject
        from .ledger import _claim_id, _uuid

        where, params = ["ledger_run_id = %s"], [_uuid("ledger_run_id", ledger_run_id)]
        if isinstance(subject, NodeSubject):
            where.append("subject_run = %s AND subject_plan = %s AND subject_version = %s AND subject_node = %s")
            params += [subject.run_id, subject.plan_id, subject.version, subject.node_id]
        elif subject is not None:
            where.append("subject_claim = %s")
            params.append(_claim_id(subject))
        return self._verifications(tenant_id, project_id, where, params, kinds)

    def verifications_since(self, tenant_id: str, project_id: str, since: Any = None, *,
                            kinds: Any = None) -> list[Any]:
        where, params = [], []
        if since is not None:
            where.append("created_at >= %s")
            params.append(since)
        return self._verifications(tenant_id, project_id, where, params, kinds)

    def _verifications(self, tenant_id: str, project_id: str, where: list[str], params: list[Any],
                       kinds: Any) -> list[Any]:
        from .gate import EvidenceVerification, NodeSubject

        if kinds is not None:
            where = [*where, "kind = ANY(%s)"]
            params = [*params, list(kinds)]
        clause = "".join(f" AND {w}" for w in where)
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                "SELECT verification_id, ledger_run_id, subject_claim, subject_run, subject_plan, subject_version,"
                " subject_node, kind, outcome, detail, provenance, tenant_id, project_id, created_at"
                f" FROM verifications WHERE tenant_id = %s AND project_id = %s{clause}"
                " ORDER BY created_at, verification_id", (tenant_id, project_id, *params)).fetchall()
        return [EvidenceVerification(
            verification_id=str(r[0]), ledger_run_id=str(r[1]),
            subject=f"urn:agentsdk:claim:{r[2]}" if r[2] is not None else NodeSubject(
                run_id=str(r[3]), plan_id=str(r[4]), version=r[5], node_id=r[6]),
            kind=r[7], outcome=r[8], detail=r[9], provenance=_provenance_from_json(r[10]),
            tenant_id=r[11], project_id=r[12], created_at=r[13]) for r in rows]

    @staticmethod
    def _contributions(conn: Any, tenant_id: str, project_id: str, ledger: str, claim_id: str | None) -> list[Any]:
        from .ledger import ClaimContribution

        one = "" if claim_id is None else " AND k.claim_id = %s"
        rows = conn.execute(
            "SELECT k.contribution_id, k.claim_id, k.run_id, k.node_id, k.agent_id, k.confidence, k.provenance,"
            " k.why, k.recorded_at FROM claim_contributions k JOIN claims c ON c.claim_id = k.claim_id"
            " WHERE c.tenant_id = %s AND c.project_id = %s AND c.ledger_run_id = %s"
            f" AND k.tenant_id = %s AND k.project_id = %s{one} ORDER BY k.recorded_at, k.contribution_id",
            (tenant_id, project_id, ledger, tenant_id, project_id) + (() if claim_id is None else (claim_id,)),
        ).fetchall()
        cited: dict[str, dict[str, list[str]]] = {}
        if rows:
            for cid, stance, version in conn.execute(
                "SELECT contribution_id, stance, source_version_id FROM claim_citations"
                " WHERE contribution_id = ANY(%s) ORDER BY contribution_id, stance, position",
                ([r[0] for r in rows],)).fetchall():
                cited.setdefault(str(cid), {}).setdefault(stance, []).append(str(version))
        contributions = []
        for r in rows:
            cid = str(r[0])
            contributions.append(ClaimContribution(
                run_id=str(r[2]), node_id=r[3], agent_id=r[4],
                supporting=tuple(cited.get(cid, {}).get("supporting", ())),
                contradicting=tuple(cited.get(cid, {}).get("contradicting", ())),
                confidence=r[5], provenance=_provenance_from_json(r[6]), why=r[7],
                contribution_id=cid, claim_id=str(r[1]), recorded_at=r[8],
            ))
        return contributions


def _labelled(response: dict[str, Any]) -> dict[str, Any]:
    """FR-133: an accepted answer's content, stored as data with its labels (USER_CONTROLLED)."""
    from .interruptions import RESPONSE_PROVENANCE as p

    return {"content": response, "provenance": {
        "origin": p.origin.value, "instruction_authority": p.instruction_authority.value,
        "trust_zone": p.trust_zone.value, "taint_flags": sorted(f.value for f in p.taint_flags)}}


def _unlabelled(stored: Any) -> Any:
    return stored["content"] if isinstance(stored, dict) and "provenance" in stored else stored


def _canonical(value: Any) -> str | None:
    """A readable UUID string's canonical form, or None for anything else."""
    from .artifacts import canonical_id

    return canonical_id(value) if isinstance(value, str) else None


class PostgresInterruptionStore:
    """FR-112's durable store: interruptions, their decisions and standing decisions
    (migration 0014), and from M36 input requests and their answers (FR-133, migration 0018).

    Insert-only. Every statement is filtered by tenant and project, and every row
    references its run with its own tenant and project, so the schema refuses a row of
    another tenant's run; the store checks first, to say so as LookupError. The unique
    key on interruption_decisions.interruption_id makes the database refuse a second
    decision, raised as InterruptionAlreadyDecided. Synchronous: callers on an event loop
    use a worker thread (FR-81).
    """

    _COLUMNS = ("i.interruption_id, i.run_id, i.top_run_id, i.node_id, i.kind, i.tool_call_id, i.tool_name,"
                " i.agent_id, i.trigger, i.request, i.created_at, i.expires_at, i.tenant_id, i.project_id,"
                " d.decision_id, d.decision, d.source, d.message, d.principal, d.standing_id, d.decided_at,"
                " d.response")

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @staticmethod
    def _run_checked(conn: Any, tenant_id: str, project_id: str, *run_ids: str) -> None:
        for run_id in run_ids:
            if conn.execute("SELECT 1 FROM runs WHERE run_id = %s AND tenant_id = %s AND project_id = %s",
                            (run_id, tenant_id, project_id)).fetchone() is None:
                raise LookupError(f"run {run_id} is not a run of this tenant and project")

    def append_interruption(self, item: Any, decision: Any = None, *, owner: str | None = None) -> Any:
        """Records an interruption and, with `decision` -- the standing decision covering it
        (FR-114) -- its decision in the same transaction, so it is never seen pending.

        FR-192 (M55): its expiry is the database's now() plus its timeout (`expires_at` less
        `created_at`), so no process's clock decides it; the item is returned as stored. With
        `owner` it is an owned write of its run (FR-191)."""
        item, decision = self._checked_pair(item, decision)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, item.run_id, owner)
                return self._interruption_inserted(conn, item, decision)

    def append_pause(self, items: Any, sequence_no: int, finished: dict[int, Any], prepared: dict[int, Any],
                     *, owner: str | None = None, stages: dict[int, Any] | None = None) -> list[Any]:
        """FR-196 (M57): a pause's interruptions, each with the standing decision covering it or
        None, and its run's paused_turns row, in one transaction -- all recorded or none. Returns
        the items as stored. `finished` maps a position to its ToolResult, `prepared` a position to
        (post-hook ToolCall, interruption id or None). An owned write of the run (FR-191)."""
        pairs = [self._checked_pair(item, decision) for item, decision in items]
        if not pairs:
            raise ValueError("a pause records at least one interruption")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                _owned(conn, pairs[0][0].run_id, owner)
                stored = [self._interruption_inserted(conn, item, decision) for item, decision in pairs]
                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)
        return stored

    @staticmethod
    def _checked_pair(item: Any, decision: Any) -> tuple[Any, Any]:
        from .interruptions import InterruptionDecision, checked_interruption

        item = checked_interruption(item)
        if decision is not None and (not isinstance(decision, InterruptionDecision)
                                     or decision.interruption_id != item.interruption_id):
            raise ValueError("a decision recorded with an interruption must be that interruption's")
        return item, decision

    def _interruption_inserted(self, conn: Any, item: Any, decision: Any) -> Any:
        """One interruption and its standing decision, if any, inside the caller's transaction."""
        timeout = (item.expires_at - item.created_at).total_seconds()
        self._run_checked(conn, item.tenant_id, item.project_id, item.run_id, item.top_run_id)
        [expires_at] = conn.execute(
            "INSERT INTO interruptions (interruption_id, tenant_id, project_id, run_id, top_run_id, node_id,"
            " kind, tool_call_id, tool_name, agent_id, trigger, request, created_at, message_seq, position,"
            " expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
            " clock_timestamp() + make_interval(secs => %s::float8)) RETURNING expires_at",
            (item.interruption_id, item.tenant_id, item.project_id, item.run_id, item.top_run_id,
             item.node_id, item.kind.value, item.tool_call_id, item.tool_name, item.agent_id, item.trigger,
             Jsonb(item.request_payload), item.created_at, item.message_seq, item.position,
             timeout)).fetchone()
        if decision is not None:
            self._decision_inserted(conn, decision)
        return dataclasses.replace(item, expires_at=expires_at)

    def append_decision(self, decision: Any, *, owner: str | None = None) -> None:
        """Records a decision. With `owner` -- a decision the run itself writes, `cancel` or
        `expiry` -- it is an owned write of the interruption's run (FR-191)."""
        from .interruptions import InterruptionDecision

        if not isinstance(decision, InterruptionDecision):
            raise ValueError(f"a decision must be an InterruptionDecision, got {type(decision).__name__}")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                if owner is not None:
                    found = conn.execute(
                        "SELECT run_id FROM interruptions WHERE interruption_id = %s AND tenant_id = %s"
                        " AND project_id = %s", (decision.interruption_id, decision.tenant_id,
                                                 decision.project_id)).fetchone()
                    if found is not None:
                        _owned(conn, found[0], owner)
                if decision.source == "principal" and conn.execute(
                        "SELECT 1 FROM interruptions i WHERE i.interruption_id = %s AND i.tenant_id = %s"
                        " AND i.project_id = %s AND i.expires_at <= clock_timestamp() AND NOT EXISTS"
                        " (SELECT 1 FROM interruption_decisions d WHERE d.interruption_id = i.interruption_id)",
                        (decision.interruption_id, decision.tenant_id, decision.project_id)).fetchone() is not None:
                    # M55 pre-review S4: a person's decision lands only while the interruption is
                    # unexpired, by the database's clock at the write itself. One already decided
                    # is told so first, in FR-115's order (M55 r1 F5), by the insert below.
                    from .interruptions import InterruptionExpired

                    raise InterruptionExpired(f"interruption {decision.interruption_id} has expired")
                self._decision_inserted(conn, decision)

    def expire(self, tenant_id: str, project_id: str, interruption_id: str, *, owner: str | None = None) -> Any:
        """FR-192 (M55): the interruption's expiry decision if it has expired by the database's
        clock -- written now from source `expiry`, `reject` for an approval and `cancel` for an
        input request, unless a decision is already
        recorded -- else None. The unique decision per interruption keeps it one row whoever
        writes it. With `owner`, an owned write of its run (FR-191)."""
        from .interruptions import UnknownInterruption

        key = _canonical(interruption_id)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                found = None if key is None else conn.execute(
                    "SELECT run_id, expires_at <= now() FROM interruptions WHERE interruption_id = %s"
                    " AND tenant_id = %s AND project_id = %s", (key, tenant_id, project_id)).fetchone()
                if found is None:
                    raise UnknownInterruption(f"no interruption {interruption_id} in this tenant and project")
                if not found[1]:
                    return None
                _owned(conn, found[0], owner)
                conn.execute(
                    "INSERT INTO interruption_decisions (decision_id, interruption_id, tenant_id, project_id,"
                    " decision, source, decided_at) SELECT %s, interruption_id, tenant_id, project_id,"
                    # By kind (M55 pre-review B3): an approval expires rejected, an input request
                    # cancelled, as the MCP wait has expired one since M36 (FR-133).
                    " CASE WHEN kind = 'tool_approval' THEN 'reject' ELSE 'cancel' END,"
                    " 'expiry', now() FROM interruptions WHERE interruption_id = %s AND expires_at <= now()"
                    " ON CONFLICT (interruption_id) DO NOTHING", (uuid.uuid4(), key))
                views = self._views(conn, "i.interruption_id = %s AND i.tenant_id = %s AND i.project_id = %s",
                                    (key, tenant_id, project_id), None)
        return views[0].decision if views else None

    def decidable(self, tenant_id: str, project_id: str, interruption_id: str) -> bool:
        """FR-192 (M55): whether any Runner may decide this interruption: its run is a
        top-level run that is still running. A child's waits only in the Runner that waits on it."""
        key = _canonical(interruption_id)
        if key is None:
            return False
        with _checkout(self._dsn) as conn:
            found = conn.execute(
                "SELECT r.status = 'running' AND r.parent_run_id IS NULL FROM interruptions i JOIN runs r"
                " ON r.run_id = i.run_id WHERE i.interruption_id = %s AND i.tenant_id = %s AND i.project_id = %s",
                (key, tenant_id, project_id)).fetchone()
        return bool(found and found[0])

    @staticmethod
    def _decision_inserted(conn: Any, decision: Any) -> None:
        """Checks and inserts one decision inside the caller's transaction."""
        from .interruptions import ANSWERS, InterruptionAlreadyDecided, InterruptionKindMismatch, UnknownInterruption

        found = conn.execute(
            "SELECT run_id, kind FROM interruptions WHERE interruption_id = %s AND tenant_id = %s"
            " AND project_id = %s", (decision.interruption_id, decision.tenant_id, decision.project_id),
        ).fetchone()
        if found is None:
            raise UnknownInterruption(
                f"no interruption {decision.interruption_id} in this tenant and project")
        # FR-133: told here as the in-memory store tells it; migration 0018's trigger refuses it too.
        if (found[1] != "tool_approval") != (decision.decision in ANSWERS):
            raise InterruptionKindMismatch(
                f"interruption {decision.interruption_id} is {found[1]}, and {decision.decision} is not its answer")
        if decision.standing_id is not None and conn.execute(
                "SELECT 1 FROM standing_decisions WHERE standing_id = %s AND run_id = %s AND tenant_id = %s"
                " AND project_id = %s", (decision.standing_id, found[0], decision.tenant_id,
                                         decision.project_id)).fetchone() is None:
            raise LookupError(f"standing decision {decision.standing_id} is not one of this run's")
        inserted = conn.execute(
            "INSERT INTO interruption_decisions (decision_id, interruption_id, tenant_id, project_id,"
            " decision, source, message, principal, standing_id, decided_at, response)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (interruption_id) DO NOTHING",
            (decision.decision_id, decision.interruption_id, decision.tenant_id, decision.project_id,
             decision.decision, decision.source, decision.message,
             None if decision.principal is None else Jsonb(decision.principal.to_json()),
             decision.standing_id, decision.decided_at,
             None if decision.response is None else Jsonb(_labelled(decision.response)))).rowcount
        if not inserted:
            raise InterruptionAlreadyDecided(f"interruption {decision.interruption_id} is already decided")

    def append_standing(self, standing: Any) -> Any:
        from .interruptions import StandingDecision

        if not isinstance(standing, StandingDecision):
            raise ValueError(f"a standing decision must be a StandingDecision, got {type(standing).__name__}")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                self._run_checked(conn, standing.tenant_id, standing.project_id, standing.run_id)
                [seq] = conn.execute(
                    "INSERT INTO standing_decisions (standing_id, tenant_id, project_id, run_id, agent_id, tool_name,"
                    " decision, message, principal, created_at, tool_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " RETURNING seq",
                    (standing.standing_id, standing.tenant_id, standing.project_id, standing.run_id,
                     standing.agent_id, standing.tool_name, standing.decision, standing.message,
                     Jsonb(standing.principal.to_json()), standing.created_at, standing.tool_hash)).fetchone()
        return dataclasses.replace(standing, seq=seq)

    def _views(self, conn: Any, where: str, params: tuple[Any, ...], now: Any) -> list[Any]:
        from .interruptions import InterruptionDecision, InterruptionView, principal_from_json, state_of
        from .outcomes import InterruptionKind, RunInterruption

        views = []
        # FR-192 (M55): state by the database's clock, unless the caller names a moment, and
        # whether the run's owner holds a live lease.
        if now is None:
            now = conn.execute("SELECT now()").fetchone()[0]
        for r in conn.execute(
                f"SELECT {self._COLUMNS}, COALESCE(run.lease_expires_at > now(), false)"
                f" FROM interruptions i LEFT JOIN interruption_decisions d"
                f" ON d.interruption_id = i.interruption_id LEFT JOIN runs run ON run.run_id = i.run_id"
                f" WHERE {where} ORDER BY i.created_at, i.interruption_id",
                params).fetchall():
            item = RunInterruption(
                kind=InterruptionKind(r[4]), run_id=str(r[1]), request_payload=r[9], interruption_id=str(r[0]),
                tool_call_id=r[5], created_at=r[10], tenant_id=r[12], project_id=r[13], top_run_id=str(r[2]),
                node_id=r[3], tool_name=r[6], agent_id=r[7], trigger=r[8], expires_at=r[11])
            decision = None if r[14] is None else InterruptionDecision(
                decision_id=str(r[14]), interruption_id=str(r[0]), tenant_id=r[12], project_id=r[13],
                decision=r[15], source=r[16], message=r[17], principal=principal_from_json(r[18]),
                standing_id=None if r[19] is None else str(r[19]), decided_at=r[20], response=_unlabelled(r[21]))
            views.append(InterruptionView(item, decision, state_of(item, decision, now), owner_live=bool(r[22])))
        return views

    def interruptions(self, tenant_id: str, project_id: str, *, run_id: str | None = None,
                      pending_only: bool = False, now: Any = None) -> list[Any]:
        from .artifacts import canonical_id

        # FR-192: None reads the database's clock in _views.
        with _checkout(self._dsn) as conn:
            if run_id is None:
                views = self._views(conn, "i.tenant_id = %s AND i.project_id = %s", (tenant_id, project_id), now)
            else:
                top = canonical_id(run_id) if isinstance(run_id, str) else None
                if top is None:
                    return []
                # The run and every run beneath it, within this tenant and project.
                views = self._views(
                    conn,
                    "i.tenant_id = %s AND i.project_id = %s AND i.run_id IN (WITH RECURSIVE down (run_id, depth) AS ("
                    " SELECT run_id, 0 FROM runs WHERE run_id = %s AND tenant_id = %s AND project_id = %s"
                    " UNION ALL SELECT r.run_id, down.depth + 1 FROM runs r JOIN down ON r.parent_run_id = down.run_id"
                    " WHERE r.tenant_id = %s AND r.project_id = %s AND down.depth < 64) SELECT run_id FROM down)",
                    (tenant_id, project_id, top, tenant_id, project_id, tenant_id, project_id), now)
        return [v for v in views if v.state == "pending"] if pending_only else views

    def interruption(self, tenant_id: str, project_id: str, interruption_id: str, now: Any = None) -> Any:
        from .artifacts import canonical_id
        from .interruptions import UnknownInterruption

        key = canonical_id(interruption_id) if isinstance(interruption_id, str) else None
        if key is not None:
            with _checkout(self._dsn) as conn:
                views = self._views(conn, "i.interruption_id = %s AND i.tenant_id = %s AND i.project_id = %s",
                                    (key, tenant_id, project_id), now)
            if views:
                return views[0]
        raise UnknownInterruption(f"no interruption {interruption_id} in this tenant and project")

    def standing(self, tenant_id: str, project_id: str, run_id: str) -> list[Any]:
        from .artifacts import canonical_id
        from .interruptions import StandingDecision, principal_from_json

        key = canonical_id(run_id) if isinstance(run_id, str) else None
        if key is None:
            return []
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                "SELECT standing_id, run_id, agent_id, tool_name, decision, principal, created_at, message, seq,"
                " tool_hash FROM standing_decisions WHERE tenant_id = %s AND project_id = %s AND run_id = %s"
                " ORDER BY seq", (tenant_id, project_id, key)).fetchall()
        return [StandingDecision(
            standing_id=str(r[0]), run_id=str(r[1]), tenant_id=tenant_id, project_id=project_id, agent_id=r[2],
            tool_name=r[3], decision=r[4], principal=principal_from_json(r[5]), created_at=r[6], message=r[7],
            seq=r[8], tool_hash=r[9]) for r in rows]


class PostgresCatalogStore:
    """FR-127's durable store: the tool versions each tenancy has seen and the hashes it has
    accepted (migration 0017).

    Insert-only: a version already recorded is kept as first seen, and a hash already accepted
    is returned unchanged. Every statement names its tenant and project, and an acceptance
    references its version by the composite key, so the schema refuses one for a version the
    tenancy never saw. Synchronous: callers on an event loop use a worker thread (FR-81).
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @staticmethod
    def _bounded(conn: Any) -> None:
        """Inside a transaction: each statement of it ends within the bound, so a worker thread
        reading the catalog for a connection never outlives the read it serves (M34)."""
        conn.execute("SET LOCAL statement_timeout = '20s'")

    @staticmethod
    def _version(row: Any) -> Any:
        from .catalog import ToolVersion

        return ToolVersion(tenant_id=row[0], project_id=row[1], kind=row[2], alias=row[3], tool_name=row[4],
                           tool_hash=row[5], entry=row[6], first_seen_at=row[7])

    @staticmethod
    def _acceptance(row: Any) -> Any:
        from .catalog import ToolAcceptance
        from .interruptions import principal_from_json

        return ToolAcceptance(acceptance_id=str(row[0]), tenant_id=row[1], project_id=row[2], alias=row[3],
                              tool_name=row[4], tool_hash=row[5], principal=principal_from_json(row[6]),
                              accepted_at=row[7])

    _VERSION = "tenant_id, project_id, kind, alias, tool_name, tool_hash, entry, first_seen_at"
    _ACCEPTANCE = "acceptance_id, tenant_id, project_id, alias, tool_name, tool_hash, principal, accepted_at"

    def record_versions(self, versions: list[Any]) -> None:
        """Each version a connection has seen, kept as first seen. One transaction."""
        from .catalog import ToolVersion

        for version in versions:
            if not isinstance(version, ToolVersion):
                raise ValueError(f"a version must be a ToolVersion, got {type(version).__name__}")
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                self._bounded(conn)
                for version in versions:
                    conn.execute(
                        f"INSERT INTO mcp_tool_versions ({self._VERSION}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
                        " ON CONFLICT (tenant_id, project_id, alias, tool_hash) DO NOTHING",
                        (version.tenant_id, version.project_id, version.kind, version.alias, version.tool_name,
                         version.tool_hash, Jsonb(version.entry), version.first_seen_at))

    def version(self, tenant_id: str, project_id: str, alias: str, tool_hash: str) -> Any:
        with _checkout(self._dsn) as conn, conn.transaction():
            self._bounded(conn)
            row = conn.execute(
                f"SELECT {self._VERSION} FROM mcp_tool_versions WHERE tenant_id = %s AND project_id = %s"
                " AND alias = %s AND tool_hash = %s", (tenant_id, project_id, alias, tool_hash)).fetchone()
        return None if row is None else self._version(row)

    def accept(self, tenant_id: str, project_id: str, alias: str, tool_hashes: list[str], principal: Any,
               accepted_at: Any = None) -> list[Any]:
        """FR-127: every hash must have a version row in this tenancy, or nothing is recorded;
        a hash already accepted is returned unchanged. One transaction."""
        from .catalog import _decider, checked_hash
        from .errors import UnknownToolVersion

        _decider(principal)
        hashes = [checked_hash(h) for h in tool_hashes]
        accepted_at = accepted_at or datetime.now(timezone.utc)
        with _checkout(self._dsn) as conn:
            with conn.transaction():
                self._bounded(conn)
                names = {}
                for h in hashes:
                    row = conn.execute(
                        "SELECT tool_name FROM mcp_tool_versions WHERE tenant_id = %s AND project_id = %s"
                        " AND alias = %s AND tool_hash = %s", (tenant_id, project_id, alias, h)).fetchone()
                    if row is None:
                        raise UnknownToolVersion(f"no version {h} of a tool of {alias} in this tenant and project")
                    names[h] = row[0]
                for h in hashes:
                    conn.execute(
                        f"INSERT INTO mcp_tool_acceptances ({self._ACCEPTANCE}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
                        " ON CONFLICT (tenant_id, project_id, alias, tool_hash) DO NOTHING",
                        (str(uuid.uuid4()), tenant_id, project_id, alias, names[h], h,
                         Jsonb(principal.to_json()), accepted_at))
                found = self._acceptances(conn, tenant_id, project_id, alias, hashes)
        return [found[h] for h in hashes]

    def _acceptances(self, conn: Any, tenant_id: str, project_id: str, alias: str, hashes: list[str]) -> dict:
        rows = conn.execute(
            f"SELECT {self._ACCEPTANCE} FROM mcp_tool_acceptances WHERE tenant_id = %s AND project_id = %s"
            " AND alias = %s AND tool_hash = ANY(%s)", (tenant_id, project_id, alias, list(hashes))).fetchall()
        return {r[5]: self._acceptance(r) for r in rows}

    def acceptances(self, tenant_id: str, project_id: str, alias: str, tool_hashes: list[str]) -> dict[str, Any]:
        with _checkout(self._dsn) as conn, conn.transaction():
            self._bounded(conn)
            return self._acceptances(conn, tenant_id, project_id, alias, list(tool_hashes))

    def last_accepted(self, tenant_id: str, project_id: str, alias: str, tool_names: list[str],
                      kind: str = "tool") -> dict[str, Any]:
        """Each named entry's most recently accepted version of that kind, for those with one: a
        prompt and a tool of one name are never told from each other (M35)."""
        columns = ", ".join(f"v.{c.strip()}" for c in self._VERSION.split(","))
        with _checkout(self._dsn) as conn, conn.transaction():
            self._bounded(conn)
            rows = conn.execute(
                f"SELECT DISTINCT ON (a.tool_name) {columns} FROM mcp_tool_acceptances a"
                " JOIN mcp_tool_versions v USING (tenant_id, project_id, alias, tool_hash)"
                " WHERE a.tenant_id = %s AND a.project_id = %s AND a.alias = %s AND a.tool_name = ANY(%s)"
                " AND v.kind = %s ORDER BY a.tool_name, a.seq DESC",
                (tenant_id, project_id, alias, list(tool_names), kind)).fetchall()
        return {r[4]: self._version(r) for r in rows}


class PostgresWorkspaceStore:
    """FR-140's durable store (migration 0019): each workspace a Runner created and each command it
    ran. A workspace row is written once and its removal filled once, which a trigger enforces; a
    command row is written once. Every statement names its tenant and project. Synchronous:
    callers on an event loop use a worker thread (FR-81)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    _SPACE = ("workspace_id, tenant_id, project_id, run_id, scope, provider, image, limits, created_at,"
              " removed_at, removed_reason")
    _COMMAND = ("command_id, workspace_id, tenant_id, project_id, run_id, tool_call_id, argv, exit_code, killed,"
                " started_at, ended_at, stdout_bytes, stderr_bytes, stdout_kept, stderr_kept, limit_name, cpu_usec")

    @staticmethod
    def _space(row: Any) -> Any:
        from .workspace.records import WorkspaceRecord

        # A server's workspace has no run (FR-165, migration 0026).
        return WorkspaceRecord(str(row[0]), row[1], row[2], None if row[3] is None else str(row[3]), row[4], row[5],
                               row[6], row[7], row[8], row[9], row[10])

    @staticmethod
    def _command(row: Any) -> Any:
        from .workspace.records import CommandRecord

        return CommandRecord(str(row[0]), str(row[1]), row[2], row[3], str(row[4]), row[5], row[6], row[7], row[8],
                             row[9], row[10], row[11], row[12], row[13], row[14], row[15], row[16])

    def resumable_runs(self, run_ids: list[str]) -> set[str]:
        """FR-199 (M57), FR-205 (M60, P6-D28): of these runs, those whose workspace no reaping may take --
        every `running` top-level run with a lease, whatever its owner's state, until it ends. The set's
        `released` names those of them whose lease lapsed by the database's clock and whose run row's
        current owner names a process provably dead: their command containers, proxy and network are
        removed, their volume and snapshots kept. Both are read in this one query, never from a
        workspace's label, which keeps its creator's name after a reattach."""
        from .workspace.owner import is_dead

        wanted = []
        for run_id in run_ids:
            try:
                wanted.append(str(uuid.UUID(str(run_id))))
            except ValueError:
                continue
        if not wanted:
            return set()
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                "SELECT run_id::text, lease_expires_at < now(), owner FROM runs WHERE run_id = ANY(%s::uuid[])"
                " AND status = 'running' AND parent_run_id IS NULL AND lease_expires_at IS NOT NULL",
                (wanted,)).fetchall()
        spared = _Spared(run_id for run_id, _, _ in rows)
        spared.released = {run_id for run_id, lapsed, owner in rows
                           if lapsed and is_dead(str(owner or "").rsplit(":", 2)[0])}
        return spared

    def release_hold(self, run_id: str) -> _ReleaseHold | None:
        """FR-204 (M61 amendment, P6-D28): the run's row locked, in a transaction left open, while both
        release conditions are read again -- still `running`, top-level and leased, its lease lapsed by
        the database's clock and its current `owner` provably dead. Returns the hold, which the caller
        closes once the release is done, so a claim (which locks the row first) waits for it; or None
        when the run is no longer to be released -- claimed since, ended, or its lock not had within a
        few seconds -- and nothing is held."""
        from .workspace.owner import is_dead

        try:
            wanted = str(uuid.UUID(str(run_id)))
        except ValueError:
            return None
        checkout = _checkout(self._dsn)
        conn = checkout.__enter__()
        transaction = conn.transaction()
        transaction.__enter__()
        try:
            conn.execute("SET LOCAL lock_timeout = '5s'")
            row = conn.execute(
                "SELECT lease_expires_at < now(), owner FROM runs WHERE run_id = %s AND status = 'running'"
                " AND parent_run_id IS NULL AND lease_expires_at IS NOT NULL FOR UPDATE", (wanted,)).fetchone()
            if row is not None and row[0] and is_dead(str(row[1] or "").rsplit(":", 2)[0]):
                return _ReleaseHold(checkout, transaction)
        except Exception:  # noqa: BLE001 - its lock not had in time, or the store failing: not released now
            transaction.__exit__(*sys.exc_info())
            checkout.__exit__(None, None, None)
            return None
        transaction.__exit__(None, None, None)
        checkout.__exit__(None, None, None)
        return None

    def record_workspace(self, record: Any) -> None:
        with _checkout(self._dsn) as conn, conn.transaction():
            conn.execute(
                f"INSERT INTO workspaces ({self._SPACE}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (record.workspace_id, record.tenant_id, record.project_id, record.run_id, record.scope,
                 record.provider, record.image, Jsonb(record.limits), record.created_at, record.removed_at,
                 record.removed_reason))

    def record_removal(self, tenant_id: str, project_id: str, workspace_id: str, reason: str,
                       removed_at: datetime | None = None) -> bool:
        """Fills a workspace's removal, once: False when it was already removed, or is not a
        workspace of this tenant and project."""
        from .workspace.records import REMOVAL_REASONS

        if reason not in REMOVAL_REASONS:
            raise ValueError(f"unknown removal reason: {reason!r}")
        try:
            workspace_id = str(uuid.UUID(str(workspace_id)))
        except ValueError:
            return False
        with _checkout(self._dsn) as conn, conn.transaction():
            done = conn.execute(
                "UPDATE workspaces SET removed_at = %s, removed_reason = %s WHERE workspace_id = %s"
                " AND tenant_id = %s AND project_id = %s AND removed_at IS NULL",
                (removed_at or datetime.now(timezone.utc), reason, workspace_id, tenant_id, project_id))
            return done.rowcount == 1

    def record_command(self, record: Any) -> None:
        with _checkout(self._dsn) as conn, conn.transaction():
            # Tenancy from the workspace row: a command is never recorded against another
            # tenancy's workspace.
            done = conn.execute(
                f"INSERT INTO workspace_commands ({self._COMMAND}) SELECT %s, w.workspace_id, w.tenant_id,"
                " w.project_id, %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM workspaces w WHERE w.workspace_id = %s"
                " AND w.tenant_id = %s AND w.project_id = %s",
                (record.command_id, record.run_id, record.tool_call_id, Jsonb(list(record.argv)), record.exit_code,
                 record.killed, record.started_at, record.ended_at, record.stdout_bytes, record.stderr_bytes,
                 record.stdout_kept, record.stderr_kept, record.limit, record.cpu_usec, record.workspace_id,
                 record.tenant_id,
                 record.project_id))
            if done.rowcount != 1:
                raise ValueError(f"no workspace {record.workspace_id} in this tenant and project")

    _CONNECTION = ("connection_id, workspace_id, tenant_id, project_id, run_id, command_id, host, port, address,"
                   " allowed, reason, at, bytes_out, bytes_in, count")

    def record_connection(self, record: Any) -> None:
        """FR-162: tenancy from the workspace row, as a command's (migration 0024)."""
        with _checkout(self._dsn) as conn, conn.transaction():
            done = conn.execute(
                f"INSERT INTO workspace_connections ({self._CONNECTION}) SELECT %s, w.workspace_id, w.tenant_id,"
                " w.project_id, %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM workspaces w WHERE w.workspace_id = %s"
                " AND w.tenant_id = %s AND w.project_id = %s",
                (record.connection_id, record.run_id, record.command_id, record.host, record.port, record.address,
                 record.allowed, record.reason, record.at, record.bytes_out, record.bytes_in, record.count,
                 record.workspace_id, record.tenant_id, record.project_id))
            if done.rowcount != 1:
                raise ValueError(f"no workspace {record.workspace_id} in this tenant and project")

    def update_connection(self, tenant_id: str, project_id: str, connection_id: str, *,
                          bytes_out: int | None = None, bytes_in: int | None = None,
                          count: int | None = None) -> bool:
        with _checkout(self._dsn) as conn, conn.transaction():
            done = conn.execute(
                "UPDATE workspace_connections SET bytes_out = COALESCE(%s, bytes_out),"
                " bytes_in = COALESCE(%s, bytes_in), count = COALESCE(%s, count)"
                " WHERE connection_id = %s AND tenant_id = %s AND project_id = %s",
                (bytes_out, bytes_in, count, connection_id, tenant_id, project_id))
            return done.rowcount == 1

    def connections(self, tenant_id: str, project_id: str, run_id: str | None = None) -> list[Any]:
        from .workspace.records import ConnectionRecord

        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT {self._CONNECTION} FROM workspace_connections WHERE tenant_id = %s AND project_id = %s"
                " AND (%s::uuid IS NULL OR run_id = %s::uuid) ORDER BY at",
                (tenant_id, project_id, run_id, run_id)).fetchall()
        return [ConnectionRecord(str(r[0]), str(r[1]), r[2], r[3], None if r[4] is None else str(r[4]),
                                 None if r[5] is None else str(r[5]), *r[6:]) for r in rows]

    _SNAPSHOT = "snapshot_id, workspace_id, tenant_id, project_id, size_bytes, created_at, removed_at, removed_reason"

    def record_snapshot(self, record: Any) -> None:
        """FR-168 (migration 0027): written once, of a workspace of its own tenancy."""
        with _checkout(self._dsn) as conn, conn.transaction():
            conn.execute(
                f"INSERT INTO workspace_snapshots ({self._SNAPSHOT}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (record.snapshot_id, record.workspace_id, record.tenant_id, record.project_id, record.size_bytes,
                 record.created_at, record.removed_at, record.removed_reason))

    def record_snapshot_removal(self, tenant_id: str, project_id: str, snapshot_id: str, reason: str,
                                removed_at: datetime | None = None) -> bool:
        """Fills a snapshot's removal, once: False when it was already removed, or is not a
        snapshot of this tenant and project."""
        from .workspace.records import SNAPSHOT_REMOVAL_REASONS

        if reason not in SNAPSHOT_REMOVAL_REASONS:
            raise ValueError(f"unknown snapshot removal reason: {reason!r}")
        try:
            snapshot_id = str(uuid.UUID(str(snapshot_id)))
        except ValueError:
            return False
        with _checkout(self._dsn) as conn, conn.transaction():
            done = conn.execute(
                "UPDATE workspace_snapshots SET removed_at = %s, removed_reason = %s WHERE snapshot_id = %s"
                " AND tenant_id = %s AND project_id = %s AND removed_at IS NULL",
                (removed_at or datetime.now(timezone.utc), reason, snapshot_id, tenant_id, project_id))
            return done.rowcount == 1

    def snapshots(self, tenant_id: str, project_id: str) -> list[Any]:
        from .workspace.records import SnapshotRecord

        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT {self._SNAPSHOT} FROM workspace_snapshots WHERE tenant_id = %s AND project_id = %s"
                " ORDER BY created_at", (tenant_id, project_id)).fetchall()
        return [SnapshotRecord(str(r[0]), str(r[1]), *r[2:]) for r in rows]

    def workspaces(self, tenant_id: str, project_id: str, run_id: str | None = None) -> list[Any]:
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT {self._SPACE} FROM workspaces WHERE tenant_id = %s AND project_id = %s"
                " AND (%s::uuid IS NULL OR run_id = %s::uuid) ORDER BY created_at",
                (tenant_id, project_id, run_id, run_id)).fetchall()
        return [self._space(r) for r in rows]

    def commands(self, tenant_id: str, project_id: str, run_id: str | None = None,
                 workspace_id: str | None = None) -> list[Any]:
        with _checkout(self._dsn) as conn:
            rows = conn.execute(
                f"SELECT {self._COMMAND} FROM workspace_commands WHERE tenant_id = %s AND project_id = %s"
                " AND (%s::uuid IS NULL OR run_id = %s::uuid) AND (%s::uuid IS NULL OR workspace_id = %s::uuid)"
                " ORDER BY started_at",
                (tenant_id, project_id, run_id, run_id, workspace_id, workspace_id)).fetchall()
        return [self._command(r) for r in rows]
