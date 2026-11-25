"""M58 gate: Phase 6 increment 1's exit signal (FR-201, AC-116, NFR-55 to NFR-58).

Example 48 is the exit signal: general agents of two tenancies in several processes on one Postgres
store, started shuffled with random delays, their processes stopped at random points -- paused,
running an approved command, holding a claim lease, running a child, closed by aclose(), or their
owner replaced -- and resumed by racing resumer processes. The gates hold it on `FakeProvider`; a
model that does nothing passes no check (DECISION-a7d6a1f5). Each check fails without its subject
(AC-116): `tests/durable_removals.py` takes each away in turn, in this process and in every process
the example starts, and the check that names it fails.

Each clause of the checks also fails its check alone (DECISION-ed7b1128): one run's witness is
recorded -- the processes' lines, the page server, every store read the checks made -- and replayed
with that clause's subject broken.

Tests marked `docker` run before review with `pytest -m docker`: example 48 ten times on
`DockerProvider`; the reaping exemption, which only a workspace that outlives its process shows; and
the started record, whose call run again shows as run twice only where the workspace is reattached.
Every row and Docker object a run writes is removed by its own tenancies.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import uuid
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from agentsdk.config import normalise_database_url

sys.path.insert(0, str(Path(__file__).resolve().parent))
import durable_removals as removals  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
PREFIX = "SYN-m58-"
TENANTS: list[str] = []


def _example(name: str):
    module_name = "example_" + name.removesuffix(".py")
    spec = importlib.util.spec_from_file_location(module_name, REPO / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


EX48 = _example("48_durable_contention.py")


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    """The example removes its own tenancies when it ends; this removes them when it did not."""
    TENANTS.clear()
    yield
    owners = [*TENANTS, *(t + "-other" for t in TENANTS)]
    if owners and subprocess.run(["docker", "version"], capture_output=True).returncode == 0:
        EX48._remove(DSN, owners, True)
    elif owners:
        EX48._remove(DSN, owners, False)


def tenancy() -> str:
    tenant = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    TENANTS.append(tenant)
    return tenant


async def example_48(*, docker: bool = False, seed: int = 48, python=(sys.executable,), quote: bool = False):
    """Example 48's checks as {label: (passed, why)}."""
    checks = await EX48.postgres(DSN, docker, seed=seed, python=python, tenant=tenancy(), quiet=True, quote=quote)
    return {label: (passed, why) for label, passed, why in checks}


def failed(checks: dict) -> str:
    """The checks that did not pass, each in full: a string, so pytest does not shorten it."""
    return "\n".join(f"{label} -> {passed}: {why}" for label, (passed, why) in checks.items() if passed is not True)


EVERY = set(EX48.CHECKS)


# =================================================================================================
# FR-201 on FakeProvider
# =================================================================================================


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_example_48_holds_every_check_whatever_the_start_order(seed):
    checks = await example_48(seed=seed)
    assert set(checks) == EVERY and not failed(checks), failed(checks)


async def test_example_48_holds_under_a_model_that_quotes_earlier_results():
    """DECISION-a00773b0: every parent that reaches its last turn also writes its paused turn's results,
    verbatim -- its notes, its command's outcome, its page, its child's answer -- into a later call,
    in its own process, and every check still holds."""
    checks = await example_48(seed=7, quote=True)
    assert set(checks) == EVERY and not failed(checks), failed(checks)
    # Its subject: the results were quoted, by each process's own account.
    quoted = [line for line in EX48.LAST["lines"] if line.startswith("QUOTED ")]
    assert len(quoted) >= 6 and all(int(line.split()[2]) > 0 for line in quoted), quoted


# =================================================================================================
# AC-116: each check fails without its subject
# =================================================================================================


AC_116 = ("the lease check on resume", "the claim", "the renewer", "the owner condition on writes",
          "the lease check before a call's step 6", "the started record", "the atomic pause write",
          "the holder check on claim writes", "the claim lease's renewal", "the paused turn's record",
          "the outcome-unknown rule", "the spec and configuration comparison", "the WorkspaceLost rule",
          "the orphans' cancellation", "expiry by the database's clock", "aclose()'s detach",
          "aclose()'s write suppression", "the renewer dropping a detached run", "aclose()'s workspace exemption",
          "the reaping exemption", "the tenancy predicate on listing and resuming",
          "the spend carried into the rebuilt budget")


def test_the_removals_are_ac_116s_subjects_each_once():
    assert tuple(removals.REMOVALS) == AC_116


def test_every_removal_still_matches_the_code_it_removes(monkeypatch):
    """A removal whose text the code no longer holds would test nothing: each applies, exactly."""
    for subject in removals.REMOVALS:
        with monkeypatch.context() as patched:
            removals.apply(patched, subject)


@pytest.mark.parametrize("subject", [s for s in AC_116 if s not in removals.DOCKER_ONLY])
async def test_without_its_subject_the_check_that_names_it_fails(monkeypatch, subject):
    guarded = EX48.CHECKS[removals.REMOVALS[subject][0]]
    removals.apply(monkeypatch, subject)
    checks = await example_48(seed=7, python=removals.launcher(subject))
    passed, why = checks[guarded]
    assert passed is False, f"{subject}: {guarded} -> {passed} ({why})"
    if subject in removals.CLAUSES:  # removed with its cover: the clause that is the subject's own
        assert re.search(removals.CLAUSES[subject], why), why


@pytest.mark.parametrize("subject", sorted(removals.COVERED))
async def test_without_only_its_cover_the_subjects_own_clause_still_holds(monkeypatch, subject):
    """DECISION-31fda5a4, the control: with only the cover taken away, the subject alone keeps the
    clause its removal fails, so that failure is the subject's and not the cover's."""
    guarded = EX48.CHECKS[removals.REMOVALS[subject][0]]
    removals.apply(monkeypatch, subject, cover_only=True)
    checks = await example_48(seed=7, python=removals.launcher(subject, cover_only=True))
    passed, why = checks[guarded]
    # Not True: a cover is itself a safeguard, and its removal may fail another clause of the same check
    # (the step-6 cover's, the replaced run's writes). Exercised, and never on the subject's own clause.
    assert passed is not None, f"not exercised: {why}"
    assert not re.search(removals.CLAUSES[subject], why or ""), why


async def test_example_48_passes_nothing_when_no_model_acts(monkeypatch):
    """A subject that never happened fails its check (DECISION-a7d6a1f5): a model that declines makes no
    call, so nothing pauses, nothing is stopped or resumed, and no check passes."""
    removals.apply(monkeypatch, removals.DECLINES)
    checks = await example_48(seed=5, python=removals.launcher(removals.DECLINES))
    assert set(checks) == EVERY
    assert not [label for label, (passed, _) in checks.items() if passed is True], checks


# =================================================================================================
# On Docker, before review
# =================================================================================================


@pytest.mark.docker
@pytest.mark.parametrize("run", range(10))
async def test_on_docker_example_48_holds_every_check(run):
    checks = await example_48(docker=True, seed=480 + run)
    assert set(checks) == EVERY and not failed(checks), failed(checks) + "\n" + "\n".join(EX48.LAST["lines"])


# Each with the clause that is its own: the reaping exemption only a workspace outliving its process
# shows; the started record where a resumed run's workspace is reattached, so a call run again shows
# as run twice (DECISION-ed7b1128).
ON_DOCKER = {"the reaping exemption": r"paused run \S+'s workspace was reaped",
             "the started record": r"its command ran [2-9] times"}


@pytest.mark.docker
@pytest.mark.parametrize("subject", sorted(ON_DOCKER))
async def test_on_docker_without_its_subject_the_check_that_names_it_fails(monkeypatch, subject):
    guarded = EX48.CHECKS[removals.REMOVALS[subject][0]]
    removals.apply(monkeypatch, subject)
    checks = await example_48(docker=True, seed=7, python=removals.launcher(subject))
    passed, why = checks[guarded]
    assert passed is False, f"{subject}: {guarded} -> {passed} ({why})"
    assert re.search(ON_DOCKER[subject], why), why  # the subject's own clause


# =================================================================================================
# Each clause of the checks on a recorded witness (DECISION-ed7b1128)
# =================================================================================================


class Witness:
    """What example 48's checks read in one run: the processes' lines, the page server, what the
    example watched, and every store read with its rows. Replayed with one clause's subject broken."""

    def __init__(self, owners, resumers, pages, watch, stale, reads):
        self.owners, self.resumers, self.pages, self.watch, self.stale = owners, resumers, pages, watch, stale
        self.reads, self.extra, self.missed = reads, [], []

    def owner(self, kind):
        return next(p for p in self.owners if p.kind == kind)

    def answer(self, fragment, rows, run_id=None, *, exact=False):
        """The store answers this read with `rows` instead; it must be a read the checks made."""
        hits = [i for i, (sql, args, _) in enumerate(self.reads)
                if (sql == fragment if exact else fragment in sql) and (run_id is None or args[:1] == (run_id,))]
        assert hits, f"no recorded read of {fragment!r} for {run_id}"
        for i in hits:
            self.reads[i] = (*self.reads[i][:2], rows)

    def line(self, prefix):
        """The first resumer line with this prefix, and the resumer that said it."""
        return next((line, r) for r in self.resumers for line in r.lines if line.startswith(prefix))

    def checks(self, monkeypatch, *, docker=False, docker_runs=()):
        def rows(dsn, sql, *args):
            for recorded_sql, recorded_args, found in self.reads:
                if recorded_sql == sql and recorded_args == args:
                    return copy.deepcopy(found)
            for fragment, found in self.extra:
                if fragment in sql:
                    return found
            self.missed.append(sql)  # never a read the replay invents: the test fails on it below
            raise LookupError(sql)

        monkeypatch.setattr(EX48, "_rows", rows)
        monkeypatch.setattr(EX48, "_docker_runs", lambda tenants: set(docker_runs))
        found = EX48._checks(None, docker, self.owners, self.resumers, self.pages, self.watch, self.stale)
        assert not self.missed, self.missed
        return {label: (passed, why) for label, passed, why in found}


@pytest.fixture(scope="module")
def recorded():
    """Example 48 once on FakeProvider, what its checks read recorded as they read it."""
    tenant = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    real_checks, real_rows, kept = EX48._checks, EX48._rows, {}

    def recording(dsn, docker, owners, resumers, pages, watch, stale):
        reads = []

        def rows(dsn_, sql, *args):
            found = real_rows(dsn_, sql, *args)
            reads.append((sql, args, found))
            return found

        EX48._rows = rows
        try:
            checks = real_checks(dsn, docker, owners, resumers, pages, watch, stale)
        finally:
            EX48._rows = real_rows
        procs = [[EX48.Proc(p.role, p.tenant, p.kind, p.tag, lines=list(p.lines), run_id=p.run_id, seen=None,
                            page=p.page)
                  for p in group] for group in (owners, resumers)]
        kept["witness"] = Witness(*procs, SimpleNamespace(requests=list(pages.requests),
                                                          stamps=copy.deepcopy(pages.stamps), most=Counter(pages.most)),
                                  copy.deepcopy(watch), stale, reads)
        return checks

    # Pre-review F1: another tenancy's lapsed lease on the same page is in the store; the dead holder's
    # key the example judges must still be its own run's.
    kinds = [kind for _, kind, _ in EX48.plan(random.Random(7), ("a", "b"))]
    page = EX48.url(f"fetch{kinds.index('fetch')}")
    stray = json.dumps(["fetch", tenant + "-stray", "elsewhere", "", "project", page, "", ""], separators=(",", ":"))
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("INSERT INTO claim_leases (lock_key, holder, expires_at) VALUES (%s, %s, now() - interval '1 day')",
                     (stray, str(uuid.uuid4())))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(EX48, "_checks", recording)
        try:
            checks = asyncio.run(EX48.postgres(DSN, False, seed=7, tenant=tenant, quiet=True))
        finally:
            EX48._remove(DSN, [tenant, tenant + "-other", tenant + "-stray"], False)
    assert not [c for c in checks if c[1] is not True], [c for c in checks if c[1] is not True]
    kept["witness"].stray = stray
    return kept["witness"]


def test_the_dead_holders_key_is_its_own_runs_not_another_tenancys(recorded):
    """Pre-review F1: with another tenancy's lapsed lease on the same page in the store, the key the
    example judges is the one its fetch run's tenancy and project hold."""
    fetcher = recorded.owner("fetch")
    key = json.loads(recorded.watch["fetch"][1][0])
    assert key[:2] == ["fetch", fetcher.tenant] and key[5] == EX48.url(fetcher.tag), key
    assert recorded.watch["fetch"][1][0] != recorded.stray


def _resumed_twice(w):
    w.resumers[0].lines.append(f"RESUMED {w.owner('paused').run_id}")


def _resumed_changed(w):
    w.resumers[0].lines.append(f"RESUMED-CHANGED {w.owner('paused').run_id}")


def _done_twice(w):
    line, resumer = w.line(f"DONE {w.owner('paused').run_id} ")
    resumer.lines.append(line)


def _still_running(w):
    w.answer("SELECT status FROM runs WHERE run_id", [("running",)], w.owner("paused").run_id)


def _left_undecided(w):
    w.answer("FROM interruptions i WHERE i.run_id", [("an-interruption", "t1-1")], w.owner("paused").run_id)


def _decided_by_nobody(w):
    w.answer("interruption_decisions d JOIN interruptions", [], w.owner("paused").run_id)


def _decided_by_the_run(w):
    # Approved, but by no person: a standing decision's approval names no principal.
    w.answer("interruption_decisions d JOIN interruptions", [(None, "approve")], w.owner("paused").run_id)


def _one_pause_rejected(w):
    w.answer("interruption_decisions d JOIN interruptions", [("resumer0", "approve"), ("resumer0", "reject")],
             w.owner("paused").run_id)


def _one_pause_expired(w):
    w.answer("interruption_decisions d JOIN interruptions", [("resumer0", "approve"), (None, "reject")],
             w.owner("paused").run_id)


def _runaway_failed_otherwise(w):
    _done_line(w, EX48.RUNAWAY, lambda f: f.__setitem__(4, "ProviderError"))


def _runaway_budget_begun_again(w):
    # A budget begun again at the resume: the runaway spends its pre-pause calls' worth past the ceiling.
    w.answer("r.run_id = %s OR r.parent_run_id", [(EX48.CEILING + 2 * EX48.call_cost(),)], w.owner(EX48.RUNAWAY).run_id)


def _waiter_took_an_early_result(w):
    _fetched_early(w)
    w.answer("payload->'wait'", [({"seconds": 1.0, "took_result": True},)], w.watch["waiter"][0])


def _drive_failed(w):
    w.watch["drive_errors"] = ["drive: it failed"]


def _not_detached(w):
    closed = w.owner("closed")
    closed.lines = [line for line in closed.lines if not line.startswith("DETACHED ")]


def _no_changed_configuration(w):
    for proc in (*w.owners, *w.resumers):
        proc.lines = [line for line in proc.lines if not line.startswith(("MISMATCH ", "RESUMED-CHANGED "))]


def _ran_twice(w):
    command = w.owner("command")
    command.lines.append(f"RAN {command.tag}")


def _two_children(w):
    w.answer("SELECT count(*) FROM runs WHERE parent_run_id", [(2,)], w.owner("child").run_id)


def _no_outcome_unknown(w):
    w.answer("event_type = 'ToolOutcomeUnknown'", [(0,)], w.owner("command").run_id)


def _no_child(w):
    w.watch["child"] = None


def _killed_before_its_command(w):
    command = w.owner("command")
    command.lines = [line for line in command.lines if not line.startswith("RAN ")]


def _read_twice(w):
    w.answer("event_type = 'ToolCalled'", [(2,)], w.owner("paused").run_id)


def _no_paused(w):
    w.owner("paused").kind = "gone"


def _live_taken(w):
    w.resumers[0].lines.append(f"RESUMED {w.owner('live').run_id}")


def _live_owner_changed(w):
    w.answer("SELECT owner, status FROM runs WHERE run_id", [("another owner", "completed")], w.owner("live").run_id)


def _replaced_fetched(w):
    w.pages.requests.append((w.owner("replaced").tag, 0.0))


def _replaced_not_stopped(w):
    run_id, before, after, _ = w.watch["replaced"]
    w.watch["replaced"] = (run_id, before, after, False)


def _fetched_thrice(w):
    stamps = w.pages.stamps[w.owner("fetch").tag]
    stamps.append(stamps[-1])


def _fetched_early(w):
    w.pages.stamps[w.owner("fetch").tag][1] = w.watch["fetch"][2] - timedelta(seconds=1)


def _no_fetch(w):
    w.watch["fetch"] = None


def _done_line(w, kind, change):
    """The resumer's `DONE run status tokens error` line for this kind's run, its fields changed."""
    line, resumer = w.line(f"DONE {w.owner(kind).run_id} ")
    fields = line.split()
    change(fields)
    resumer.lines[resumer.lines.index(line)] = " ".join(fields)


def _tokens_off(w):
    _done_line(w, "command", lambda f: f.__setitem__(3, str(int(f[3]) + 1)))


def _runaway_not_stopped(w):
    _done_line(w, EX48.RUNAWAY, lambda f: f.__setitem__(4, "-"))


def _runaway_never_ended(w):
    runaway = w.owner(EX48.RUNAWAY).run_id
    for resumer in w.resumers:
        resumer.lines = [line for line in resumer.lines if not line.startswith(f"DONE {runaway} ")]


def _no_waiter(w):
    w.watch["waiter"] = None


def _waiter_failed(w):
    run_id, _ = w.watch["waiter"]
    w.watch["waiter"] = (run_id, "failed")


def _waiter_never_waited(w):
    w.answer("payload->'wait'", [], w.watch["waiter"][0])


def _shared_never_waited(w):
    for proc in w.owners:
        if proc.page == EX48.SHARED:
            w.answer("payload->'wait'", [], proc.run_id)


def _stale_kept(w):
    w.stale = False


def _shared_twice_at_once(w):
    w.pages.most[EX48.SHARED] = 2


def _closed_lease_ran_on(w):
    run_id, _, seq = w.watch["closed"]
    w.watch["closed"] = (run_id, EX48.LAPSED + 1.0, seq)


def _closed_wrote_after(w):
    w.answer("ORDER BY sequence_no LIMIT 1", [("WorkspaceCommandEnded",)], w.watch["closed"][0])


def _orphan_completed(w):
    w.answer("SELECT status FROM runs WHERE run_id", [("completed",)], w.watch["child"][1])


def _model_not_told(w):
    w.answer("SELECT content FROM messages WHERE run_id = %s AND role = 'user'", [], w.owner("paused").run_id)


def _live_not_done(w):
    live = w.owner("live")
    live.lines = [line for line in live.lines if not line.startswith("DONE ")]


def _recorded_rows(w, fragment, run_id):
    """The recorded rows of every read of `fragment` for this run, to change in place."""
    found = [rows for sql, args, rows in w.reads if fragment in sql and args[:1] == (run_id,)]
    assert found, f"no recorded read of {fragment!r} for {run_id}"
    return found


def _earlier(w, kind, change):
    """The paused turn's results as this kind's run stored them (its second tool message), changed."""
    for rows in _recorded_rows(w, "SELECT tool_results FROM messages", w.owner(kind).run_id):
        change(rows[1][0])


def _without(w, prefix, procs=None):
    for proc in procs if procs is not None else w.resumers:
        proc.lines = [line for line in proc.lines if not line.startswith(prefix)]


def _nothing_to_resume(w):
    # No stopped process, so no closed one either, and nothing watched of a close.
    _none_stopped(w)
    del w.watch["closed"]


def _done_failed(w):
    _done_line(w, "command", lambda f: f.__setitem__(2, "failed"))


def _closed_wrote_nothing(w):
    w.answer("ORDER BY sequence_no LIMIT 1", [], w.watch["closed"][0])


def _unknown_twice(w):
    w.answer("event_type = 'ToolOutcomeUnknown'", [(2,)], w.owner("command").run_id)


def _closed_no_unknown(w):
    w.answer("event_type = 'ToolOutcomeUnknown'", [(0,)], w.owner("closed").run_id)


def _child_no_unknown(w):
    w.answer("event_type = 'ToolOutcomeUnknown'", [(0,)], w.owner("child").run_id)


def _earlier_extra_result(w):
    _earlier(w, "command", lambda results: results.append(dict(results[-1])))


def _earlier_note_lost(w):
    _earlier(w, "command", lambda results: results[EX48.READ].__setitem__("content", "another text"))


def _earlier_note_moved(w):
    def swap(results):
        results[EX48.READ], results[EX48.COMMAND] = results[EX48.COMMAND], results[EX48.READ]
    _earlier(w, "command", swap)


def _read_never_ran(w):
    w.answer("event_type = 'ToolCalled'", [(0,)], w.owner("command").run_id)


def _lost_without_provenance(w):
    _earlier(w, "paused", lambda results: results[EX48.COMMAND].__setitem__("provenance", None))


def _live_stored_failed(w):
    live = w.owner("live")
    w.answer("SELECT owner, status FROM runs WHERE run_id", [(w.watch["live_owners"][live.run_id], "failed")],
             live.run_id)


def _waiter_waited_no_time(w):
    w.answer("payload->'wait'", [({"seconds": 0, "took_result": False},)], w.watch["waiter"][0])


def _fetched_once(w):
    stamps = w.pages.stamps[w.owner("fetch").tag]
    del stamps[1:]


def _stale_unjudged(w):
    w.stale = None


def _lapse_unknown(w):
    run_id, held, _ = w.watch["fetch"]
    w.watch["fetch"] = (run_id, held, None)


def _shared_took_nothing(w):
    for proc in w.owners:
        if proc.page == EX48.SHARED:
            w.answer("payload->'wait'", [({"seconds": 1.0, "took_result": False},)], proc.run_id)


def _never_listed(w):
    _without(w, "LISTED ", w.resumers[:1])


def _no_foreign_resume(w):
    _without(w, "FOREIGN-RESUME ")


def _no_foreign_decide(w):
    _without(w, ("FOREIGN-REFUSED ", "FOREIGN-DECIDED "))


def _resumed_elsewhere(w):
    line, resumer = w.line("ELSEWHERE-RESUME ")
    resumer.lines[resumer.lines.index(line)] = line.rsplit(" ", 1)[0] + " live lease"


def _listed_elsewhere(w):
    line, resumer = w.line("ELSEWHERE-LISTED ")
    resumer.lines[resumer.lines.index(line)] = "ELSEWHERE-LISTED " + json.dumps([w.owner("paused").run_id])


def _never_listed_elsewhere(w):
    _without(w, "ELSEWHERE-LISTED ", w.resumers[:1])


def _nothing_tried_elsewhere(w):
    _without(w, "ELSEWHERE-RESUME ")


def _no_kept_line(w):
    _without(w, "KEPT ", [w.owner("closed")])


def _nothing_ended(w):
    w.answer("status <> 'running'", [])
    # The open-rows read now asks after no ended runs: arguments the recording has no answer for.
    w.extra.append(("removed_at IS NULL", []))


def _no_live_owner(w):
    for proc in w.owners:
        if proc.kind == "live":
            proc.kind = "gone"
    w.extra.append(("SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[])", []))


def _provider_held_an_ended_run(w):
    line, resumer = w.line("SPACES ")
    resumer.lines[resumer.lines.index(line)] = "SPACES " + json.dumps([w.owner("command").run_id])


def _provider_never_listed(w):
    _without(w, "SPACES ", w.resumers[:1])


def _lives_tried(line, lives):
    return line.startswith(("REFUSED ", "RESUMED ")) and line.split()[1] in lives


def _live_never_tried(w):
    lives = w.watch["live_owners"]
    for resumer in w.resumers:
        resumer.lines = [line for line in resumer.lines if not _lives_tried(line, lives)]


def _live_refused_otherwise(w):
    # Tried, but refused for some reason other than the live lease.
    lives = w.watch["live_owners"]
    for resumer in w.resumers:
        resumer.lines = [line.rsplit(" live lease", 1)[0] + " another reason"
                         if _lives_tried(line, lives) and line.endswith(" live lease") else line
                         for line in resumer.lines]


def _no_replaced(w):
    w.watch["replaced"] = None


def _a_live_owner_unwatched(w):
    # Two live owners, not three; the one dropped leaves another's refusal standing.
    lives = w.watch["live_owners"]
    refused = {line.split()[1] for p in w.resumers for line in p.lines
               if _lives_tried(line, lives) and line.endswith(" live lease")}
    dropped = next(run_id for run_id in lives if refused - {run_id})
    next(p for p in w.owners if p.run_id == dropped).kind = "gone"
    del lives[dropped]
    # Check 7 now asks after two live runs' workspaces, not three: a read the recording has no args for.
    # Answered, since check 7 is not this pin's check.
    w.extra.append(("SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[])", []))


def _replaced_wrote(w):
    run_id, before, after, lost = w.watch["replaced"]
    w.watch["replaced"] = (run_id, before, (after[0] + 1, *after[1:]), lost)


def _replaced_spawned(w):
    w.answer("SELECT count(*) FROM runs WHERE parent_run_id", [(1,)], w.watch["replaced"][0])


def _closed_kept_nothing(w):
    closed = w.owner("closed")
    closed.lines = [f"KEPT {closed.tag} 0" if line.startswith("KEPT ") else line for line in closed.lines]


def _live_workspace_unrecorded(w):
    w.answer("SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[])", [], exact=True)


def _overspent(w):
    w.answer("e.event_type = 'ModelCalled'", [(Decimal("5"),)], w.owner("paused").run_id)


def _none_stopped(w):
    for proc in w.owners:
        if proc.kind in EX48.STOPPED:
            proc.kind = "gone"


def _foreign_resumed(w):
    line, resumer = w.line("FOREIGN-RESUME ")
    resumer.lines[resumer.lines.index(line)] = line.rsplit(" ", 1)[0] + " resumed"


def _foreign_decided(w):
    w.resumers[0].lines.append("FOREIGN-DECIDED an-interruption")


def _listed_foreign(w):
    line, resumer = w.line("LISTED ")
    foreign = next(p.run_id for p in w.owners if p.tenant != resumer.tenant)
    resumer.lines[resumer.lines.index(line)] = "LISTED " + json.dumps(json.loads(line[len("LISTED "):]) + [foreign])


def _live_recorded_open(w):
    w.answer("removed_at IS NULL", [(w.owner("live").run_id,)])


def _none_closed(w):
    w.owner("closed").kind = "gone"


def _check_raised(w):
    w.watch["closed"] = None


# (check index, what breaks one clause, the clause the check then fails on; None: not exercised)
CLAUSES_PINNED = {
    "resumed twice": (0, _resumed_twice, r"paused: resumed 2"),
    "resumed with a changed configuration": (0, _resumed_changed, r"paused: resumed 1, changed 1"),
    "done twice": (0, _done_twice, r"paused: resumed 1, changed 0, done \['[^']*', '"),
    "still running": (0, _still_running, r"paused: .*, running, undecided 0"),
    "left undecided": (0, _left_undecided, r"paused: .*, undecided 1"),
    "decided by nobody": (0, _decided_by_nobody, r"paused: resumed 1, changed 0, done \[[^]]*\], [a-z_]+, undecided 0"),
    "decided with no person named": (0, _decided_by_the_run,
                                     r"paused: resumed 1, changed 0, done \[[^]]*\], [a-z_]+, undecided 0"),
    "one pause rejected": (0, _one_pause_rejected, r"paused: resumed 1, changed 0, done \[[^]]*\], [a-z_]+, undecided 0"),
    "one pause ended by its expiry": (0, _one_pause_expired,
                                      r"paused: resumed 1, changed 0, done \[[^]]*\], [a-z_]+, undecided 0"),
    "the runaway failed for another reason": (0, _runaway_failed_otherwise, r"paused: resumed 1, .*ProviderError"),
    "the closed run's lease ran past its close": (0, _closed_lease_ran_on, r"closed: its lease ran [0-9.]+ s past"),
    "the closed run wrote after its close": (0, _closed_wrote_after,
                                             r"closed: after its close it wrote \[\('WorkspaceCommandEnded',\)\]"),
    "the orphan completed": (1, _orphan_completed, r"child: the orphan is completed"),
    "the model not told of the lost workspace": (2, _model_not_told, r"paused: its command"),
    "a live run never done": (3, _live_not_done, r"live: taken 0, done False"),
    "no resumer tried a live owner's run": (3, _live_never_tried, None),
    "a live owner's run refused for another reason": (3, _live_refused_otherwise, None),
    "no run replaced": (3, _no_replaced, None),
    "two live owners watched": (3, _a_live_owner_unwatched, None),
    "the replaced run wrote after": (3, _replaced_wrote, r"replaced: wrote \(.*\) then \(.*\), stopped True"),
    "the replaced run spawned": (3, _replaced_spawned, r"spawned 1"),
    "the stale write kept": (4, _stale_kept, r"stale write refused False"),
    "the shared page fetched twice at once": (4, _shared_twice_at_once, r"shared: 2 fetches of one key at once"),
    "the waiting run failed": (4, _waiter_failed, r"the run waiting on its key failed"),
    "no run waiting on the dead key": (4, _no_waiter, None),
    "the waiting run never waited": (4, _waiter_never_waited, None),
    "no live owner waited on the shared key": (4, _shared_never_waited, None),
    "the runaway not stopped by its budget": (5, _runaway_not_stopped, r"not stopped by its budget"),
    "the runaway never ended": (5, _runaway_never_ended, None),
    "aclose() kept no workspace": (7, _closed_kept_nothing, r"closed: aclose\(\) removed its paused run's workspace"),
    "a live run's workspace never recorded": (7, _live_workspace_unrecorded, None),
    "a drive failed": (0, _drive_failed, r"drive: it failed"),
    "the closed run not detached": (0, _not_detached, r"closed: its run was not detached"),
    "no changed configuration tried": (0, _no_changed_configuration, None),
    "the check raised": (0, _check_raised, r"raised TypeError"),
    "a command ran twice": (1, _ran_twice, r"command: its command ran 2 times"),
    "two children": (1, _two_children, r"child: 2 children"),
    "no OutcomeUnknown": (1, _no_outcome_unknown, r"command: its cut-off call reported OutcomeUnknown 0 times"),
    "no child cut off": (1, _no_child, None),
    "killed before its command ran": (1, _killed_before_its_command, None),
    "the earlier read ran twice": (2, _read_twice,
                                   r"paused: 4 results, the note in its read's place True, its read ran 2 times"),
    # The round 1 sweep (M58): every clause a mutant could weaken unseen, each pinned.
    "a resumed run reported failed": (0, _done_failed, r"command: resumed 1, changed 0, done \['DONE \S+ failed"),
    "nothing stopped to resume": (0, _nothing_to_resume, None),
    "the closed run wrote nothing after its close": (0, _closed_wrote_nothing,
                                                     r"closed: after its close it wrote \[\] before its resume"),
    "a cut-off call reported OutcomeUnknown twice": (1, _unknown_twice,
                                                     r"command: its cut-off call reported OutcomeUnknown 2 times"),
    "the closed run's cut-off call not reported": (1, _closed_no_unknown,
                                                   r"closed: its cut-off call reported OutcomeUnknown 0 times"),
    "the child's cut-off spawn not reported": (1, _child_no_unknown,
                                               r"child: its cut-off call reported OutcomeUnknown 0 times"),
    "an earlier result too many": (2, _earlier_extra_result, r"command: 5 results, the note in its read's place True"),
    "the earlier read's note lost": (2, _earlier_note_lost, r"command: 4 results, the note in its read's place False"),
    "the earlier read's note out of place": (2, _earlier_note_moved,
                                             r"command: 4 results, the note in its read's place False"),
    "the earlier read never ran": (2, _read_never_ran, r"command: 4 results, .*its read ran 0 times"),
    "the lost workspace's call without WorkspaceLost": (2, _lost_without_provenance, r"paused: its command"),
    "a live run stored failed": (3, _live_stored_failed, r"live: taken 0, done True, owner kept True, stored failed"),
    "the waiting run waited no time": (4, _waiter_waited_no_time, None),
    "the page fetched once": (4, _fetched_once, r"fetch: 1 requests"),
    "the stale write unjudged": (4, _stale_unjudged, r"stale write refused None"),
    "the dead lease's expiry unread": (4, _lapse_unknown, r"fetch: 2 requests, 1 before"),
    "no live owner took the shared key's result": (4, _shared_took_nothing, None),
    "a resumer never listed": (6, _never_listed, r"never listed its tenancy's interruptions"),
    "no other tenancy's run tried": (6, _no_foreign_resume, None),
    "no other tenancy's pause tried": (6, _no_foreign_decide, None),
    "a run resumable from another project": (6, _resumed_elsewhere, r"ELSEWHERE-RESUME \S+ live lease"),
    "a run listed in another project": (6, _listed_elsewhere, r"in another project of its tenant listed \['ELSEWHERE"),
    "a resumer never listed another project": (6, _never_listed_elsewhere,
                                                r"in another project of its tenant listed \[\]"),
    "nothing tried from another project": (6, _nothing_tried_elsewhere, None),
    "the closed process never said what it kept": (7, _no_kept_line, r"closed: its process never said what aclose"),
    "no run ended": (7, _nothing_ended, None),
    "no live owner": (7, _no_live_owner, None),
    "an ended run's workspace held by its provider": (7, _provider_held_an_ended_run,
                                                      r"ended run \S+ remains in its process's provider"),
    "a resumer's provider never listed": (7, _provider_never_listed, None),
    "no paused run": (2, _no_paused, None),
    "a live run taken": (3, _live_taken, r"live: taken 1"),
    "a live run's owner changed": (3, _live_owner_changed, r"owner kept False"),
    "the replaced run fetched": (3, _replaced_fetched, r"then fetched 1"),
    "the replaced run not stopped": (3, _replaced_not_stopped, r"stopped False"),
    "the page fetched three times": (4, _fetched_thrice, r"fetch: 3 requests, 0 before"),
    "the page fetched before the lease lapsed": (4, _fetched_early,
                                                 r"fetch: 2 requests, 1 before .* \(the second made by the waiter\)"),
    "the waiter took a result fetched before the lease lapsed": (
        4, _waiter_took_an_early_result, r"1 before .* \(the second made by the run whose result the waiter took\)"),
    "the runaway's budget begun again at its resume": (5, _runaway_budget_begun_again,
                                                       r"paused: \d+ tokens for \d+ calls, spent 0\.012"),
    "no fetch cut off": (4, _no_fetch, None),
    "tokens not continued": (5, _tokens_off, r"command: \d+ tokens for \d+ calls"),
    "over the ceiling": (5, _overspent, r"paused: .*spent 5"),
    "nothing stopped": (5, _none_stopped, None),
    "another tenancy's run resumed": (6, _foreign_resumed, r"FOREIGN-RESUME \S+ resumed"),
    "another tenancy's pause decided": (6, _foreign_decided, r"FOREIGN-DECIDED an-interruption"),
    "another tenancy's run listed": (6, _listed_foreign, r"listed another tenancy's runs"),
    "a live run's workspace recorded open": (7, _live_recorded_open, r"live run \S+'s workspace is recorded open"),
    "no closed run": (7, _none_closed, None),
}


def test_the_recorded_witness_replays_with_every_check_held(recorded, monkeypatch):
    checks = copy.deepcopy(recorded).checks(monkeypatch)
    assert set(checks) == EVERY and not failed(checks), failed(checks)


@pytest.mark.parametrize("broken", sorted(CLAUSES_PINNED))
def test_each_clause_fails_its_check_alone(recorded, monkeypatch, broken):
    """With one clause's subject broken in the recorded witness, its check fails on that clause; with
    the subject taken away, the check passes nothing (DECISION-a7d6a1f5)."""
    n, breaks, clause = CLAUSES_PINNED[broken]
    witness = copy.deepcopy(recorded)
    breaks(witness)
    passed, why = witness.checks(monkeypatch)[EX48.CHECKS[n]]
    if clause is None:
        assert passed is None, (passed, why)
    else:
        assert passed is False and re.search(clause, why), (passed, why)


def _docker(witness, *, noted="completed"):
    """The recorded witness read as on Docker: a resumer's own run reaped while a pause's owner was gone."""
    witness.extra += [("SELECT tool_results FROM messages", []), ("removed_reason = 'reaped'", [])]
    if noted:
        witness.resumers[0].lines.append(f"NOTED {witness.owner('paused').run_id} {noted}")
    return witness


def test_on_docker_each_clause_of_the_workspace_check_fails_it_alone(recorded, monkeypatch):
    label = EX48.CHECKS[7]
    assert _docker(copy.deepcopy(recorded)).checks(monkeypatch, docker=True)[label] == (True, None)
    left = copy.deepcopy(recorded)
    passed, why = _docker(left).checks(monkeypatch, docker=True, docker_runs={left.owner("live").run_id})[label]
    assert passed is False and re.search(r"a workspace of ended run \S+ remains", why), why
    # A container of a run that has not ended is no leftover: only ended runs' are judged.
    unended = _docker(copy.deepcopy(recorded))
    assert unended.checks(monkeypatch, docker=True, docker_runs={"a run not ended"})[label] == (True, None)
    reaped = _docker(copy.deepcopy(recorded))
    reaped.extra.insert(0, ("removed_reason = 'reaped'", [(reaped.owner("paused").run_id,)]))
    passed, why = reaped.checks(monkeypatch, docker=True)[label]
    assert passed is False and re.search(r"paused run \S+'s workspace was reaped", why), why
    passed, why = _docker(copy.deepcopy(recorded), noted="failed").checks(monkeypatch, docker=True)[label]
    assert passed is False and re.search(r"a resumer's own run failed", why), why
    passed, why = _docker(copy.deepcopy(recorded), noted=None).checks(monkeypatch, docker=True)[label]
    assert passed is None, (passed, why)


def _ran(witness, content):
    """On Docker the command's runs are the `ran` lines its run read back from ran.txt, last turn."""
    rows = [([{"content": "x"}],), ([{"content": "x"}],), ([{"content": content, "is_error": "Error" in content}],)]
    witness.answer("SELECT tool_results FROM messages", rows, witness.owner("command").run_id)
    return witness


def test_on_docker_the_command_is_counted_by_the_lines_it_left(recorded, monkeypatch):
    """Pre-review F4: ran.txt read back is the witness on Docker -- a line `ran` for each run of the
    command. Two lines are a call run twice; a failed read, which names ran.txt, is no run at all."""
    label = EX48.CHECKS[1]
    passed, why = _ran(_docker(copy.deepcopy(recorded)), "ran\n").checks(monkeypatch, docker=True)[label]
    assert passed is True, (passed, why)
    passed, why = _ran(_docker(copy.deepcopy(recorded)), "ran\nran\n").checks(monkeypatch, docker=True)[label]
    assert passed is False and re.search(r"command: its command ran 2 times", why), why
    missing = "FileNotFoundError: ran.txt"
    passed, why = _ran(_docker(copy.deepcopy(recorded)), missing).checks(monkeypatch, docker=True)[label]
    assert passed is None and re.search(r"no process was killed while its command ran", why), why


def test_example_48_is_listed_for_the_distribution():
    from tests.test_distribution import EXPECTED_EXAMPLES

    assert "48_durable_contention.py" in EXPECTED_EXAMPLES


def test_the_timeouts_the_checks_rely_on_are_within_those_in_force():
    """DECISION-a7d6a1f5: the shared page is held longer than a lease and within fetch_url's own
    timeout, so a live holder renews its lease and its fetch still ends; a command or page cut off by
    its process's death outlasts the time it takes to kill it; the resumers outlast several leases."""
    from agentsdk.builtin_tools import fetch_tool

    fetch = fetch_tool([EX48.HOST])
    assert EX48.LEASE < EX48.HELD < fetch.spec.timeout_seconds - 5
    # The dead holder's key is waited on for a lease at most, within the waiting run's fetch.
    assert EX48.LEASE < fetch.spec.timeout_seconds - 5
    # A closed run's lease lapses within a lease of its close, give or take its process's time to act;
    # its command, closed after its seeded delay, outlives that lapse.
    assert EX48.LEASE < EX48.LAPSED < EX48.STUBBORN - EX48.JITTER - 1.0, "the closed run's command outlives its lapse"
    assert EX48.SLOW > 30
    # Each stop's seeded delay is well inside its state (DECISION-feb09ec7).
    assert 0 < EX48.JITTER < EX48.SLOW / 4
    # A resumer tries past every stop: a command's SLOW, its delay, and the dead owner's lease lapsing twice.
    assert EX48.RESUMING > EX48.SLOW + EX48.JITTER + 2 * EX48.LEASE
    # A resumed run's longest call, a page or a command of SLOW seconds, ends within its resumer's wait.
    assert EX48.ENDING > EX48.SLOW + EX48.JITTER
    # The runaway is stopped by its budget, never by its turns: its calls to the ceiling, and one over.
    assert EX48.agent(False).config("t", "p").max_turns > EX48.CEILING / EX48.call_cost() + 1
    # A command cut off by its process's death, or outliving a close, ends by its own length, never by
    # the workspace's command limit or an approval's timeout.
    general = EX48.agent(False)
    assert max(EX48.SLOW, EX48.STUBBORN) < general.spec.workspace.max_command_seconds
    assert max(EX48.SLOW, EX48.STUBBORN) < general.config("t", "p").approval_timeout
    # The ceiling lets a run's own calls and its child's through, and stops the runaway within one.
    assert 5 * EX48.call_cost() < EX48.CEILING < 8 * EX48.call_cost()


# =================================================================================================
# The example's own verdict on Postgres (M58 round 1, finding 4)
# =================================================================================================


def test_example_48s_report_fails_a_check_that_was_not_exercised(capsys):
    """As tests/test_compute.py's for example 35: a check with no subject is a FAIL, never a SKIP."""
    failed = EX48.report([("a subject that never happened", None, "why"), ("a held one", True, None),
                          ("a broken one", False, "its clause")])
    out = capsys.readouterr().out
    assert failed == ["a subject that never happened", "a broken one"]
    assert "[FAIL] not exercised: a subject that never happened (why)" in out
    assert "[FAIL] a broken one -- its clause" in out and "[PASS] a held one" in out


@pytest.mark.parametrize("checks, code", [
    ([("held", True, None)], 0),
    ([("held", True, None), ("not exercised", None, "why")], 1),
    ([("held", True, None), ("broken", False, "why")], 1),
])
def test_example_48s_postgres_mode_exits_by_its_checks(monkeypatch, capsys, checks, code):
    """`--postgres` exits 1 when any check failed or was not exercised, and 0 only when all held."""
    called = []

    async def postgres(dsn, docker, *, seed=None):
        called.append((docker, seed))
        return checks

    monkeypatch.setattr(EX48, "postgres", postgres)
    monkeypatch.setattr(sys, "argv", ["48_durable_contention.py", "--postgres", "--seed", "3"])
    assert EX48.main() == code
    assert called == [(False, 3)]  # the patch fired, once


async def test_example_48_passes_nothing_when_an_owner_never_starts_its_run(monkeypatch):
    """An owner process that never says its run started leaves the example nothing to judge: one
    check, not exercised, and every process it started stopped and its tenancies removed."""
    real_said, asked = EX48._said, []

    async def said(proc, prefix, timeout):
        if prefix.startswith("RUN "):
            asked.append(proc.tag)
            return None
        return await real_said(proc, prefix, timeout)

    monkeypatch.setattr(EX48, "_said", said)
    tenant = tenancy()
    checks = await EX48.postgres(DSN, False, seed=7, tenant=tenant, quiet=True)
    assert asked, "the patch never fired"
    assert checks == [("every owner process started its run", None, f"0 of {len(asked)} started")], checks
    assert EX48.report(checks) == ["every owner process started its run"]
    with psycopg.connect(DSN) as conn:
        left = conn.execute("SELECT count(*) FROM runs WHERE tenant_id = ANY(%s)",
                            ([tenant, tenant + "-other"],)).fetchone()[0]
    assert left == 0
