"""M55 gate: run leases and deciding across Runners (FR-191, FR-192, FR-194, AC-113, NFR-55, NFR-56,
NFR-58, NFR-59).

On Postgres each run row carries an owner and a lease its Runner renews; a run whose owner is
replaced stops its work and writes nothing more; any Runner in the tenancy decides a pending
interruption of a top-level running run, and the live owner continues; an overdue interruption
is decided `expiry` once, by the database's clock. The in-memory store is unchanged.

Store calls made from these async tests go to a worker thread (FR-81). The persisted half needs
DATABASE_URL and fails rather than skips without it; every row written is removed.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import gc
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner
from agentsdk.config import normalise_database_url
from agentsdk.errors import AgentSDKError, RunLeaseLost
from agentsdk.identity import PrincipalContext
from agentsdk.interruptions import (
    InterruptionAlreadyDecided,
    InterruptionExpired,
    InterruptionNotWaiting,
    InterruptionView,
    UnknownInterruption,
)
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.outcomes import InterruptionKind, RunInterruption
from agentsdk.postgres import PostgresInterruptionStore
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER_TENANT = "SYN-m55", "p-m55", "SYN-m55-other"
APPROVER = PrincipalContext(agent_principal="approval-ui", user_principal="alice")
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
LEASE = 5  # the shortest lease FR-191 allows, so the renewer ticks every 5/3 s


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if DSN:
        with psycopg.connect(DSN, autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)",
                                              ([TENANT, OTHER_TENANT],))]
            conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                         " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
            conn.execute("DELETE FROM interruptions WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM standing_decisions WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM workspace_commands WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
            for table in ("mcp_tool_acceptances", "mcp_tool_versions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", ([TENANT, OTHER_TENANT],))
            for table in ("plan_node_states", "plan_versions", "run_events", "messages", "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                               "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
                pass


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


class Script:
    """Turn i makes the calls `turns[i]`, each (tool, arguments, call id); then answers."""

    def __init__(self, *turns):
        self.turns, self.sent = list(turns), 0

    async def send(self, request):
        self.sent += 1
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn < len(self.turns):
            return respond(calls=[ToolCall(id=cid, name=name, arguments=args) for name, args, cid in self.turns[turn]])
        return respond("done")


class Gate:
    """A tool that waits until released, so a test acts mid-run. Async: a sync tool runs inline
    on the run's loop (executor._invoke), and blocking there would freeze the test with it."""

    def __init__(self, name="hold", policy=ApprovalPolicy.AUTO):
        self.entered, self.release, self.ran = threading.Event(), threading.Event(), 0

        async def fn(**arguments):
            self.ran += 1
            self.entered.set()
            deadline = time.monotonic() + 60
            while not self.release.is_set():
                assert time.monotonic() < deadline, "the test never released the tool"
                await asyncio.sleep(0.02)
            return f"{name} ran"

        self.tool = Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy), fn=fn)


def plain(name, policy=ApprovalPolicy.AUTO, ran=None):
    def fn(**arguments):
        if ran is not None:
            ran.append(name)
        return f"{name} ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy), fn=fn)


AGENT = AgentSpec(id="agent", instructions="act", preferred_model="m:x", tool_profile=("hold", "ask", "free"))


def runner_for(store, tools, model, **kwargs):
    return Runner({"m": model}, tools=tools, **kwargs,
                  persistence=Persistence.postgres(DSN, create_schema=False) if store == "postgres" else None)


def config(tenant=TENANT, **fields):
    return RunConfig(tenant_id=tenant, project_id=PROJECT, max_turns=6, **fields)


def row(run_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT status, owner, lease_expires_at, now() FROM runs WHERE run_id = %s",
                            (run_id,)).fetchone()


def counts(run_id):
    with psycopg.connect(DSN) as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table} WHERE run_id = %s", (run_id,)).fetchone()[0]
                     for table in ("run_events", "messages"))


async def wait_until(predicate, timeout=20.0, what="the condition"):
    deadline = time.monotonic() + timeout
    while not await asyncio.to_thread(predicate):
        assert time.monotonic() < deadline, f"{what} never held"
        await asyncio.sleep(0.05)


async def pending(runner, run_id, count=1, tenant=TENANT, timeout=15.0):
    deadline = time.monotonic() + timeout
    while True:
        views = await runner.interruptions(tenant, PROJECT, run_id=run_id, pending_only=True)
        if len(views) >= count:
            return views
        assert time.monotonic() < deadline, f"only {len(views)} of {count} interruptions pending"
        await asyncio.sleep(0.05)


def renewers():
    return [t for t in threading.enumerate() if t.name.startswith("agentsdk-lease")]


# =================================================================================================
# FR-191: the lease columns, the owner, and the renewer
# =================================================================================================


def test_migration_0029_adds_a_nullable_owner_and_lease_to_runs():
    with psycopg.connect(DSN) as conn:
        found = dict(conn.execute(
            "SELECT column_name, data_type || ':' || is_nullable FROM information_schema.columns"
            " WHERE table_name = 'runs' AND column_name IN ('owner', 'lease_expires_at')").fetchall())
    assert found == {"owner": "text:YES", "lease_expires_at": "timestamp with time zone:YES"}, found


@pytest.mark.parametrize("bad", [4, 4.99, 3601, True, float("inf"), float("nan"), "30", None])
def test_lease_seconds_is_a_finite_number_from_5_to_3600(bad):
    with pytest.raises(ValueError) as caught:
        Runner({"m": Script()}, lease_seconds=bad)
    assert "lease_seconds" in str(caught.value)


@pytest.mark.parametrize("good", [5, 30, 3600, 7.5])
def test_lease_seconds_accepts_its_range(good):
    Runner({"m": Script()}, lease_seconds=good)


async def test_a_run_holds_a_fresh_owner_and_a_lease_that_its_end_clears():
    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    first = await runner.run(AGENT, "go", config())
    # The first run entered the gate too: cleared, or the wait below returns before the second run
    # has a row (M72: the full suite read None once).
    assert gate.ran == 1
    gate.entered.clear()
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    status, owner, expires, now = await asyncio.to_thread(row, handle.run_id)
    assert status == "running" and expires is not None
    assert timedelta(seconds=0) < expires - now <= timedelta(seconds=LEASE + 1), (expires, now)
    # host:pid:start, the Runner's id, and a token fresh for each acquisition (FR-191).
    assert owner.startswith(f"{socket.gethostname()}:{os.getpid()}:"), owner
    first_owner = (await asyncio.to_thread(row, first.run_id))[1]
    assert first_owner != owner, "two acquisitions shared an owner value"
    gate.release.set()
    result = await handle.result()
    assert result.status is RunStatus.COMPLETED
    status, owner, expires, _ = await asyncio.to_thread(row, handle.run_id)
    assert (status, expires) == ("completed", None) and owner is not None


async def test_the_renewer_renews_a_live_lease_and_one_that_lapsed_while_still_owned():
    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    first = (await asyncio.to_thread(row, handle.run_id))[2]
    await wait_until(lambda: row(handle.run_id)[2] > first, what="a renewal")
    # A lease that lapsed while still owned is simply renewed: a blip never ends a run.
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 minute' WHERE run_id = %s",
                     (handle.run_id,))
    await wait_until(lambda: row(handle.run_id)[2] > row(handle.run_id)[3], what="the lapsed lease renewed")
    gate.release.set()
    assert (await handle.result()).status is RunStatus.COMPLETED


async def test_a_renewal_never_restores_the_lease_of_a_run_that_ended():
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    result = await runner.run(AGENT, "go", config())
    await asyncio.sleep(LEASE / 3 * 2.5)  # more than two of the renewer's ticks
    assert (await asyncio.to_thread(row, result.run_id))[2] is None


async def test_a_run_whose_owner_is_replaced_stops_with_run_lease_lost_and_writes_nothing_after():
    gate, ran = Gate(), []
    runner = runner_for("postgres", [gate.tool, plain("free", ran=ran)],
                        Script([("hold", {}, "c1")], [("free", {}, "c2")]), lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else', lease_expires_at = now() + interval '1 hour'"
                     " WHERE run_id = %s", (handle.run_id,))
    taken = await asyncio.to_thread(counts, handle.run_id)
    gate.release.set()
    with pytest.raises(RunLeaseLost) as caught:
        await asyncio.wait_for(handle.result(), 20)
    assert isinstance(caught.value, AgentSDKError) and "someone-else" in str(caught.value)
    await asyncio.sleep(0.5)
    assert await asyncio.to_thread(counts, handle.run_id) == taken, "a taken-over run wrote after"
    status, owner, _, _ = await asyncio.to_thread(row, handle.run_id)
    assert (status, owner) == ("running", "someone-else") and ran == []


async def test_runner_run_raises_run_lease_lost_too():
    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    running = asyncio.ensure_future(runner.run(AGENT, "go", config()))
    assert await asyncio.to_thread(gate.entered.wait, 15)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE tenant_id = %s AND status = 'running'", (TENANT,))
    gate.release.set()
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(running, 20)


async def test_the_renewer_detects_a_takeover_while_the_run_waits_on_its_tool():
    """The renewer, not a later write, finds the takeover: the run stops while its tool still
    blocks, and nothing of it is written after."""
    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    taken = await asyncio.to_thread(counts, handle.run_id)
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), LEASE * 2)
    gate.release.set()
    await asyncio.sleep(0.5)
    assert await asyncio.to_thread(counts, handle.run_id) == taken


async def test_one_renewer_thread_per_runner_and_none_after_aclose_or_collection():
    """Each Runner's own thread, followed by identity: other tests' Runners may still be ending."""
    before = set(renewers())
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    await runner.run(AGENT, "go", config())
    await runner.run(AGENT, "go", config())
    mine = set(renewers()) - before
    assert len(mine) == 1 and all(t.daemon for t in mine), mine
    (thread,) = mine
    await runner.aclose()
    await wait_until(lambda: not thread.is_alive(), timeout=LEASE, what="the renewer stopping at aclose()")
    before = set(renewers())
    other = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    await other.run(AGENT, "go", config())
    (thread,) = set(renewers()) - before
    gone = weakref.ref(other)
    del other
    # Polled, not asserted once: under the full suite's load the run's last executor call can
    # still hold the Runner for a moment (M62 regression). A renewer holding it fails at LEASE.
    await wait_until(lambda: gc.collect() >= 0 and gone() is None, timeout=LEASE,
                     what="the Runner collected: the renewer kept its Runner alive (NFR-39)")
    await wait_until(lambda: not thread.is_alive(), timeout=LEASE, what="the renewer stopping on collection")


async def test_the_in_memory_store_takes_no_lease_and_keeps_todays_refusal():
    gate = Gate("ask", ApprovalPolicy.REQUIRE_APPROVAL)
    runner = runner_for("memory", [gate.tool], Script([("ask", {}, "c1")]))
    other = runner_for("memory", [], Script())
    handle = await runner.start(AGENT, "go", config())
    (view,) = await pending(runner, handle.run_id)
    assert view.owner_live is False and view.waiting is True
    # Another in-memory Runner holds a store of its own: it cannot see the interruption at all.
    with pytest.raises(UnknownInterruption):
        await other.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    # FR-192 leaves the in-memory store's waiting check as it was: decidable only by a waiting
    # Runner. Here the run's own Runner, once its wait is gone, is refused InterruptionNotWaiting.
    store = runner._interruption_store()
    assert store.decidable(TENANT, PROJECT, view.interruption.interruption_id) is False
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    gate.release.set()
    assert (await handle.result()).status is RunStatus.COMPLETED


# =================================================================================================
# FR-192: deciding across Runners, and expiry by the database's clock
# =================================================================================================


async def test_another_runner_decides_a_live_owners_pause_and_the_owner_continues_within_5_s():
    ran = []
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran)],
                       Script([("ask", {}, "c1")]), lease_seconds=LEASE)
    other = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    handle = await owner.start(AGENT, "go", config())
    (view,) = await pending(other, handle.run_id)
    assert view.owner_live is True and view.waiting is False
    decided = time.monotonic()
    await other.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(handle.result(), 15)
    assert result.status is RunStatus.COMPLETED and ran == ["ask"]
    assert time.monotonic() - decided < 5.5


async def test_a_run_confirms_its_lease_after_its_wait_and_runs_nothing_once_taken_over():
    """FR-191's check before acting: with a one-hour lease the renewer does not tick within the
    test, so only the confirmation after the wait can find the takeover. The approved call never
    runs, and the run stops with RunLeaseLost."""
    ran = []
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran)],
                       Script([("ask", {}, "c1")]), lease_seconds=3600)
    other = runner_for("postgres", [], Script(), lease_seconds=3600)
    handle = await owner.start(AGENT, "go", config())
    (view,) = await pending(other, handle.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    await other.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert ran == [], "the approved call ran after the run was taken over"


async def test_the_confirmation_alone_finds_a_takeover_when_no_owned_write_comes_first(monkeypatch):
    """The confirmation, isolated (M55 mutation run): the run's events are written unowned here,
    so its ApprovalDecided event cannot find the takeover first; only the check before step 6 can."""
    from agentsdk.postgres import PostgresEventStore

    real = Persistence.event_sink_for
    monkeypatch.setattr(Persistence, "event_sink_for", lambda self, scope: PostgresEventStore(
        self.dsn, scope.tenant_id, scope.project_id, scope.run_id, owner=None))
    ran = []
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran)],
                       Script([("ask", {}, "c1")]), lease_seconds=3600)
    other = runner_for("postgres", [], Script(), lease_seconds=3600)
    handle = await owner.start(AGENT, "go", config())
    (view,) = await pending(other, handle.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    await other.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert ran == [] and real is not None


async def test_a_taken_over_run_attempts_no_cancellation_write(monkeypatch):
    """No cancel decision and no cancelled TOOL message is even attempted (M55 mutation run): the
    owner condition would refuse them, but the run must not try."""
    from agentsdk.postgres import PostgresInterruptionStore as Store
    from agentsdk.postgres import PostgresSessionStore

    attempts = []
    real_decision, real_append = Store.append_decision, PostgresSessionStore.append

    def decision(self, made, **kw):
        attempts.append(("decision", made.source))
        return real_decision(self, made, **kw)

    def append(self, run_id, message, **kwargs):
        if message.role is Role.TOOL:
            attempts.append(("tool message", run_id))
        return real_append(self, run_id, message, **kwargs)

    monkeypatch.setattr(Store, "append_decision", decision)
    monkeypatch.setattr(PostgresSessionStore, "append", append)
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                       Script([("ask", {}, "c1")]), lease_seconds=LEASE)
    handle = await owner.start(AGENT, "go", config())
    await pending(owner, handle.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), LEASE * 3)
    assert attempts == [], attempts


def test_a_checkpoint_stops_a_run_taken_over_as_it_stops_one_asked_to():
    from agentsdk.handle import RunControl

    control = RunControl()
    control.checkpoint()
    control.lease_lost = True
    with pytest.raises(asyncio.CancelledError):
        control.checkpoint()


@pytest.mark.parametrize("mark", [None, "requested", "lease_lost"])
async def test_a_cancel_absorbed_by_a_store_write_is_obeyed_once_it_lands_unless_the_run_was_marked(mark):
    """FR-50, M58 regression gate: a write once begun lands; a cancel arriving meanwhile is absorbed
    only for a run marked to stop at its next checkpoint. One nothing marked -- the loop shutting down,
    the task cancelled directly -- is raised once the write lands: absorbed, a paused run waited on."""
    import time

    from agentsdk.handle import RunControl

    loop, control, wrote = asyncio.get_running_loop(), RunControl(), []
    if mark is not None:
        setattr(control, mark, True)

    async def body():
        task = asyncio.current_task()

        def write():
            loop.call_soon_threadsafe(task.cancel)
            time.sleep(0.2)  # the cancel reaches the task while this write still runs
            wrote.append("landed")
            return "landed"

        return await control.store(write)

    running = asyncio.ensure_future(body())
    if mark is None:
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        assert await running == "landed"
        assert running.cancelling() == 0  # absorbed: the checkpoint stops it
    assert wrote == ["landed"]


async def test_the_terminal_write_and_a_renewal_touch_only_what_their_owner_still_holds():
    """The store's own guards (M55 mutation run): a terminal write by a replaced owner changes
    nothing and raises RunLeaseLost, and a renewal never restores the lease of a run that ended."""
    from agentsdk.postgres import PostgresRunStore, RunScope

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    runs = PostgresRunStore(DSN)
    owner = (await asyncio.to_thread(row, made.run_id))[1]
    assert await asyncio.to_thread(runs.renew, [(made.run_id, owner)], LEASE) == set()
    assert (await asyncio.to_thread(row, made.run_id))[2] is None
    _dead_run(made.run_id, lapsed=False)  # running again, owned by 'gone:...'
    stale = RunScope(run_id=made.run_id, tenant_id=TENANT, project_id=PROJECT, owner=owner)
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(runs.finish_run, stale, "completed")
    status, now_owner, expires, _ = await asyncio.to_thread(row, made.run_id)
    assert (status, now_owner) == ("running", "gone:1:1:r:t") and expires is not None


async def test_an_interruption_is_judged_by_the_databases_clock_when_the_process_runs_fast(monkeypatch):
    """The listing's state by the database's clock (M55 mutation run): the process's clock is
    made two hours fast, and an interruption with an hour to go is still pending."""
    import agentsdk.postgres as pg

    real = datetime

    class Fast(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(hours=2)

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    item = _interruption(made.run_id)
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    monkeypatch.setattr(pg, "datetime", Fast)
    (view,) = await runner.interruptions(TENANT, PROJECT, run_id=made.run_id)
    assert view.state == "pending", view.state


async def test_a_decision_from_another_runner_never_reaches_another_tenancy():
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                       Script([("ask", {}, "c1")]), lease_seconds=LEASE)
    other = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    handle = await owner.start(AGENT, "go", config())
    (view,) = await pending(owner, handle.run_id)
    assert await other.interruptions(OTHER_TENANT, PROJECT, run_id=handle.run_id) == []
    with pytest.raises(LookupError):
        await other.decide(OTHER_TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    handle.cancel()
    await handle.result()


def _dead_run(runner_result_id, *, parent=None, lapsed=True):
    """A finished run's row made to look paused by a process that died: running, owned by no
    live process, its lease lapsed (or live)."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET status = 'running', completed_at = NULL, owner = 'gone:1:1:r:t',"
                     " lease_expires_at = now() + (CASE WHEN %s THEN interval '-1 minute' ELSE interval '1 hour' END),"
                     " parent_run_id = %s WHERE run_id = %s", (lapsed, parent, runner_result_id))


def _interruption(run_id, *, top=None, expires_in=timedelta(hours=1)):
    now = datetime.now(timezone.utc)
    return RunInterruption(
        kind=InterruptionKind.TOOL_APPROVAL, run_id=run_id, request_payload={"tool": "ask"},
        tool_call_id=f"c-{uuid.uuid4().hex[:6]}", created_at=now, tenant_id=TENANT, project_id=PROJECT,
        top_run_id=top or run_id, tool_name="ask", agent_id="agent", trigger="policy", expires_at=now + expires_in)


async def test_a_lapsed_runs_pause_is_decided_and_listed_owner_live_false():
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    item = _interruption(made.run_id)
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    (view,) = await runner.interruptions(TENANT, PROJECT, run_id=made.run_id)
    assert (view.owner_live, view.waiting) == (False, False)
    decision = await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)
    assert decision.decision == "approve"


async def test_a_childs_interruption_is_not_decided_by_a_runner_that_does_not_wait_on_it():
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    parent, child = await runner.run(AGENT, "go", config()), await runner.run(AGENT, "go", config())
    _dead_run(parent.run_id)
    _dead_run(child.run_id, parent=parent.run_id)
    item = _interruption(child.run_id, top=parent.run_id)
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    with pytest.raises(InterruptionNotWaiting):
        await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)


async def test_an_ended_runs_interruption_is_not_waiting():
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    item = _interruption(made.run_id)
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    with pytest.raises(InterruptionNotWaiting):
        await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)


def _decisions(interruption_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT decision, source FROM interruption_decisions WHERE interruption_id = %s",
                            (interruption_id,)).fetchall()


async def test_listing_never_writes_and_decide_on_an_expired_one_records_its_expiry_once():
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    other = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:
        db_now = conn.execute("SELECT now()").fetchone()[0]
    item = _interruption(made.run_id, expires_in=timedelta(seconds=-5))
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    await runner.interruptions(TENANT, PROJECT, run_id=made.run_id)
    assert _decisions(item.interruption_id) == [], "listing wrote a decision"
    # The first finds it expired and records the expiry; the second then finds it decided, in
    # FR-115's order (already decided before expired), and the expiry stays the one row.
    with pytest.raises(InterruptionExpired):
        await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)
    with pytest.raises(InterruptionAlreadyDecided):
        await other.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)
    assert _decisions(item.interruption_id) == [("reject", "expiry")]
    assert db_now is not None


async def test_an_interruptions_expiry_is_the_databases_clock_plus_its_timeout():
    """An item stamped by a process clock two hours slow, with a 60 s timeout: by that clock it
    expired long ago. The store computes its expiry as the database's now() plus the timeout,
    returns it, and judges expiry by the database's clock, so it is pending and decidable."""
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    slow = datetime.now(timezone.utc) - timedelta(hours=2)
    item = _interruption(made.run_id)
    item = dataclasses.replace(item, created_at=slow, expires_at=slow + timedelta(seconds=60))
    stored_item = await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    with psycopg.connect(DSN) as conn:
        stored, db_now = conn.execute("SELECT expires_at, now() FROM interruptions WHERE interruption_id = %s",
                                      (item.interruption_id,)).fetchone()
    assert timedelta(seconds=50) < stored - db_now <= timedelta(seconds=61), (stored, db_now)
    assert stored_item is not None and stored_item.expires_at == stored, "the store returned no stored expiry"
    (view,) = await runner.interruptions(TENANT, PROJECT, run_id=made.run_id)
    assert view.state == "pending" and view.interruption.expires_at == stored
    decision = await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)
    assert decision.source == "principal"


async def test_the_in_memory_decide_on_an_expired_one_records_its_expiry_by_the_process_clock():
    owner = runner_for("memory", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    handle = await owner.start(AGENT, "go", config(approval_timeout=0.3))
    (view,) = await pending(owner, handle.run_id)
    await asyncio.sleep(0.4)
    # Its own wait may record the expiry first (already decided), or decide does (expired).
    with pytest.raises((InterruptionExpired, InterruptionAlreadyDecided)):
        await owner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    (seen,) = await owner.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=False)
    assert seen.decision is not None and seen.decision.source == "expiry"
    await handle.result()


def test_an_interruption_view_has_owner_live_defaulting_false():
    fields = {f.name: f.default for f in InterruptionView.__dataclass_fields__.values()}
    assert fields.get("owner_live") is False and fields.get("waiting") is False


# =================================================================================================
# FR-194: example 46
# =================================================================================================


def _example(*args, env_extra=None, timeout=240):
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL",)}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(REPO / "scripts" / "46_leases.py"), *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_example_46_offline_proves_the_in_memory_refusals_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "needs Postgres" in done.stdout and "FAIL" not in done.stdout


def test_example_46_on_postgres_holds_every_check():
    done = _example("--postgres", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]})
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert "FAIL" not in done.stdout and done.stdout.count("PASS") >= 4, done.stdout


# =================================================================================================
# M55 pre-review: B1, B2, B3, S1, S2, S4
# =================================================================================================


IMAGE = "fake/workspace@sha256:" + "0" * 64


async def _say(cmd):
    cmd.out("hi")
    return 0


class Failing:
    """A model that runs a command first, so a workspace exists; its second call waits until
    told, then fails, so a takeover lands inside it."""

    def __init__(self):
        self.inside, self.go, self.calls = asyncio.Event(), asyncio.Event(), 0

    async def send(self, request):
        self.calls += 1
        if self.calls == 1:
            return respond(calls=[ToolCall(id="c1", name="run_command", arguments={"argv": ["say", "hi"]})])
        self.inside.set()
        await self.go.wait()
        raise RuntimeError("provider connection reset")


def _workspace_spec(*tools):
    from agentsdk.workspace import WorkspaceSpec

    return AgentSpec(id="coder", instructions="use", preferred_model="m:x", tool_profile=("run_command", *tools),
                     workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO))


def _removed(run_id):
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT removed_reason FROM workspaces WHERE run_id = %s", (run_id,))]


async def test_a_run_failing_after_a_takeover_raises_run_lease_lost_and_keeps_its_workspace():
    """Pre-review B2: the failure path confirms the lease before it ends anything."""
    from agentsdk.workspace import FakeProvider

    model = Failing()
    runner = Runner({"m": model}, persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"say": _say}), lease_seconds=3600)
    handle = await runner.start(_workspace_spec(), "go", config())
    await asyncio.wait_for(model.inside.wait(), 15)
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "no workspace was made first"
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    taken = await asyncio.to_thread(counts, handle.run_id)
    model.go.set()
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert await asyncio.to_thread(counts, handle.run_id) == taken
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "a taken-over run removed its workspace"
    await runner.aclose()


async def _held_in_a_workspace(lease_seconds):
    """A run that made its workspace and now waits in a tool, with its Runner and gate."""
    from agentsdk.workspace import FakeProvider

    gate = Gate()
    runner = Runner({"m": Script([("run_command", {"argv": ["say", "hi"]}, "c1")], [("hold", {}, "c2")])},
                    tools=[gate.tool], persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"say": _say}), lease_seconds=lease_seconds)
    handle = await runner.start(_workspace_spec("hold"), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "no workspace was made first"
    return runner, handle, gate


async def test_a_cancel_after_a_takeover_raises_run_lease_lost_and_writes_nothing():
    """Pre-review B2: the cancellation path confirms the lease too, and keeps the workspace."""
    runner, handle, _ = await _held_in_a_workspace(3600)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
    taken = await asyncio.to_thread(counts, handle.run_id)
    handle.cancel("user pressed stop")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert await asyncio.to_thread(counts, handle.run_id) == taken
    assert (await asyncio.to_thread(row, handle.run_id))[:2] == ("running", "someone-else")
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "a taken-over run removed its workspace"
    await runner.aclose()


async def test_a_run_known_taken_over_is_told_so_even_when_the_store_cannot_confirm(monkeypatch):
    """The renewer found the takeover; the confirmation at the run's end then fails to reach the
    store. The run is told RunLeaseLost all the same, and ends nothing."""
    from agentsdk.postgres import PostgresRunStore

    runner, handle, _ = await _held_in_a_workspace(LEASE)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))

    asked = []

    def unreachable(self, scope, lease_seconds):
        asked.append(scope.run_id)
        raise OSError("the store is unreachable")

    monkeypatch.setattr(PostgresRunStore, "confirm", unreachable)
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), LEASE * 3)
    # Known lost, it is told at once and the store is not asked again (round-2 mutation run).
    assert asked == [], asked
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "a taken-over run removed its workspace"
    await runner.aclose()


async def test_an_expired_interruption_of_an_ended_run_is_refused_expired_not_not_waiting():
    """FR-115's order kept (M55 mutation run): expiry is told before whether anyone waits."""
    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    item = _interruption(made.run_id, expires_in=timedelta(seconds=-5))
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    with pytest.raises(InterruptionExpired):
        await runner.decide(TENANT, PROJECT, item.interruption_id, approve=True, principal=APPROVER)
    assert _decisions(item.interruption_id) == [("reject", "expiry")]


async def test_a_store_call_that_finds_the_run_taken_over_marks_it_so_its_next_checkpoint_stops():
    """Pre-review S1: the mark sits where the failure leaves the shielded wait."""
    from agentsdk.handle import RunControl

    control = RunControl()

    def taken():
        raise RunLeaseLost("r", "someone-else")

    with pytest.raises(RunLeaseLost):
        await control.store(taken)
    assert control.lease_lost is True and control.lost_to == "someone-else"
    with pytest.raises(asyncio.CancelledError):
        control.checkpoint()


async def test_an_expired_input_request_is_decided_cancel_from_expiry_on_both_stores():
    """Pre-review B3: expiry by kind -- an approval rejected, an input request cancelled."""
    from agentsdk.interruptions import InMemoryInterruptionStore

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    asked = dataclasses.replace(_interruption(made.run_id, expires_in=timedelta(seconds=-5)),
                                kind=InterruptionKind.ADDITIONAL_USER_INPUT, trigger="server",
                                request_payload={"mode": "form", "message": "name?", "requested_schema": {}})
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, asked)
    with pytest.raises(InterruptionExpired):
        await runner.respond(TENANT, PROJECT, asked.interruption_id, action="cancel", principal=APPROVER)
    assert _decisions(asked.interruption_id) == [("cancel", "expiry")]
    memory = InMemoryInterruptionStore(lambda *_: True)
    late = dataclasses.replace(asked, interruption_id=str(uuid.uuid4()))
    memory.append_interruption(late)
    decision = memory.expire(TENANT, PROJECT, late.interruption_id)
    assert (decision.decision, decision.source) == ("cancel", "expiry")


async def test_a_persons_decision_lands_only_while_the_interruption_is_unexpired():
    """Pre-review S4: checked by the database's clock in the write's own transaction, on
    Postgres, and by the process's clock in memory."""
    from agentsdk.interruptions import InMemoryInterruptionStore, InterruptionDecision

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    item = _interruption(made.run_id, expires_in=timedelta(seconds=-1))
    await asyncio.to_thread(PostgresInterruptionStore(DSN).append_interruption, item)
    person = InterruptionDecision(decision_id=str(uuid.uuid4()), interruption_id=item.interruption_id,
                                  tenant_id=TENANT, project_id=PROJECT, decision="approve", source="principal",
                                  principal=APPROVER, decided_at=datetime.now(timezone.utc))
    with pytest.raises(InterruptionExpired):
        await asyncio.to_thread(PostgresInterruptionStore(DSN).append_decision, person)
    assert _decisions(item.interruption_id) == []
    memory = InMemoryInterruptionStore(lambda *_: True)
    memory.append_interruption(item)
    with pytest.raises(InterruptionExpired):
        memory.append_decision(person)


async def test_after_aclose_a_live_run_keeps_its_lease_until_it_ends():
    """Pre-review S2 (owner: renew until runs end): a run in flight at aclose() is renewed while
    it lives; the renewer's thread then ends."""
    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    await runner.aclose()
    await asyncio.sleep(LEASE * 1.4)
    status, _, expires, now = await asyncio.to_thread(row, handle.run_id)
    assert status == "running" and expires > now, "a live run's lease lapsed after aclose()"
    gate.release.set()
    assert (await handle.result()).status is RunStatus.COMPLETED
    thread = runner._renewer._thread
    await wait_until(lambda: thread is None or not thread.is_alive(), timeout=LEASE * 2,
                     what="the renewer ending once it held no run")


async def test_a_taken_over_run_writes_no_cancel_on_its_mcp_input_request(monkeypatch):
    """Pre-review B1: the MCP input path's writes are owned, and a takeover writes no cancel."""
    import json
    import tempfile

    import agentsdk.mcp as mcp
    from agentsdk.mcp import HttpServer
    from tests.test_mcp_client import Turns, agent
    from tests.test_mcp_http import KEY, Served, _every_listed_version_accepted

    monkeypatch.setattr(mcp, "_read_catalog", _every_listed_version_accepted)
    # Attempts counted, not only what lands: the owner condition would refuse a cancel anyway,
    # and the run must not try (M55 mutation run).
    attempts, real = [], PostgresInterruptionStore.append_decision

    def counted(self, decision, **kw):
        attempts.append(decision.source)
        return real(self, decision, **kw)

    monkeypatch.setattr(PostgresInterruptionStore, "append_decision", counted)
    tools = [{"name": n, "description": f"The fixture's {n}.", "inputSchema": {"type": "object"}}
             for n in ("ask", "sample", "roots", "slow", "echo")]
    with tempfile.TemporaryDirectory() as tmp:
        served = Served(Path(tmp), False, tools=tools)
        runner = Runner({"m": Turns()}, persistence=Persistence.postgres(DSN, create_schema=False),
                        lease_seconds=LEASE, mcp_servers=[HttpServer(alias="web", url=served.url,
                                                                  headers={"X-Fixture-Key": KEY},
                                                                  approval="never", connect_timeout=60)])
        try:
            handle = await runner.start(agent("web__*"), json.dumps([[["web__ask", {}]]]), config())
            deadline = time.monotonic() + 60
            while True:
                views = [v for v in await runner.interruptions(TENANT, PROJECT, run_id=handle.run_id)
                         if v.interruption.kind is not InterruptionKind.TOOL_APPROVAL]
                if views:
                    break
                assert time.monotonic() < deadline, "no input request"
                await asyncio.sleep(0.05)
            with psycopg.connect(DSN, autocommit=True) as conn:
                conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (handle.run_id,))
            # The renewer finds the takeover and stops the run (FR-191); no cancel of the caller's.
            with pytest.raises(RunLeaseLost):
                await asyncio.wait_for(handle.result(), LEASE * 3)
            await asyncio.sleep(1.5)
            assert _decisions(views[0].interruption.interruption_id) == []
            assert "cancel" not in attempts, attempts
        finally:
            await runner.aclose()
            served.stop()


# =================================================================================================
# M55 round 1 (Opus 5, rejected): F1 to F12, and the Fable round's M5, M6 and M9
# =================================================================================================


async def test_the_renewer_renews_on_a_connection_of_its_own_while_the_shared_pool_is_full():
    """F1 (P6-D14): every connection of the shared pool held elsewhere, a live run's lease is
    renewed all the same."""
    import contextlib

    import agentsdk.postgres as pg

    gate = Gate()
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c1")]), lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 15)
    dsn, full, free = runner._persistence.runs._dsn, threading.Event(), threading.Event()

    def hog():
        with contextlib.ExitStack() as stack:
            for _ in range(pg.POOL_MAX_SIZE):
                stack.enter_context(pg._checkout(dsn))
            full.set()
            free.wait(60)

    hogger = threading.Thread(target=hog, daemon=True)
    hogger.start()
    try:
        assert await asyncio.to_thread(full.wait, 40), "the pool was never filled"
        assert pg._pool(dsn).get_stats().get("pool_available", 0) == 0
        await asyncio.sleep(LEASE * 1.4)
        status, _, expires, now = await asyncio.to_thread(row, handle.run_id)
        assert status == "running" and expires > now, f"the lease lapsed while the pool was full: {expires - now}"
    finally:
        free.set()
        hogger.join(30)
    gate.release.set()
    assert (await handle.result()).status is RunStatus.COMPLETED
    await runner.aclose()


def test_the_renewer_reconnects_after_its_connection_fails():
    """F1: a renewal that fails closes its connection, and the next tick opens another."""
    from agentsdk.leases import LeaseRenewer

    class Conn:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class Runs:
        def __init__(self):
            self.opened, self.renewals = [], []

        def lease_connection(self, lease_seconds):
            self.opened.append(Conn())
            return self.opened[-1]

        def renew(self, held, lease_seconds, *, conn):
            self.renewals.append(conn)
            if len(self.renewals) == 1:
                raise OSError("the connection was reset")
            return {run_id for run_id, _ in held}

        def owners(self, run_ids, *, conn):
            return {}

    class Control:
        def lose(self, owner):
            pass

    runs, control = Runs(), Control()
    renewer = LeaseRenewer(runs, 0.3)
    renewer.hold("r", "o", control.lose)
    deadline = time.monotonic() + 10
    while len(runs.renewals) < 3:
        assert time.monotonic() < deadline, "the renewer stopped renewing"
        time.sleep(0.05)
    renewer.stop()
    first, second = runs.opened[0], runs.opened[1]
    assert first.closed and not second.closed and runs.renewals[1] is second and runs.renewals[2] is second


def test_the_renewer_holds_each_runs_callback_weakly_and_drops_a_run_nothing_drives():
    """F6 (NFR-39): the thread reaches no run's control, so an abandoned run's Runner can be
    collected; a run whose control is gone is no longer renewed, and its lease lapses."""
    from agentsdk.leases import LeaseRenewer

    class Runs:
        def __init__(self):
            self.renewed = []

        def lease_connection(self, lease_seconds):
            return None

        def renew(self, held, lease_seconds, *, conn):
            self.renewed.append(sorted(run_id for run_id, _ in held))
            return {run_id for run_id, _ in held}

        def owners(self, run_ids, *, conn):
            return {}

    class Control:
        def lose(self, owner):
            pass

    runs, live, gone = Runs(), Control(), Control()
    renewer = LeaseRenewer(runs, 0.3)
    renewer.hold("live", "o", live.lose)
    renewer.hold("gone", "o", gone.lose)
    watched = weakref.ref(gone)
    del gone
    gc.collect()
    assert watched() is None, "the renewer kept the abandoned run's control alive"
    deadline = time.monotonic() + 10
    while not runs.renewed or runs.renewed[-1] != ["live"]:
        assert time.monotonic() < deadline, f"renewals {runs.renewed[-3:]}"
        time.sleep(0.05)
    renewer.stop()
    assert "gone" not in renewer._held and live is not None


def test_an_owner_names_this_process_by_its_start_time():
    """F7 (FR-151's host:pid:start): the start is the process's, as workspace owners read it."""
    from agentsdk.leases import new_owner
    from agentsdk.workspace.owner import this_owner

    assert new_owner("r1").startswith(this_owner() + ":r1:")


async def test_a_run_taken_over_after_its_last_write_keeps_its_workspace(monkeypatch):
    """F3: the success path confirms the lease before it ends anything. The takeover commits
    right after the run's final message, with nothing owned written after it."""
    from agentsdk.postgres import PostgresSessionStore
    from agentsdk.workspace import FakeProvider

    # M59 (FR-202, NFR-60's listed edit): a leased run's assistant message is written by append_turn.
    taken, real = [], PostgresSessionStore.append_turn

    def append(self, run_id, message, *args, **kw):
        written = real(self, run_id, message, *args, **kw)
        if message.role is Role.ASSISTANT and message.content == "done":
            with psycopg.connect(DSN, autocommit=True) as conn:
                conn.execute("UPDATE runs SET owner = 'someone-else' WHERE run_id = %s", (run_id,))
            taken.append(run_id)
        return written

    monkeypatch.setattr(PostgresSessionStore, "append_turn", append)
    runner = Runner({"m": Script([("run_command", {"argv": ["say", "hi"]}, "c1")])},
                    persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"say": _say}), lease_seconds=3600)
    handle = await runner.start(_workspace_spec(), "go", config())
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert taken == [handle.run_id], "the takeover never fired"
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "a taken-over run removed its workspace"
    assert (await asyncio.to_thread(row, handle.run_id))[:2] == ("running", "someone-else")
    await runner.aclose()


async def test_every_owned_interruption_and_budget_write_refuses_a_replaced_owner():
    """F4: the run's interruptions, the decisions it writes as the run, its expiry decision and
    its budget columns each land only while their owner owns the run, and write nothing else."""
    from agentsdk.interruptions import InterruptionDecision
    from agentsdk.postgres import PostgresRunStore, RunScope

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id, lapsed=False)  # owned now by 'gone:1:1:r:t'
    store, stale, owner = PostgresInterruptionStore(DSN), "replaced", "gone:1:1:r:t"

    item = _interruption(made.run_id)
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(store.append_interruption, item, owner=stale)
    assert await runner.interruptions(TENANT, PROJECT, run_id=made.run_id, pending_only=False) == []
    await asyncio.to_thread(store.append_interruption, item, owner=owner)
    cancel = InterruptionDecision(decision_id=str(uuid.uuid4()), interruption_id=item.interruption_id,
                                  tenant_id=TENANT, project_id=PROJECT, decision="reject", source="cancel",
                                  decided_at=datetime.now(timezone.utc))
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(store.append_decision, cancel, owner=stale)
    assert _decisions(item.interruption_id) == []

    late = _interruption(made.run_id, expires_in=timedelta(seconds=-5))
    await asyncio.to_thread(store.append_interruption, late, owner=owner)
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(store.expire, TENANT, PROJECT, late.interruption_id, owner=stale)
    assert _decisions(late.interruption_id) == []

    def spend():
        with psycopg.connect(DSN) as conn:
            return conn.execute("SELECT budget_spend FROM execution_manifests WHERE run_id = %s",
                                (made.run_id,)).fetchall()

    before = await asyncio.to_thread(spend)
    assert len(before) == 1, "the run has no manifest to write to"
    scope = RunScope(run_id=made.run_id, tenant_id=TENANT, project_id=PROJECT, owner=stale)
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(PostgresRunStore(DSN)._write_budget_columns, scope, {"m55": "stale"}, None)
    assert await asyncio.to_thread(spend) == before


async def test_a_persons_decision_on_one_decided_then_expired_hears_already_decided_on_both_stores():
    """F5: FR-115's order, already decided before expired, on Postgres as in memory."""
    from agentsdk.interruptions import InMemoryInterruptionStore, InterruptionDecision

    def person(item):
        return InterruptionDecision(decision_id=str(uuid.uuid4()), interruption_id=item.interruption_id,
                                    tenant_id=TENANT, project_id=PROJECT, decision="approve", source="principal",
                                    principal=APPROVER, decided_at=datetime.now(timezone.utc))

    runner = runner_for("postgres", [], Script(), lease_seconds=LEASE)
    made = await runner.run(AGENT, "go", config())
    _dead_run(made.run_id)
    store, item = PostgresInterruptionStore(DSN), _interruption(made.run_id)
    await asyncio.to_thread(store.append_interruption, item)
    await asyncio.to_thread(store.append_decision, person(item))
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE interruptions SET expires_at = now() - interval '1 minute' WHERE interruption_id = %s",
                     (item.interruption_id,))
    with pytest.raises(InterruptionAlreadyDecided):
        await asyncio.to_thread(store.append_decision, person(item))
    assert _decisions(item.interruption_id) == [("approve", "principal")]
    memory = InMemoryInterruptionStore(lambda *_: True)
    soon = dataclasses.replace(item, expires_at=datetime.now(timezone.utc) + timedelta(seconds=0.2))
    memory.append_interruption(soon)
    memory.append_decision(person(soon))
    time.sleep(0.3)
    with pytest.raises(InterruptionAlreadyDecided):
        memory.append_decision(person(soon))


async def test_the_approval_wait_rereads_within_4_5_s_never_spins_and_carries_the_stored_expiry(monkeypatch):
    """F10, F12 and the Fable round's M9: the wait re-reads at most 4.5 s apart; with the
    database's expiry 4 s after the process's (a process clock 4 s fast), it re-reads at a
    bounded rate until the database says expired; ApprovalRequested carries the stored expiry."""
    from agentsdk.events import EventType

    reads, real = [], PostgresInterruptionStore.interruption

    def read(self, *args, **kw):
        reads.append(time.monotonic())
        return real(self, *args, **kw)

    monkeypatch.setattr(PostgresInterruptionStore, "interruption", read)
    owner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]),
                       lease_seconds=LEASE)
    handle = await owner.start(AGENT, "go", config(approval_timeout=6))
    (view,) = await pending(owner, handle.run_id)
    stored = view.interruption.expires_at
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE interruptions SET expires_at = expires_at + interval '4 seconds'"
                     " WHERE interruption_id = %s", (view.interruption.interruption_id,))
    result = await asyncio.wait_for(handle.result(), 30)
    assert _decisions(view.interruption.interruption_id) == [("reject", "expiry")]
    gaps = [b - a for a, b in zip(reads, reads[1:])]
    assert reads and max(gaps) <= 4.6, f"re-reads {len(reads)}, gaps {[round(g, 2) for g in gaps]}"
    assert len(reads) <= 20, f"the wait spun: {len(reads)} re-reads in about 10 s"
    [asked] = [e for e in result.events if e.event_type is EventType.APPROVAL_REQUESTED]
    assert datetime.fromisoformat(asked.payload["expires_at"]) == stored, (asked.payload, stored)


@pytest.mark.parametrize("jump", [timedelta(hours=1), timedelta(hours=-1)], ids=["fast", "slow"])
async def test_the_mcp_input_wait_is_owned_expires_by_the_databases_clock_and_carries_the_stored_expiry(
        monkeypatch, jump):
    """F2, F12 and the Fable round's M5 and M6: the MCP input wait records its request and its
    expiry as the run, decides expiry when the database says so, and only then -- here the
    process's clock jumps an hour ahead, or behind, once the request waits -- re-reads at most
    4.5 s apart without spinning, and InputRequested carries the stored expiry."""
    import json
    import tempfile

    import agentsdk.mcp as mcp
    from agentsdk.events import EventType
    from agentsdk.mcp import HttpServer
    from tests.test_mcp_client import Turns, agent
    from tests.test_mcp_http import KEY, Served, _every_listed_version_accepted

    monkeypatch.setattr(mcp, "_read_catalog", _every_listed_version_accepted)
    real_now, ahead, jumped = datetime, [timedelta(0)], []

    class Jumping(real_now):
        @classmethod
        def now(cls, tz=None):
            if ahead[0]:
                jumped.append(1)
            return real_now.now(tz) + ahead[0]

    monkeypatch.setattr(mcp, "datetime", Jumping)
    writes, reads, expired_at = [], [], []
    real_append, real_expire = PostgresInterruptionStore.append_interruption, PostgresInterruptionStore.expire
    real_read, real_decision = PostgresInterruptionStore.interruption, PostgresInterruptionStore.append_decision

    def db_now():
        with psycopg.connect(DSN) as conn:
            return conn.execute("SELECT now()").fetchone()[0]

    def append(self, item, *args, **kw):
        writes.append(("interruption", kw.get("owner")))
        return real_append(self, item, *args, **kw)

    def expire(self, *args, **kw):
        writes.append(("expire", kw.get("owner")))
        decided = real_expire(self, *args, **kw)
        if decided is not None:
            expired_at.append(db_now())
        return decided

    def decision(self, made, **kw):
        writes.append((made.source, kw.get("owner")))
        if made.source == "expiry":
            expired_at.append(db_now())  # the database's clock as the process writes its expiry
        return real_decision(self, made, **kw)

    def read(self, *args, **kw):
        reads.append(time.monotonic())
        ahead[0] = jump  # from the wait's first read on, the process runs an hour fast, or slow
        return real_read(self, *args, **kw)

    for name, fn in (("append_interruption", append), ("expire", expire), ("interruption", read),
                     ("append_decision", decision)):
        monkeypatch.setattr(PostgresInterruptionStore, name, fn)
    tools = [{"name": n, "description": f"The fixture's {n}.", "inputSchema": {"type": "object"}}
             for n in ("ask", "sample", "roots", "slow", "echo")]
    with tempfile.TemporaryDirectory() as tmp:
        served = Served(Path(tmp), False, tools=tools)
        runner = Runner({"m": Turns()}, persistence=Persistence.postgres(DSN, create_schema=False),
                        lease_seconds=LEASE, mcp_servers=[HttpServer(alias="web", url=served.url,
                                                                  headers={"X-Fixture-Key": KEY},
                                                                  approval="never", connect_timeout=60)])
        try:
            handle = await runner.start(agent("web__*"), json.dumps([[["web__ask", {}]]]), config(approval_timeout=10))
            owner = None
            deadline = time.monotonic() + 60
            while owner is None:
                assert time.monotonic() < deadline, "the run never started"
                owner = (await asyncio.to_thread(row, handle.run_id) or (None, None))[1]
                await asyncio.sleep(0.05)
            deadline = time.monotonic() + 60
            while True:
                views = [v for v in await runner.interruptions(TENANT, PROJECT, run_id=handle.run_id,
                                                               pending_only=False)
                         if v.interruption.kind is not InterruptionKind.TOOL_APPROVAL]
                if views:
                    break
                assert time.monotonic() < deadline, "no input request"
                await asyncio.sleep(0.05)
            ident = views[0].interruption.interruption_id
            with psycopg.connect(DSN) as conn:
                stored = conn.execute("SELECT expires_at FROM interruptions WHERE interruption_id = %s",
                                      (ident,)).fetchone()[0]
            result = await asyncio.wait_for(handle.result(), 60)
        finally:
            await runner.aclose()
            served.stop()
    assert jumped, "the process's clock never ran ahead"
    assert _decisions(ident) == [("cancel", "expiry")]
    assert expired_at and all(at >= stored for at in expired_at), f"expiry decided at {expired_at}, stored {stored}"
    assert ("interruption", owner) in writes and ("expire", owner) in writes, writes
    assert all(who == owner for _, who in writes), writes
    gaps = [b - a for a, b in zip(reads, reads[1:])]
    assert reads and max(gaps) <= 4.6, f"re-reads {len(reads)}, gaps {[round(g, 2) for g in gaps]}"
    assert len(reads) <= 20, f"the wait spun: {len(reads)} re-reads in about 10 s"
    if jump > timedelta(0):  # round-2 pre-review NB1: past its expiry by the process's clock, soon
        assert gaps[0] <= 0.5, f"gaps {[round(g, 2) for g in gaps]}"
    [asked] = [e for e in result.events if e.event_type is EventType.INPUT_REQUESTED]
    assert datetime.fromisoformat(asked.payload["expires_at"]) == stored, (asked.payload, stored)


# =================================================================================================
# M55 round-2 pre-review (Sonnet 5.5): B1, NB1 to NB4
# =================================================================================================


DECIDING = contextvars.ContextVar("deciding", default=False)  # a person's decide, not the run's writes


def _spy_owned_writes(monkeypatch):
    """Every interruption write the store is asked for by a run, as (what, source, owner keyword);
    a write a person's decide makes (FR-191 leaves those unconditioned) is not counted."""
    writes = []
    real_append, real_expire = PostgresInterruptionStore.append_interruption, PostgresInterruptionStore.expire
    real_decision = PostgresInterruptionStore.append_decision

    def note(what, source, kw):
        if not DECIDING.get():  # asyncio.to_thread carries the decide's context to its thread
            writes.append((what, source, kw.get("owner")))

    def append(self, item, *args, **kw):
        decided = args[0] if args else kw.get("decision")
        note("interruption", None if decided is None else decided.source, kw)
        return real_append(self, item, *args, **kw)

    def expire(self, *args, **kw):
        note("expire", "expiry", kw)
        return real_expire(self, *args, **kw)

    def decision(self, made, **kw):
        note("decision", made.source, kw)
        return real_decision(self, made, **kw)

    # FR-196 (M57, NFR-55): a paused turn writes its interruptions through append_pause, each an
    # "interruption" write carrying append_pause's owner.
    real_pause = PostgresInterruptionStore.append_pause

    def pause(self, items, *args, **kw):
        for _, decided in items:
            note("interruption", None if decided is None else decided.source, kw)
        return real_pause(self, items, *args, **kw)

    for name, fn in (("append_interruption", append), ("expire", expire), ("append_decision", decision),
                     ("append_pause", pause)):
        monkeypatch.setattr(PostgresInterruptionStore, name, fn)
    return writes


def _as_this_run(who):
    from agentsdk.workspace.owner import this_owner

    return who is not None and who.startswith(this_owner() + ":")


async def test_the_runs_own_approval_writes_each_carry_its_owner(monkeypatch):
    """NB2: the loop's request, standing, expiry and cancellation writes are each made as the run,
    so a store that conditions them on the owner (F4) is asked to."""
    writes = _spy_owned_writes(monkeypatch)
    ask = plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)

    # The request, and a sibling decided by a standing decision made while the turn waits.
    runner = runner_for("postgres", [ask], Script([("ask", {"x": "1"}, "c1"), ("ask", {"x": "2"}, "c2")]),
                        lease_seconds=LEASE)
    handle = await runner.start(AGENT, "go", config())
    first, _ = await pending(runner, handle.run_id, 2)
    deciding = DECIDING.set(True)
    try:
        await runner.decide(TENANT, PROJECT, first.interruption.interruption_id, approve=True, principal=APPROVER,
                            sticky=True)
    finally:
        DECIDING.reset(deciding)
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.COMPLETED
    assert "principal" not in [w[1] for w in writes], writes  # the decide's own writes are not counted
    assert [w[0] for w in writes].count("interruption") == 2 and ("decision", "standing") in [w[:2] for w in writes], writes
    # The expiry.
    expiring = runner_for("postgres", [ask], Script([("ask", {}, "c1")]), lease_seconds=LEASE)
    await expiring.run(AGENT, "go", config(approval_timeout=0.5))
    assert any(w[0] == "expire" for w in writes), writes
    # The cancellation.
    cancelled = runner_for("postgres", [ask], Script([("ask", {}, "c1")]), lease_seconds=LEASE)
    handle = await cancelled.start(AGENT, "go", config())
    await pending(cancelled, handle.run_id)
    handle.cancel("stop")
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.CANCELLED
    assert ("decision", "cancel") in [w[:2] for w in writes], writes
    assert all(_as_this_run(who) for _, _, who in writes), writes
    for each in (runner, expiring, cancelled):
        await each.aclose()


async def test_the_mcp_unsupported_and_cancel_writes_each_carry_the_runs_owner(monkeypatch):
    """NB2: an MCP server's unsupported request is recorded as the run, and so is the cancel of an
    input request whose run is cancelled while it waits."""
    import json
    import tempfile

    import agentsdk.mcp as mcp
    from agentsdk.mcp import HttpServer
    from tests.test_mcp_client import Turns, agent
    from tests.test_mcp_http import KEY, Served, _every_listed_version_accepted

    monkeypatch.setattr(mcp, "_read_catalog", _every_listed_version_accepted)
    writes = _spy_owned_writes(monkeypatch)
    tools = [{"name": n, "description": f"The fixture's {n}.", "inputSchema": {"type": "object"}}
             for n in ("ask", "sample", "roots", "slow", "echo")]
    with tempfile.TemporaryDirectory() as tmp:
        served = Served(Path(tmp), False, tools=tools)
        runner = Runner({"m": Turns()}, persistence=Persistence.postgres(DSN, create_schema=False),
                        lease_seconds=LEASE, mcp_servers=[HttpServer(alias="web", url=served.url,
                                                                  headers={"X-Fixture-Key": KEY},
                                                                  approval="never", connect_timeout=60)])
        try:
            await runner.run(agent("web__*"), json.dumps([[["web__sample", {}]]]), config())
            assert ("interruption", "unsupported") in [w[:2] for w in writes], writes
            handle = await runner.start(agent("web__*"), json.dumps([[["web__ask", {}]]]), config())
            deadline = time.monotonic() + 60
            while not [v for v in await runner.interruptions(TENANT, PROJECT, run_id=handle.run_id)
                       if v.interruption.kind is not InterruptionKind.TOOL_APPROVAL]:
                assert time.monotonic() < deadline, "no input request"
                await asyncio.sleep(0.05)
            handle.cancel("stop")
            assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.CANCELLED
        finally:
            await runner.aclose()
            served.stop()
    assert ("decision", "cancel") in [w[:2] for w in writes], writes
    assert all(_as_this_run(who) for _, _, who in writes), writes


async def test_the_approval_wait_rereads_soon_once_its_process_clock_is_past_the_expiry(monkeypatch):
    """NB1: the store's clock behind the process's, the wait re-reads within a fraction of a second
    of passing the expiry by its own clock, then backs off (F10: no spin), rather than a second later."""
    from agentsdk.interruptions import InMemoryInterruptionStore

    late, real = [], InMemoryInterruptionStore.interruption

    def read(self, *args, **kw):
        # The store's clock a second behind the process's: it reads expired a second later.
        view = real(self, *args, now=datetime.now(timezone.utc) - timedelta(seconds=1))
        if view.decision is None and view.state == "pending" and datetime.now(timezone.utc) >= view.interruption.expires_at:
            late.append(time.monotonic())  # past the expiry by the process's clock, not the store's
        return view

    monkeypatch.setattr(InMemoryInterruptionStore, "interruption", read)
    runner = runner_for("memory", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    from agentsdk.events import EventType

    result = await runner.run(AGENT, "go", config(approval_timeout=0.3))
    assert [e.payload["source"] for e in result.events if e.event_type is EventType.APPROVAL_DECIDED] == ["expiry"]
    gaps = [b - a for a, b in zip(late, late[1:])]
    assert gaps and gaps[0] <= 0.25, f"late re-reads {len(late)}, gaps {[round(g, 2) for g in gaps]}"
    assert len(late) <= 12, f"the wait spun: {len(late)} re-reads in about a second"


async def test_a_loss_found_while_the_lease_is_confirmed_keeps_the_workspace(monkeypatch):
    """NB3: the renewer finds the takeover during the success path's confirmation, which then
    succeeds; the run is told RunLeaseLost all the same and ends nothing."""
    from agentsdk.postgres import PostgresRunStore
    from agentsdk.workspace import FakeProvider

    real, told = PostgresRunStore.confirm, []
    runner = Runner({"m": Script([("run_command", {"argv": ["say", "hi"]}, "c1")])},
                    persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"say": _say}), lease_seconds=3600)

    def confirm(self, scope, lease_seconds):
        real(self, scope, lease_seconds)
        lost = runner._renewer._held[scope.run_id][1]()
        lost("someone-else")  # as the renewer would, from its thread, during the round trip
        told.append(scope.run_id)

    monkeypatch.setattr(PostgresRunStore, "confirm", confirm)
    handle = await runner.start(_workspace_spec(), "go", config())
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    assert told and told[0] == handle.run_id, "the confirmation never ran"
    assert await asyncio.to_thread(_removed, handle.run_id) == [None], "a run known taken over removed its workspace"
    await runner.aclose()


def test_the_renewer_closes_its_connection_while_it_holds_no_run_and_ends_soon_after_close():
    """NB4: an idle renewer holds no connection, and close() wakes it, so its thread ends at once,
    not a renewal period later."""
    from agentsdk.leases import LeaseRenewer

    class Conn:
        closed = False

        def close(self):
            self.closed = True

    class Runs:
        def __init__(self):
            self.opened, self.renewals = [], 0

        def lease_connection(self, lease_seconds):
            self.opened.append(Conn())
            return self.opened[-1]

        def renew(self, held, lease_seconds, *, conn):
            self.renewals += 1
            return {run_id for run_id, _ in held}

        def owners(self, run_ids, *, conn):
            return {}

    class Control:
        def lose(self, owner):
            pass

    runs, control = Runs(), Control()
    renewer = LeaseRenewer(runs, 0.3)
    renewer.hold("r", "o", control.lose)
    deadline = time.monotonic() + 10
    while not runs.renewals:
        assert time.monotonic() < deadline, "the renewer never renewed"
        time.sleep(0.02)
    renewer.release("r")
    deadline = time.monotonic() + 2
    while not runs.opened[0].closed:
        assert time.monotonic() < deadline, "an idle renewer kept its connection"
        time.sleep(0.02)
    slow = LeaseRenewer(runs, 60)  # a renewal every 20 s
    slow.hold("s", "o", control.lose)
    thread, renewed = slow._thread, runs.renewals
    slow._wake.set()  # one renewal now, which opens its connection
    deadline = time.monotonic() + 5
    while runs.renewals == renewed:
        assert time.monotonic() < deadline, "the woken renewer never renewed"
        time.sleep(0.02)
    slow.release("s")
    deadline = time.monotonic() + 2
    while not runs.opened[-1].closed:
        assert time.monotonic() < deadline, "releasing its last run left the renewer's connection open"
        time.sleep(0.02)
    slow.close()
    thread.join(2)
    assert not thread.is_alive(), "close() left the renewer asleep for its renewal period"
    renewer.stop()


# =================================================================================================
# M55 round 2 review (Opus 5): F-A, F-C, F-D
# =================================================================================================


def _example_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("example_46", REPO / "scripts" / "46_leases.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _raise_on(monkeypatch, cls, name, nth):
    """`cls.name` raises RuntimeError on its nth call and runs as before otherwise; the hits."""
    real, hits = getattr(cls, name), []

    async def patched(self, *args, **kwargs):
        hits.append(name)
        if len(hits) == nth:
            raise RuntimeError("injected")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(cls, name, patched)
    return hits


@pytest.mark.parametrize("what, nth, failed", [("decide", 1, 0), ("decide", 2, 1), ("result", 1, 2),
                                               ("decide", 3, 3)])
def test_example_46_records_a_fail_for_a_check_whose_step_raises_and_runs_the_others(monkeypatch, what, nth,
                                                                                    failed):
    from agentsdk.handle import RunHandle

    monkeypatch.setenv("DATABASE_URL", DSN)
    example = _example_module()
    hits = _raise_on(monkeypatch, Runner if what == "decide" else RunHandle, what, nth)
    checks = asyncio.run(example.postgres(DSN))
    assert len(hits) >= nth, f"the injected {what} fired {len(hits)} times"
    assert [label for label, _, _ in checks] == list(example.CHECKS), checks
    assert checks[failed] == (example.CHECKS[failed], False, "raised RuntimeError"), checks
    for index, (label, passed, why) in enumerate(checks):
        if index != failed and not (failed == 0 and index == 1):  # check 2 needs check 1's second pause
            assert passed is True, (label, why)


def test_example_46_offline_records_a_fail_for_a_refusal_of_another_kind(monkeypatch):
    example = _example_module()
    hits = _raise_on(monkeypatch, Runner, "decide", 1)
    checks = asyncio.run(example.offline())
    assert hits == ["decide"]
    # The second check still ran. Its verdict counts renewer threads process-wide, which another
    # suite's Runners can hold in a shared session; the example's own process is proved above.
    assert checks[0][1:] == (False, "raised RuntimeError") and len(checks) == 2, checks
    assert checks[1][0] == "in memory, a paused run takes no lease: no renewer runs", checks


async def test_the_renewers_connection_is_refused_on_an_event_loop(monkeypatch):
    from agentsdk import postgres

    opened = []
    monkeypatch.setattr(postgres.psycopg, "connect", lambda *a, **k: opened.append(k))
    with pytest.raises(RuntimeError):
        postgres.PostgresRunStore("postgresql://unused").lease_connection(30)
    assert opened == []  # refused before connecting; the control: the same call off the loop connects
    await asyncio.to_thread(postgres.PostgresRunStore("postgresql://unused").lease_connection, 30)
    assert len(opened) == 1, "the thread's call never connected"


@pytest.mark.parametrize("lease, connect, statement", [(5, 1, 1666), (30, 10, 10000), (3600, 1200, 1200000)])
def test_the_renewers_timeouts_are_a_third_of_the_lease(monkeypatch, lease, connect, statement):
    from agentsdk import postgres

    opened = []
    monkeypatch.setattr(postgres.psycopg, "connect", lambda *a, **k: opened.append(k))
    postgres.PostgresRunStore("postgresql://unused").lease_connection(lease)
    [given] = opened
    assert given["connect_timeout"] == connect and given["options"] == f"-c statement_timeout={statement}"
    assert given["autocommit"] is True
