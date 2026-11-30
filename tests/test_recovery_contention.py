"""M61 gate: Phase 6 increment 2's exit signal (FR-207, AC-119, NFR-60, NFR-62, NFR-63).

Example 50 is the exit signal: general agents of two tenancies in several processes on one Postgres
store, started shuffled with random delays, their processes killed at random points while running,
while paused, while being recovered and while claim leases are held, and recovered or abandoned by
racing recoverer processes. The gates hold it on `FakeProvider`; a model that does nothing passes no
check (DECISION-a7d6a1f5). Each check fails without its subject (AC-119):
`tests/recovery_removals.py` takes each away in turn, in this process and in every process the
example starts, and the check that names it fails.

Tests marked `docker` run before review with `pytest -m docker`: example 50 ten times on
`DockerProvider`, and the reaping exemption, which only a workspace that outlives its process shows.
Every row and Docker object a run writes is removed by its own tenancies.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

from agentsdk.config import normalise_database_url

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recovery_removals as removals  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
PREFIX = "SYN-m61-"
TENANTS: list[str] = []


def _example(name: str):
    module_name = "example_" + name.removesuffix(".py")
    spec = importlib.util.spec_from_file_location(module_name, REPO / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


EX50 = _example("50_recovery_contention.py")


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    """The example removes its own tenancies when it ends; this removes them when it did not."""
    TENANTS.clear()
    yield
    owners = [*TENANTS, *(t + "-other" for t in TENANTS)]
    if owners:
        try:
            docker = subprocess.run(["docker", "version"], capture_output=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):  # no Docker CLI, or no answer: its rows only
            docker = False
        EX50._remove(DSN, owners, docker)


def tenancy() -> str:
    tenant = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    TENANTS.append(tenant)
    return tenant


async def example_50(*, docker: bool = False, seed: int = 50, python=(sys.executable,), quote: bool = False):
    """Example 50's checks as {label: (passed, why)}."""
    checks = await EX50.postgres(DSN, docker, seed=seed, python=python, tenant=tenancy(), quiet=True, quote=quote)
    return {label: (passed, why) for label, passed, why in checks}


def failed(checks: dict) -> str:
    """The checks that did not pass, each in full: a string, so pytest does not shorten it."""
    return "\n".join(f"{label} -> {passed}: {why}" for label, (passed, why) in checks.items() if passed is not True)


EVERY = set(EX50.CHECKS)


# =================================================================================================
# FR-207 on FakeProvider
# =================================================================================================


@pytest.mark.parametrize("seed", [1, 2])
async def test_example_50_holds_every_check_whatever_the_start_order(seed):
    checks = await example_50(seed=seed)
    assert set(checks) == EVERY and not failed(checks), failed(checks) + "\n" + "\n".join(EX50.LAST["lines"])


async def test_example_50_holds_under_a_model_that_quotes_earlier_results():
    """DECISION-a00773b0: every run that reaches its last turn also writes its earlier turn's results,
    verbatim, into a later call, in its own process, and every check still holds."""
    checks = await example_50(seed=7, quote=True)
    assert set(checks) == EVERY and not failed(checks), failed(checks)
    # Its subject: the results were quoted, by each process's own account.
    quoted = [line for line in EX50.LAST["lines"] if line.startswith("QUOTED ")]
    assert len(quoted) >= 6 and all(int(line.split()[2]) > 0 for line in quoted), quoted


# =================================================================================================
# AC-119: each check fails without its subject
# =================================================================================================


AC_119 = ("the task's write with the run", "the single transaction of the assistant message and its turn record",
          "the prepare record", "the pause write's recording of a batch awaiting approval", "the started record",
          "the finished record", "the row's removal with the TOOL message", "the pause update's atomicity",
          "the key's stability, recomputed from the stored position", "the key's distinctness",
          "the key's delivery to MCP calls", "the idempotent comparison on resume",
          "the outcome-unknown rule for a running turn", "the terminal decision for a last assistant message",
          "compaction's exclusion from turn counting", "the claim without a pause",
          "the no lease refusal and abandon's null-lease claim", "the lapsed-lease condition on abandon's claim",
          "abandon's single transaction, its children's cancellation and its workspace removal",
          "the no turn record refusal", "WorkspaceLost for unprepared calls and the loss's durable record",
          "the reaping exemption, release only under a lapsed lease and a dead owner, judged by the run row",
          "the unknown-cost rule", "the budget charged from events only",
          "the tenancy predicate on listing, recovering and abandoning")


def test_the_removals_are_ac_119s_subjects_each_once():
    assert len(AC_119) == 25 and tuple(removals.REMOVALS) == AC_119


def test_every_removal_still_matches_the_code_it_removes(monkeypatch):
    """A removal whose text the code no longer holds would test nothing: each applies, exactly."""
    for subject in removals.REMOVALS:
        with monkeypatch.context() as patched:
            removals.apply(patched, subject)


@pytest.mark.parametrize("subject", [s for s in AC_119 if s not in removals.DOCKER_ONLY])
async def test_without_its_subject_the_check_that_names_it_fails(monkeypatch, subject):
    guarded = EX50.CHECKS[removals.REMOVALS[subject][0]]
    removals.apply(monkeypatch, subject)
    checks = await example_50(seed=7, python=removals.launcher(subject))
    passed, why = checks[guarded]
    assert passed is False, f"{subject}: {guarded} -> {passed} ({why})"
    assert re.search(removals.CLAUSES[subject], why), why  # the subject's own clause


def test_every_removal_names_the_clause_it_fails():
    assert set(removals.CLAUSES) == set(AC_119)


@pytest.mark.parametrize("subject", sorted(removals.COVERED))
async def test_without_only_its_cover_the_check_still_holds(monkeypatch, subject):
    """DECISION-31fda5a4's control: with only the cover taken away, the subject alone keeps its check,
    so the removal's failure is the subject's and not the cover's."""
    guarded = EX50.CHECKS[removals.REMOVALS[subject][0]]
    removals.apply(monkeypatch, subject, cover_only=True)
    checks = await example_50(seed=7, python=removals.launcher(subject, cover_only=True))
    assert checks[guarded] == (True, None), checks[guarded]


async def test_example_50_passes_nothing_when_no_model_acts(monkeypatch):
    """A subject that never happened fails its check (DECISION-a7d6a1f5): a model that declines makes no
    call, so nothing is killed where it means to be, nothing is recovered, and no check passes."""
    removals.apply(monkeypatch, removals.DECLINES)
    checks = await example_50(seed=5, python=removals.launcher(removals.DECLINES))
    assert set(checks) <= EVERY | {"every owner process started its run"}
    # One subject is the model's in no way: a killed process's run is recoverable whatever its model did
    # -- the `started` kind is killed as its row is written, before any model call, and an owner whose
    # moment never comes is killed by the driver all the same -- so the tenancy check has that to judge.
    # Every other check passes nothing.
    tenancy_check = EX50.CHECKS[removals.TENANCY]
    assert not [label for label, (passed, _) in checks.items() if passed is True and label != tenancy_check], checks
    if checks[tenancy_check][0] is True:
        # Its pass rests on a killed owner's run -- never a live one's -- tried from the other tenancy while
        # its lease had lapsed.
        killed = {line.split()[2] for line in EX50.LAST["lines"]
                  if line.startswith("RUN ") and not line.split()[1].startswith(EX50.LIVE)}
        tried = {line.split()[1] for line in EX50.LAST["lines"]
                 if line.startswith("FOREIGN-") and line.split()[2] == "lapsed"}
        assert tried and tried <= killed, "the tenancy check passed on no killed run, apart from the model"


# =================================================================================================
# On Docker, before review
# =================================================================================================


@pytest.mark.docker
@pytest.mark.parametrize("run", range(10))
async def test_on_docker_example_50_holds_every_check(run):
    checks = await example_50(docker=True, seed=500 + run)
    assert set(checks) == EVERY and not failed(checks), failed(checks) + "\n" + "\n".join(EX50.LAST["lines"])


@pytest.mark.docker
@pytest.mark.parametrize("subject", sorted(removals.DOCKER_ONLY | set(removals.ON_DOCKER_TOO)))
async def test_on_docker_without_its_subject_the_check_that_names_it_fails(monkeypatch, subject):
    n, clause = removals.ON_DOCKER_TOO.get(subject) or (removals.REMOVALS[subject][0], removals.CLAUSES[subject])
    guarded = EX50.CHECKS[n]
    removals.apply(monkeypatch, subject)
    checks = await example_50(docker=True, seed=7, python=removals.launcher(subject))
    passed, why = checks[guarded]
    assert passed is False, f"{subject}: {guarded} -> {passed} ({why})"
    assert re.search(clause, why), why


@pytest.mark.docker
async def test_on_docker_a_run_claimed_after_reaping_chose_to_release_it_keeps_its_command(monkeypatch, tmp_path):
    """FR-204 (M61 amendment): the race example 50 found on Docker, made deterministic. A reaping reads a
    paused run of a dead owner as one to release; before it releases, another Runner claims the run,
    reattaches its workspace and runs its approved command, then the reaping goes on. The command's
    container is not removed under it: the release, holding the run's row, finds the run claimed."""
    import asyncio
    import threading

    from agentsdk import Persistence, Runner
    from agentsdk.identity import PrincipalContext
    from agentsdk.postgres import PostgresWorkspaceStore
    from agentsdk.workspace import DockerProvider
    from agentsdk.workspace import owner as workspace_owner

    tenant = tenancy()
    EX50.STATE["work"] = str(tmp_path)

    def make():
        return Runner({"m": EX50.ScriptedModel(True)}, tools=EX50.tools(), hook=EX50.Hooks(),
                      model_registry=EX50.registry(), workspace_provider=DockerProvider(),
                      mcp_servers=[EX50.server(str(tmp_path))], persistence=Persistence.postgres(DSN, create_schema=False),
                      lease_seconds=EX50.LEASE)

    general = EX50.agent(True)
    cfg = general.config(tenant, "race", "command")  # its command sleeps SLOW seconds
    who = PrincipalContext(agent_principal="m61", user_principal="approver")
    first = make()
    handle = await first.start(general.spec, "ex50 command race0 do the steps", cfg)
    run_id = handle.run_id
    # Waited on by this Runner, so paused: an interruption row alone is committed before the run marks its
    # turn paused, and aclose() then removes the workspace of a run it does not see paused (M61 gate).
    for _ in range(int(EX50.REACH * 10)):
        if any(v.waiting for v in await first.interruptions(tenant, "race", run_id=run_id, pending_only=True)):
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError("the run never paused at its command's approval")
    await first.aclose()  # detached at its pause, its workspace kept
    kept = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"label=agentsdk.run={run_id}"],
                          capture_output=True, text=True, timeout=60).stdout.split()
    assert kept, "the paused run's workspace was not kept"
    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    EX50._rows(DSN, "UPDATE runs SET owner = %s, lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
               f"{host}:{pid}:{int(start) + 1}:runner:token", run_id)
    decided, go, calls = threading.Event(), threading.Event(), []
    real = PostgresWorkspaceStore.resumable_runs

    def held(self, run_ids):
        found = real(self, run_ids)
        calls.append(sorted(found.released))
        if len(calls) == 1:
            decided.set()
            assert go.wait(180)
        return found

    monkeypatch.setattr(PostgresWorkspaceStore, "resumable_runs", held)
    reaper = make()
    note = asyncio.ensure_future(reaper.run(general.spec, "note50 reaper", general.config(tenant, "race", "note")))
    assert await asyncio.to_thread(decided.wait, 180)
    assert run_id in calls[0], f"the witness: the reaping did not choose the run ({calls})"
    second = make()
    resumed = await second.resume(run_id, general.spec, cfg)
    running = []
    for _ in range(900):
        for view in await second.interruptions(tenant, "race", run_id=run_id, pending_only=True):
            if view.waiting:
                await second.decide(tenant, "race", view.interruption.interruption_id, approve=True, principal=who)
        running = subprocess.run(["docker", "ps", "-q", "--filter", f"label=agentsdk.run={run_id}", "--filter",
                                  "status=running"], capture_output=True, text=True, timeout=60).stdout.split()
        if running:
            break
        await asyncio.sleep(0.2)
    assert running, "the recovered run's command never started"
    go.set()
    await asyncio.wait_for(note, 300)
    result = await asyncio.wait_for(resumed.result(), 300)
    tools = [r[0] for r in EX50._rows(DSN, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                           " ORDER BY sequence_no", run_id)]
    command = [r for results in tools for r in results if str(r.get("tool_call_id", "")).startswith("t2-0")]
    assert result.status.value == "completed", result.error
    assert command and command[0]["is_error"] is False, command
    await second.aclose()
    await reaper.aclose()


def test_each_declared_part_is_shown_by_a_test_that_exists():
    """What no kill in example 50's contention can show is declared, each part named with the test that
    shows it instead: that test must exist, so the declaration cannot outlive it."""
    source = (REPO / "tests" / "test_crash_recovery.py").read_text(encoding="utf-8")
    for subject, part in removals.DECLARED.items():
        assert subject in AC_119
        name = part.rsplit(": ", 1)[1]
        assert f"def {name}(" in source, name


# =================================================================================================
# The example itself
# =================================================================================================


def test_example_50_is_listed_for_the_distribution():
    from tests.test_distribution import EXPECTED_EXAMPLES

    assert "50_recovery_contention.py" in EXPECTED_EXAMPLES


def test_the_timeouts_the_checks_rely_on_are_within_those_in_force():
    """DECISION-a7d6a1f5: a call, command, page or child cut off by its process's death outlasts the
    time it takes to kill it; the recoverers outlast every kill and several leases; nothing a check
    waits on ends by a tool's, a command's or an approval's own limit first."""
    from agentsdk.builtin_tools import fetch_tool

    from agentsdk.tools import ToolSpec

    general = EX50.agent(False)
    config = general.config("t", "p", "model")
    assert EX50.SLOW > 30 and 0 < EX50.JITTER < EX50.SLOW / 4
    # A stamp cut off in its owner is killed within its seeded delay, well inside its own timeout, so its
    # owner never sees it time out first; likewise the MCP call, held by example 49's server 30 s, and
    # inside the server's call timeout.
    stamp = next(t for t in EX50.tools() if t.spec.name == "stamp")
    assert EX50.JITTER + 1 < stamp.spec.timeout_seconds
    assert stamp.spec.timeout_seconds == ToolSpec(name="x", description="x", input_schema=EX50.SCHEMA).timeout_seconds
    held = (REPO / "scripts" / "49_crash_recovery.py").read_text(encoding="utf-8")
    assert "await asyncio.sleep(30)  # bounded" in held
    assert EX50.JITTER + 1 < 30 < EX50.server(str(REPO)).call_timeout
    # A cut-off fetch outlives its kill; the recovery's fetch waits for the dead lease within its timeout.
    assert EX50.JITTER + 1 < fetch_tool([EX50.HOST]).spec.timeout_seconds
    assert EX50.LEASE < fetch_tool([EX50.HOST]).spec.timeout_seconds - 5
    # A recoverer tries past every kill and the doomed recovery's: two SLOW states and their leases.
    assert EX50.RECOVERING > 2 * (EX50.SLOW + EX50.JITTER + 2 * EX50.LEASE)
    # An owner may take its workspace's whole setup bound to reach its point, and a recoverer tries past
    # the latest such kill.
    from agentsdk.workspace import SETUP_SECONDS

    assert EX50.REACH > SETUP_SECONDS
    assert EX50.RECOVERING > EX50.REACH + 2 * (EX50.SLOW + EX50.JITTER + 2 * EX50.LEASE)
    assert EX50.ENDING > EX50.SLOW + EX50.JITTER
    assert EX50.SLOW < general.spec.workspace.max_command_seconds
    assert EX50.SLOW < config.approval_timeout
    # The runaway is stopped by its budget, never by its turns: its calls to the ceiling, and one over.
    assert config.max_turns > EX50.CEILING / EX50.call_cost() + 1
    # The ceiling lets every run's own calls and its child's through.
    assert 6 * EX50.call_cost() < EX50.CEILING
    # The compaction kind's turns are exactly its own: one counted twice is one too many.
    compaction = general.config("t", "p", "compaction")
    assert compaction.max_turns == len(EX50.PLANS["compaction"]) + 1


def test_example_50s_report_fails_a_check_that_was_not_exercised(capsys):
    failed_ = EX50.report([("a subject that never happened", None, "why"), ("a held one", True, None),
                           ("a broken one", False, "its clause")])
    out = capsys.readouterr().out
    assert failed_ == ["a subject that never happened", "a broken one"]
    assert "[FAIL] not exercised: a subject that never happened (why)" in out
    assert "[FAIL] a broken one -- its clause" in out and "[PASS] a held one" in out


@pytest.mark.parametrize("checks, code", [
    ([("held", True, None)], 0),
    ([("held", True, None), ("not exercised", None, "why")], 1),
    ([("held", True, None), ("broken", False, "why")], 1),
])
def test_example_50s_postgres_mode_exits_by_its_checks(monkeypatch, capsys, checks, code):
    called = []

    async def postgres(dsn, docker, *, seed=None):
        called.append((docker, seed))
        return checks

    monkeypatch.setattr(EX50, "postgres", postgres)
    monkeypatch.setattr(sys, "argv", ["50_recovery_contention.py", "--postgres", "--seed", "3"])
    assert EX50.main() == code
    assert called == [(False, 3)]  # the patch fired, once


def test_example_50s_offline_mode_refuses_everything_in_memory():
    import asyncio

    checks = asyncio.run(EX50.offline())
    assert [c[1] for c in checks] == [True], checks


async def test_example_50_passes_nothing_when_an_owner_never_starts_its_run(monkeypatch):
    """An owner process that never says its run started leaves the example nothing to judge: one
    check, not exercised, and every process it started stopped and its tenancies removed."""
    real_said, asked = EX50._said, []

    async def said(proc, prefix, timeout):
        if prefix.startswith("RUN "):
            asked.append(proc.tag)
            return None
        return await real_said(proc, prefix, timeout)

    monkeypatch.setattr(EX50, "_said", said)
    tenant = tenancy()
    checks = await EX50.postgres(DSN, False, seed=7, tenant=tenant, quiet=True)
    assert asked, "the patch never fired"
    assert checks == [("every owner process started its run", None, f"0 of {len(asked)} started")], checks
    # A start its owner had sent as it was killed may still commit: removed again, then none is left.
    import asyncio

    for _ in range(10):
        with psycopg.connect(DSN) as conn:
            left = conn.execute("SELECT count(*) FROM runs WHERE tenant_id = ANY(%s)",
                                ([tenant, tenant + "-other"],)).fetchone()[0]
        if left == 0:
            break
        await asyncio.sleep(1)
        EX50._remove(DSN, [tenant, tenant + "-other"], False)
    assert left == 0
