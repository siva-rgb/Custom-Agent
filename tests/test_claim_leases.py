"""M56 gate: claim-locks on leases (FR-195, AC-114, NFR-55, NFR-58, NFR-59).

A claim-lock's cross-process hold is a `claim_leases` row, not a session-level advisory lock on a
pooled connection: one holder per key across processes, no pooled connection held for the hold
(C6), a dead holder's lease lapses (FR-95), a lease is never renewed past its operation's bound,
and a write under a key whose lease its holder no longer holds is refused `ClaimLeaseLost`, keeps
nothing and counts as one of FR-98's attempts. Owner choices at the pre-flight: DECISION-031b830c.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest

import agentsdk
from agentsdk import claimlock
from agentsdk.claimlock import ClaimLock, KeyFailed, lock_key
from agentsdk.config import normalise_database_url
from agentsdk.events import EventType
from agentsdk.postgres import PostgresEvidenceStore, PostgresLedgerStore

from test_claim_lock import AGENT, PROJECT, URL, Slow, config, remove_what_the_test_wrote, runner_for  # noqa: F401 - its fixture removes the runs

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, OTHER_TENANT = "SYN-m24", "SYN-m24-other"  # test_claim_lock's fixture removes their runs
KEYS: list[str] = []


def query(sql, params=()):
    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else cur.rowcount


def key_for(label: str) -> str:
    """A fresh key this test records, so the teardown deletes only its own rows (AC-44)."""
    key = lock_key("fetch", "SYN-m56", PROJECT, "", "PROJECT", f"https://m56.test/{label}/{uuid.uuid4()}", "", "")
    KEYS.append(key)
    return key


def lease_row(key: str):
    rows = query("SELECT holder, expires_at, now() FROM claim_leases WHERE lock_key = %s", (key,))
    return rows[0] if rows else None


def lapse(key: str, *, retaken: bool = False) -> None:
    """The key's lease lapses, or is taken by another holder, as a dead or stalled holder's would."""
    if retaken:
        query("UPDATE claim_leases SET holder = %s, expires_at = now() + interval '30 seconds'"
              " WHERE lock_key = %s", (str(uuid.uuid4()), key))
    else:
        query("UPDATE claim_leases SET expires_at = now() - interval '1 second' WHERE lock_key = %s", (key,))


@pytest.fixture(autouse=True)
def remove_the_leases_this_test_recorded():
    yield
    if DSN and KEYS:
        query("DELETE FROM claim_leases WHERE lock_key = ANY(%s)", (list(KEYS),))
        KEYS.clear()


# =================================================================================================
# The table, and a hold that holds no pooled connection (C6)
# =================================================================================================


def test_migration_0030_adds_the_claim_leases_table():
    columns = dict(query("SELECT column_name, data_type FROM information_schema.columns"
                         " WHERE table_name = 'claim_leases'"))
    assert columns == {"lock_key": "text", "holder": "uuid", "expires_at": "timestamp with time zone"}
    primary = query("SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid"
                    " AND a.attnum = ANY(i.indkey) WHERE i.indrelid = 'claim_leases'::regclass AND i.indisprimary")
    assert primary == [("lock_key",)]
    assert (REPO / "agentsdk" / "migrations" / "0030_claim_leases.sql").is_file()


def in_use() -> int:
    """Pooled connections checked out, once the pool has finished opening its own (as
    test_claim_lock_followup's): a pool still opening counts its new connections as in use."""
    from agentsdk import postgres

    pool = postgres._pool(DSN)
    pool.wait(timeout=10)
    stats = pool.get_stats()
    return stats.get("pool_size", 0) - stats.get("pool_available", 0)


async def test_a_holder_has_a_lease_row_and_holds_no_pooled_connection_or_advisory_lock():
    lock, key = ClaimLock(DSN), key_for("held")
    before = await asyncio.to_thread(in_use)
    inside, release, seen = asyncio.Event(), asyncio.Event(), {}

    async def hold(waited):
        seen["held"] = claimlock.held()
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    row = lease_row(key)
    during = await asyncio.to_thread(in_use)
    advisory = query("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = 4")[0][0]
    release.set()
    await task
    assert row is not None and str(row[0]) == seen["held"][1] and seen["held"][0] == key
    assert row[1] > row[2], "the lease had already lapsed while held"
    assert during == before, (before, during)
    assert advisory == 0
    assert lease_row(key) is None, "the lease was not released when its operation ended"
    assert claimlock.held() is None


@pytest.mark.parametrize("ending", ["raises", "cancelled"])
async def test_the_lease_is_released_however_the_operation_ends(ending):
    lock, key = ClaimLock(DSN), key_for(ending)
    inside = asyncio.Event()

    async def op(waited):
        inside.set()
        if ending == "raises":
            raise RuntimeError("the holder's operation failed")
        await asyncio.sleep(3600)

    task = asyncio.create_task(lock.run(key, op))
    await inside.wait()
    if ending == "cancelled":
        await asyncio.sleep(0.05)
        task.cancel()
    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        await task
    assert lease_row(key) is None


async def test_a_holder_whose_key_was_taken_leaves_the_new_holders_lease_when_it_ends():
    lock, key = ClaimLock(DSN), key_for("retaken-release")
    inside, release = asyncio.Event(), asyncio.Event()
    other = str(uuid.uuid4())

    async def hold(waited):
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    query("UPDATE claim_leases SET holder = %s WHERE lock_key = %s", (other, key))
    release.set()
    await task
    row = lease_row(key)
    assert row is not None and str(row[0]) == other, "the old holder's release deleted the new holder's lease"


async def test_a_call_cancelled_while_releasing_returns_only_once_its_lease_is_gone(monkeypatch):
    """FR-98 C1 on leases: however often it is cancelled, the call ends after its release, not before."""
    real = claimlock._release

    def slow_release(*args):
        time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(claimlock, "_release", slow_release)
    lock, key = ClaimLock(DSN), key_for("cancel-release")
    task = asyncio.create_task(lock.run(key, lambda w: asyncio.sleep(0, result="done")))
    while lease_row(key) is None and not task.done():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)  # now inside the slow release
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.02)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lease_row(key) is None, "the call returned before its lease was released"


async def test_32_concurrent_holders_on_a_pool_of_4_connections_all_complete(monkeypatch):
    """C6: under the advisory lock each holder kept a pooled connection while its own operation
    drew on the same pool, so 32 holders on fewer connections could never all complete."""
    from agentsdk import postgres

    small = DSN + ("&" if "?" in DSN else "?") + "application_name=m56_c6"
    monkeypatch.setattr(postgres, "POOL_MAX_SIZE", 4)
    lock = ClaimLock(small)
    inside, everyone = [], asyncio.Event()

    def through_the_pool():
        with postgres._checkout(small) as conn:
            return conn.execute("SELECT 1").fetchone()[0]

    async def op(waited):
        inside.append(1)
        if len(inside) == 32:
            everyone.set()
        await everyone.wait()  # all 32 hold their keys at once before any draws on the pool
        return await asyncio.to_thread(through_the_pool)

    try:
        done = await asyncio.wait_for(asyncio.gather(*(lock.run(key_for(f"c6-{i}"), op) for i in range(32))), 60)
        assert done == [1] * 32
        assert postgres._pool(small).max_size == 4
    finally:
        pool = postgres._POOLS.pop(small, None)
        if pool is not None:
            pool.close()


# =================================================================================================
# Across processes: one holder at a time, and a dead holder lapses (FR-95)
# =================================================================================================

HOLDER = textwrap.dedent("""
    import asyncio, os, sys
    from agentsdk.claimlock import ClaimLock
    from agentsdk.config import normalise_database_url

    async def main():
        lock = ClaimLock(normalise_database_url(os.environ["DATABASE_URL"]), lease_seconds=5)

        async def op(waited):
            print("held", flush=True)
            await asyncio.sleep(float(sys.argv[2]))
            print("released", flush=True)

        await lock.run(sys.argv[1], op)

    asyncio.run(main())
""")


def _holder(tmp_path, key, seconds):
    script = tmp_path / "m56_holder.py"
    script.write_text(HOLDER, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script), key, str(seconds)], cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()
    assert line.strip() == "held", line + proc.stderr.read()
    return proc


async def test_a_holder_in_another_process_keeps_the_key_until_it_releases(tmp_path):
    key = key_for("two-processes")
    proc = await asyncio.to_thread(_holder, tmp_path, key, 7)  # longer than its 5 s lease: renewed
    try:
        started = time.monotonic()
        seen = []
        await asyncio.wait_for(ClaimLock(DSN, poll_seconds=0.05).run(key, lambda w: asyncio.sleep(0, result=seen.append(w))), 30)
        out, err = await asyncio.to_thread(proc.communicate, timeout=30)
    finally:
        proc.kill()
    assert out.strip() == "released", out + err
    assert proc.returncode == 0, err
    assert seen and seen[0] is not None and time.monotonic() - started >= 6, seen


async def test_a_dead_holders_lease_lapses_and_the_key_is_taken_again(tmp_path):
    key = key_for("dead-holder")
    proc = await asyncio.to_thread(_holder, tmp_path, key, 3600)
    dead = lease_row(key)
    proc.kill()
    await asyncio.to_thread(proc.wait, 30)
    started = time.monotonic()
    taken = {}

    async def op(waited):
        taken["row"], taken["waited"] = lease_row(key), waited

    await asyncio.wait_for(ClaimLock(DSN, poll_seconds=0.1).run(key, op), 30)
    assert dead is not None and taken["row"] is not None and taken["row"][0] != dead[0]
    assert taken["waited"] is not None and time.monotonic() - started <= 8, taken


# =================================================================================================
# Never held past the operation's bound
# =================================================================================================


async def test_a_lease_is_never_renewed_past_its_operations_bound_and_lapses_there():
    """A holder that ignores its bound (a stalled release, a stalled process) keeps the key no longer
    than the bound: the renewer never sets expires_at past it (DECISION-031b830c)."""
    lock, key = ClaimLock(DSN, lease_seconds=5), key_for("bound")
    inside, release, seen = asyncio.Event(), asyncio.Event(), []

    async def hold(waited):
        inside.set()
        await release.wait()

    with claimlock.within(3):
        bound = time.monotonic() + 3
        task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    first = lease_row(key)
    while time.monotonic() < bound + 1.5:  # past the bound, and past a renewal (every 5/3 s)
        row = lease_row(key)
        if row is not None:
            seen.append((row[1] - row[2]).total_seconds() - (bound - time.monotonic()))
        await asyncio.sleep(0.25)
    other = await asyncio.wait_for(ClaimLock(DSN).run(key, lambda w: asyncio.sleep(0, result="taken")), 5)
    release.set()
    await task
    assert first is not None and (first[1] - first[2]).total_seconds() <= 3.2, first
    assert seen and max(seen) <= 0.3, seen  # expires_at never past the bound (with clock skew)
    assert other == "taken"


async def test_an_operation_with_no_bound_is_renewed_while_it_runs():
    lock, key = ClaimLock(DSN, lease_seconds=5), key_for("unbounded")
    inside, release = asyncio.Event(), asyncio.Event()

    async def hold(waited):
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    await asyncio.sleep(7)
    row = lease_row(key)
    release.set()
    await task
    assert row is not None and row[1] > row[2], "the lease lapsed while its operation ran"


async def test_a_claim_lease_held_when_its_renewer_is_closed_is_renewed_until_released():
    """Runner.aclose() closes its renewer, which renews on until nothing it holds lives (M55 S2):
    a claim lease still held is renewed too."""
    lock, key = ClaimLock(DSN, lease_seconds=5), key_for("closed")
    inside, release = asyncio.Event(), asyncio.Event()

    async def hold(waited):
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    lock._lease_renewer().close()
    await asyncio.sleep(7)
    row = lease_row(key)
    release.set()
    await task
    assert row is not None and row[1] > row[2], "the lease lapsed once its renewer was closed"


@pytest.mark.parametrize("retaken", [False, True], ids=["lapsed", "retaken"])
async def test_the_renewer_never_renews_a_lease_its_holder_lost(retaken):
    lock, key = ClaimLock(DSN, lease_seconds=5), key_for("lost")
    inside, release = asyncio.Event(), asyncio.Event()

    async def hold(waited):
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(key, hold))
    await inside.wait()
    if retaken:
        query("UPDATE claim_leases SET holder = %s, expires_at = now() + interval '3 seconds' WHERE lock_key = %s",
              (str(uuid.uuid4()), key))
    else:
        lapse(key)
    before = lease_row(key)
    await asyncio.sleep(2.5)  # past a renewal, every 5/3 s
    after = lease_row(key)
    release.set()
    await task
    assert before is not None and after is not None and after[:2] == before[:2], (before, after)


async def test_a_taker_waits_for_a_write_in_progress_under_the_lease():
    """FR-195: a write's check reads the lease FOR SHARE, so a taker of a key whose lease lapsed
    mid-write waits for that write to commit."""
    from agentsdk.postgres import _check_claim_lease

    key = key_for("for-share")
    holder, _ = await asyncio.to_thread(claimlock._take, DSN, key, 30, time.monotonic() + 1.0)  # lapses in 1 s

    def write():
        with psycopg.connect(DSN) as conn:
            with conn.transaction():
                _check_claim_lease(conn, (key, holder))
                time.sleep(2)

    started = time.monotonic()
    writer = asyncio.create_task(asyncio.to_thread(write))
    await asyncio.sleep(1.3)
    taken = await asyncio.to_thread(claimlock._take, DSN, key, 30, None)
    took = time.monotonic() - started
    await writer
    assert taken is not None and taken[0] != holder
    assert took >= 1.9, f"the key was taken {took:.2f} s in, during the write"


def test_a_runners_claim_lock_shares_the_runners_one_renewer():
    """P6-D14: one renewer thread per Runner, its claim leases' too (DECISION-031b830c)."""
    from types import SimpleNamespace

    runner = runner_for("postgres", SimpleNamespace(port=1))
    assert runner._claim_lock._lease_renewer() is runner._lease_renewer()


def test_within_keeps_the_nearer_bound_and_a_tool_with_none_inherits_it():
    assert claimlock.deadline() is None
    with claimlock.within(None):
        assert claimlock.deadline() is None
    with claimlock.within(10):
        outer = claimlock.deadline()
        assert outer is not None and 9 < outer - time.monotonic() <= 10
        with claimlock.within(100):
            assert claimlock.deadline() == outer
        with claimlock.within(None):
            assert claimlock.deadline() == outer
        with claimlock.within(1):
            assert claimlock.deadline() < outer
        assert claimlock.deadline() == outer
    assert claimlock.deadline() is None


async def test_the_executor_hands_a_tools_timeout_down_as_its_deadline():
    from agentsdk.executor import ToolExecutor
    from agentsdk.permissions import AllowlistPermissionChecker
    from agentsdk.primitives import ToolCall
    from agentsdk.tools import Tool, ToolRegistry, ToolSpec

    seen = {}

    async def probe():
        seen["deadline"], seen["at"] = claimlock.deadline(), time.monotonic()
        return "ok"

    registry = ToolRegistry()
    for name, timeout in (("bounded", 7.0), ("unbounded", None)):
        registry.register(Tool(spec=ToolSpec(name=name, description="probe", timeout_seconds=timeout,
                                             input_schema={"type": "object", "properties": {}}), fn=probe))
    executor = ToolExecutor(registry=registry, permission_checker=AllowlistPermissionChecker({"bounded", "unbounded"}))
    await executor.execute(ToolCall(id="c1", name="bounded", arguments={}))
    assert seen["deadline"] is not None and 6 < seen["deadline"] - seen["at"] <= 7, seen
    await executor.execute(ToolCall(id="c2", name="unbounded", arguments={}))
    assert seen["deadline"] is None


# =================================================================================================
# A stale holder's write is refused ClaimLeaseLost, keeps nothing, and counts as an attempt
# =================================================================================================


def _contribution(run_id=None):
    from agentsdk.ledger import NewContribution
    from agentsdk.primitives import ContentProvenance

    return NewContribution(run_id=run_id or str(uuid.uuid4()), node_id=None, agent_id="m56", supporting=(),
                           contradicting=(), confidence=None, provenance=ContentProvenance.from_model(), why=None)


@pytest.mark.parametrize("retaken", [False, True], ids=["lapsed", "retaken"])
async def test_a_stale_holders_claim_write_is_refused_and_keeps_nothing(retaken):
    lock, ledger = ClaimLock(DSN), str(uuid.uuid4())
    key = lock_key("claim", "SYN-m56", PROJECT, ledger, "k")
    KEYS.append(key)
    store, outcome = PostgresLedgerStore(DSN), {}

    async def op(waited):
        lease = claimlock.held()
        lapse(key, retaken=retaken)
        await asyncio.to_thread(store.record, tenant_id="SYN-m56", project_id=PROJECT, ledger_run_id=ledger,
                                statement="The Rhine reaches the North Sea.", contribution=_contribution(),
                                lease=lease)

    with pytest.raises(agentsdk.ClaimLeaseLost) as raised:
        await lock.run(key, op)
    assert raised.value.key == key
    assert query("SELECT count(*) FROM claims WHERE ledger_run_id = %s", (ledger,)) == [(0,)]


@pytest.mark.parametrize("retaken", [False, True], ids=["lapsed", "retaken"])
async def test_a_stale_holders_source_version_write_is_refused(retaken):
    from agentsdk.evidence import CacheScope, EvidenceSourceVersion
    from agentsdk.primitives import ContentProvenance

    lock, key, store = ClaimLock(DSN), key_for("version"), PostgresEvidenceStore(DSN)
    vid = str(uuid.uuid4())
    version = EvidenceSourceVersion(
        source_version_id=vid, canonical_uri="https://m56.test/v", final_uri="https://m56.test/v",
        retrieval_time=datetime.now(timezone.utc),
        content_hash="0" * 64, artifact_id=str(uuid.uuid4()), media_type="text/plain",
        cache_scope=CacheScope.PROJECT, auth_scope_hash=None, prior_version=None,
        provenance=ContentProvenance.from_model(), tenant_id="SYN-m56", project_id=PROJECT, source_run=str(uuid.uuid4()))

    async def op(waited):
        lease = claimlock.held()
        lapse(key, retaken=retaken)
        await asyncio.to_thread(store.record, version, ledger_run_id=str(uuid.uuid4()), lease=lease)

    with pytest.raises(agentsdk.ClaimLeaseLost):
        await lock.run(key, op)
    assert query("SELECT count(*) FROM source_versions WHERE source_version_id = %s", (vid,)) == [(0,)]


async def test_a_holder_whose_lease_is_live_writes_as_before():
    async with Slow() as pages:  # a real run for the ledger; test_claim_lock's fixture removes it
        ledger = (await runner_for("postgres", pages).run(AGENT, json.dumps([]), config())).run_id
    lock, key = ClaimLock(DSN), lock_key("claim", TENANT, PROJECT, ledger, "k")
    KEYS.append(key)
    store = PostgresLedgerStore(DSN)

    async def op(waited):
        return await asyncio.to_thread(store.record, tenant_id=TENANT, project_id=PROJECT, ledger_run_id=ledger,
                                       statement="The Rhine reaches the North Sea.",
                                       contribution=_contribution(ledger), lease=claimlock.held())

    claim, made, new = await lock.run(key, op)
    assert new is True and made.run_id == ledger
    assert query("SELECT count(*) FROM claims WHERE ledger_run_id = %s", (ledger,)) == [(1,)]


async def test_a_refused_write_counts_as_one_of_the_keys_attempts_like_any_failure():
    class NoDelay:
        async def __call__(self, seconds):
            return None

    async def calls_until_failed(key, failure):
        lock, calls = ClaimLock(DSN, sleep=NoDelay(), random_fraction=lambda: 0.0), []

        async def op(waited):
            calls.append(1)
            await asyncio.sleep(0.05)
            await failure(key)

        outcomes = await asyncio.gather(*(lock.run(key, op) for _ in range(6)), return_exceptions=True)
        return len(calls), outcomes

    async def lease_lost(key):
        lapse(key)
        await asyncio.to_thread(PostgresLedgerStore(DSN).record, tenant_id="SYN-m56", project_id=PROJECT,
                                ledger_run_id=str(uuid.uuid4()), statement="The Rhine is long.",
                                contribution=_contribution(), lease=claimlock.held())

    async def plain(key):
        raise RuntimeError("an ordinary failure")

    lost, lost_outcomes = await calls_until_failed(key_for("attempts-lost"), lease_lost)
    plain_calls, _ = await calls_until_failed(key_for("attempts-plain"), plain)
    assert lost == plain_calls
    assert isinstance(lost_outcomes[0], agentsdk.ClaimLeaseLost)
    assert all(isinstance(o, KeyFailed) for o in lost_outcomes[-2:]), lost_outcomes
    assert isinstance(lost_outcomes[-1].__cause__, agentsdk.ClaimLeaseLost)


# =================================================================================================
# Through the tools: the token reaches the store calls the claim-lock makes
# =================================================================================================


async def test_a_record_claim_whose_lease_lapsed_fails_its_call_and_records_no_claim(monkeypatch):
    seen = []
    real = PostgresLedgerStore.record

    def lapsing(self, **kwargs):
        seen.append(kwargs.get("lease"))
        if kwargs.get("lease"):
            KEYS.append(kwargs["lease"][0])
            lapse(kwargs["lease"][0])
        return real(self, **kwargs)

    monkeypatch.setattr(PostgresLedgerStore, "record", lapsing)
    async with Slow() as pages:
        runner = runner_for("postgres", pages)
        top = await runner.run(AGENT, json.dumps([]), config())
        result = await runner.run(AGENT, json.dumps([[["record_claim", {"statement": "The Rhine is long."}]]]),
                                  config(ledger_run_id=top.run_id))
    called = [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED]
    assert len(seen) == 1 and seen[0] is not None, "the claim-lock's token never reached the store call"
    assert called and called[0]["is_error"] is True, called
    assert query("SELECT count(*) FROM claims WHERE ledger_run_id = %s", (top.run_id,)) == [(0,)]


async def test_a_fetch_whose_lease_lapsed_keeps_neither_its_version_nor_its_artifact(monkeypatch):
    seen = []
    real = PostgresEvidenceStore.record

    def lapsing(self, version, **kwargs):
        seen.append(kwargs.get("lease"))
        if kwargs.get("lease"):
            KEYS.append(kwargs["lease"][0])
            lapse(kwargs["lease"][0])
        return real(self, version, **kwargs)

    monkeypatch.setattr(PostgresEvidenceStore, "record", lapsing)
    async with Slow(seconds=0) as pages:
        result = await runner_for("postgres", pages).run(AGENT, json.dumps([[["fetch_url", {"url": URL}]]]), config())
    called = [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED]
    assert len(seen) == 1 and seen[0] is not None, "the claim-lock's token never reached the store call"
    assert called and called[0]["is_error"] is True, called
    assert query("SELECT count(*) FROM source_versions WHERE source_run = %s", (result.run_id,)) == [(0,)]
    assert query("SELECT count(*) FROM artifacts WHERE source_run = %s", (result.run_id,)) == [(0,)]


# =================================================================================================
# NFR-58, NFR-59
# =================================================================================================


async def test_a_lease_never_crosses_tenancy():
    """NFR-58: a key carries its tenancy (FR-95), so a lease held in one tenant never makes a call
    in another wait, and its row names only its own tenant."""
    lock = ClaimLock(DSN)
    mine = lock_key("fetch", "SYN-m56", PROJECT, "", "PROJECT", "https://m56.test/shared", "", "")
    theirs = lock_key("fetch", "SYN-m56-other", PROJECT, "", "PROJECT", "https://m56.test/shared", "", "")
    KEYS.extend([mine, theirs])
    inside, release = asyncio.Event(), asyncio.Event()

    async def hold(waited):
        inside.set()
        await release.wait()

    task = asyncio.create_task(lock.run(mine, hold))
    await inside.wait()
    waited = await asyncio.wait_for(ClaimLock(DSN).run(theirs, lambda w: asyncio.sleep(0, result=w)), 5)
    rows = query("SELECT lock_key FROM claim_leases WHERE lock_key = ANY(%s)", ([mine, theirs],))
    release.set()
    await task
    assert waited is None
    assert rows == [(mine,)]


# =================================================================================================
# The pre-review's findings, repaired at M56 (DECISION-66f9b517)
# =================================================================================================


async def test_f1_a_write_holding_one_keys_lease_delays_no_other_keys_renewal():
    """F1: the renewer's claims statement skips a row a write holds FOR SHARE rather than waiting
    on it until its statement times out, which left every other lease of the Runner unrenewed."""
    from agentsdk.postgres import _check_claim_lease

    lock = ClaimLock(DSN, lease_seconds=5)
    stalled, other = key_for("f1-stalled"), key_for("f1-other")
    inside, release, leases = {k: asyncio.Event() for k in (stalled, other)}, asyncio.Event(), {}

    def holding(key):
        async def hold(waited):
            leases[key] = claimlock.held()
            inside[key].set()
            await release.wait()
        return hold

    tasks = [asyncio.create_task(lock.run(k, holding(k))) for k in (stalled, other)]
    for event in inside.values():
        await event.wait()
    locked = threading.Event()

    def write():  # a write under `stalled` in progress for 5 s
        with psycopg.connect(DSN) as conn:
            with conn.transaction():
                _check_claim_lease(conn, leases[stalled])
                locked.set()
                time.sleep(5)

    writer = asyncio.create_task(asyncio.to_thread(write))
    await asyncio.to_thread(locked.wait, 10)
    await asyncio.sleep(4.5)  # past two renewals, every 5/3 s
    row = lease_row(other)
    release.set()
    await asyncio.gather(*tasks)
    await writer
    left = (row[1] - row[2]).total_seconds()
    assert left > 2, f"the other key's lease had {left:.2f} s left: it was not renewed while the write ran"


def test_f1_a_failing_claim_renewal_never_costs_a_run_its_renewal():
    import threading
    from types import SimpleNamespace

    from agentsdk.leases import LeaseRenewer

    class Runs:
        def __init__(self):
            self.renewed = threading.Event()

        def lease_connection(self, lease_seconds):
            return SimpleNamespace(close=lambda: None)

        def renew(self, held, lease_seconds, *, conn=None):
            self.renewed.set()
            return {run_id for run_id, _ in held}

        def owners(self, run_ids, *, conn=None):
            return {}

        def renew_claims(self, held, lease_seconds, *, conn=None):
            raise RuntimeError("the claims statement timed out")

    class Control:
        def lose(self, owner):
            pass

    runs, control = Runs(), Control()
    renewer = LeaseRenewer(runs, 5)
    renewer.hold_claim("k", str(uuid.uuid4()), None)
    renewer.hold("run", "owner", control.lose)
    try:
        assert runs.renewed.wait(4), "the run was not renewed while its claims' renewal failed"
    finally:
        renewer.stop()


async def test_f2_queueing_for_a_connection_never_extends_a_leases_bound(monkeypatch):
    from agentsdk import postgres

    small = DSN + ("&" if "?" in DSN else "?") + "application_name=m56_f2"
    monkeypatch.setattr(postgres, "POOL_MAX_SIZE", 1)
    lock, key = ClaimLock(small), key_for("f2")
    busy = threading.Event()

    def hog():  # the pool's one connection, busy for 2 s when the key is taken
        with postgres._checkout(small) as conn:
            conn.execute("SELECT 1")
            busy.set()
            time.sleep(2)

    inside, release = asyncio.Event(), asyncio.Event()

    async def hold(waited):
        inside.set()
        await release.wait()

    try:
        hogger = asyncio.create_task(asyncio.to_thread(hog))
        await asyncio.to_thread(busy.wait, 10)
        with claimlock.within(3):
            bound = time.monotonic() + 3
            task = asyncio.create_task(lock.run(key, hold))
        await asyncio.wait_for(inside.wait(), 10)
        row = lease_row(key)
        past = (row[1] - row[2]).total_seconds() - (bound - time.monotonic())
        release.set()
        await task
        await hogger
    finally:
        pool = postgres._POOLS.pop(small, None)
        if pool is not None:
            pool.close()
    assert past <= 0.3, f"the lease ran {past:.2f} s past its bound"


async def test_f3_a_poll_of_a_live_lease_never_waits_on_a_write_in_progress():
    from agentsdk.postgres import _check_claim_lease

    key = key_for("f3")
    holder, _ = await asyncio.to_thread(claimlock._take, DSN, key, 30, None)
    locked = threading.Event()

    def write():  # a write under the key in progress for 3 s
        with psycopg.connect(DSN) as conn:
            with conn.transaction():
                _check_claim_lease(conn, (key, holder))
                locked.set()
                time.sleep(3)

    writer = asyncio.create_task(asyncio.to_thread(write))
    await asyncio.to_thread(locked.wait, 10)
    started = time.monotonic()
    taken = await asyncio.to_thread(claimlock._take, DSN, key, 30, None)
    took = time.monotonic() - started
    await writer
    await asyncio.to_thread(claimlock._release, DSN, key, holder)
    assert taken is None
    assert took < 1.0, f"the poll waited {took:.2f} s on the write"


async def test_n1_a_failure_after_the_take_still_releases_the_lease():
    def broken():
        raise RuntimeError("no renewer")

    lock, key = ClaimLock(DSN, renewer=broken), key_for("n1")
    with pytest.raises(RuntimeError):
        await lock.run(key, lambda w: asyncio.sleep(0))
    assert lease_row(key) is None


async def test_n2_a_run_started_inside_a_lease_and_a_bound_inherits_neither():
    from agentsdk import AgentSpec, Runner
    from agentsdk.tools import Tool, ToolSpec

    from test_claim_lock import Scripted

    seen = {}

    async def probe():
        seen["deadline"], seen["held"] = claimlock.deadline(), claimlock.held()
        return "ok"

    tool = Tool(spec=ToolSpec(name="probe", description="probe", timeout_seconds=None,
                              input_schema={"type": "object", "properties": {}}), fn=probe)
    runner = Runner({"m": Scripted()}, tools=[tool])
    spec = AgentSpec(id="prober", instructions="probe", tool_profile=("probe",))
    with claimlock.within(30):
        token = claimlock._HELD.set(("a key", "a holder"))
        try:
            handle = await runner.start(spec, json.dumps([[["probe", {}]]]), config())
        finally:
            claimlock._HELD.reset(token)
    await handle.result()
    assert seen == {"deadline": None, "held": None}, seen


# =================================================================================================
# Round 1's findings (DECISION-01b88fa4)
# =================================================================================================


def _lapsed_and_written(key: str, seconds: float) -> threading.Thread:
    """The key's lease, lapsed, read FOR SHARE by a write that commits `seconds` later; returns
    once the write holds it, so a take of the key waits for that write."""
    query("INSERT INTO claim_leases VALUES (%s, %s, now() - interval '1 second')", (key, str(uuid.uuid4())))
    locked = threading.Event()

    def write():
        with psycopg.connect(DSN) as conn:
            with conn.transaction():
                conn.execute("SELECT 1 FROM claim_leases WHERE lock_key = %s FOR SHARE", (key,))
                locked.set()
                time.sleep(seconds)

    writer = threading.Thread(target=write)
    writer.start()
    assert locked.wait(10)
    return writer


async def test_r1_f1_a_take_that_waited_for_a_write_is_given_its_whole_lease():
    """M56 r1 F-1: the lease was stamped by now(), the transaction's start, so a take that waited
    2 s behind a write got 3 s of its 5, and one that waited past its lease was born lapsed."""
    key = key_for("r1-f1")
    writer = await asyncio.to_thread(_lapsed_and_written, key, 2.0)
    started = time.monotonic()
    taken = await asyncio.to_thread(claimlock._take, DSN, key, 5, None)
    waited = time.monotonic() - started
    await asyncio.to_thread(writer.join)
    holder, expires_at, now = lease_row(key)
    assert waited >= 1.5, f"the take did not wait for the write ({waited:.2f} s): nothing was tested"
    assert taken is not None and str(holder) == taken[0]
    assert (expires_at - now).total_seconds() >= 4.5, (expires_at - now)


async def test_r1_f2_a_take_whose_bound_has_passed_takes_nothing():
    key = key_for("r1-f2-passed")
    assert await asyncio.to_thread(claimlock._take, DSN, key, 30, time.monotonic() - 0.01) is None
    assert lease_row(key) is None


async def test_r1_f2_a_take_whose_bound_passes_while_it_waits_frees_the_key():
    key = key_for("r1-f2-waited")
    writer = await asyncio.to_thread(_lapsed_and_written, key, 1.5)
    taken = await asyncio.to_thread(claimlock._take, DSN, key, 30, time.monotonic() + 0.5)
    await asyncio.to_thread(writer.join)
    assert taken is None and lease_row(key) is None


async def test_r1_f3_a_standalone_locks_renewer_thread_ends_once_the_lock_is_collected():
    """M56 r1 F-3: deleting `weakref.finalize(self, own.stop)` survived every test."""
    import gc
    import weakref

    lock, key, seen = ClaimLock(DSN, lease_seconds=5), key_for("r1-f3"), {}

    async def hold(waited):
        seen["thread"] = lock._lease_renewer()._thread

    await lock.run(key, hold)
    thread, gone = seen.pop("thread"), weakref.ref(lock)
    assert thread is not None and thread.is_alive(), "no renewer thread ran the hold: nothing was tested"
    del lock, hold
    gc.collect()
    assert gone() is None, "the lock was not collected"
    await asyncio.to_thread(thread.join, 5)
    assert not thread.is_alive(), "the collected lock's renewer thread still runs"


async def test_r1_f8_each_write_under_a_key_carries_that_keys_own_lease(monkeypatch):
    """M56 r1 F-8: the check guards the holder's token, so a write must carry the lease of the key
    it is made under: for a fetch and a claim, the lease's key is the key the lock ran."""
    ran, written = [], []
    real_run, real_claim, real_version = ClaimLock.run, PostgresLedgerStore.record, PostgresEvidenceStore.record

    async def run(self, key, op):
        ran.append(key)
        KEYS.append(key)
        return await real_run(self, key, op)

    def claim(self, **kwargs):
        written.append(("claim", kwargs.get("lease")))
        return real_claim(self, **kwargs)

    def version(self, v, **kwargs):
        written.append(("fetch", kwargs.get("lease")))
        return real_version(self, v, **kwargs)

    monkeypatch.setattr(ClaimLock, "run", run)
    monkeypatch.setattr(PostgresLedgerStore, "record", claim)
    monkeypatch.setattr(PostgresEvidenceStore, "record", version)
    async with Slow(seconds=0) as pages:
        runner = runner_for("postgres", pages)
        top = await runner.run(AGENT, json.dumps([]), config())
        await runner.run(AGENT, json.dumps([[["fetch_url", {"url": URL}]],
                                            [["record_claim", {"statement": "The Rhine is long."}]]]),
                         config(ledger_run_id=top.run_id))
    kinds = sorted(kind for kind, _ in written)
    assert kinds == ["claim", "fetch"] and all(lease is not None for _, lease in written), written
    for kind, (key, _) in written:
        assert key in ran and json.loads(key)[0] == kind, (kind, key, ran)


def test_claim_leases_add_no_runtime_dependency():
    """NFR-59: leases, the renewer and holder tokens use PostgreSQL and the standard library."""
    import tomllib

    declared = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    assert sorted(declared) == ["httpx==0.28.1", "jsonschema==4.26.0", "psycopg[binary]==3.3.5",
                                "psycopg_pool==3.2.6", "python-dotenv==1.2.3"]
    source = (REPO / "agentsdk" / "claimlock.py").read_text(encoding="utf-8")
    assert "pg_try_advisory_lock" not in source and "pg_advisory_unlock" not in source
