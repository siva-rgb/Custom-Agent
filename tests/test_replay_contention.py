"""M67 gate: Phase 6 increment 3's exit signal (FR-215, AC-124, NFR-65, NFR-66, NFR-67).

Example 53 is the exit signal: example 50's random runs of two tenancies, killed, recovered and
abandoned across processes, and each tenancy's named runs; then another process rebuilds and re-runs
every one while a writer starts runs in a third tenancy. The gates hold it on `FakeProvider`. Each
check fails without its subject (AC-124): `tests/replay_removals.py` takes each away in turn, in the
process that checks, and the check it guards fails. The runs are built once for those removals and
checked once per removal -- what a removal takes away is read only by the check.

Tests marked `docker` run before review with `pytest -m docker`: example 53 ten times on
`DockerProvider`. Every row a build writes is removed with its tenancies, whose names each build draws.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay_removals as removals  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "scripts" / "53_replay_contention.py"
needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs Postgres")

# Every named run present (1), every run rebuilt and every rule examined (2), 72 named runs re-run
# unchanged, the count re-run, the runs not named, 12 named refusals, the in-memory refusal, 12 `not
# recorded` runs, 22 altered runs, the snapshot, the rebuild and the re-run in each tenancy direction
# (4), 20 changes and the runs unmoved, the telemetry, stand-in and two row counts (4), the three
# control checks, the writer, and the check's own runs removed.
CHECKS = 159

AC_124 = (
    "the purpose's comparison",
    "the request hash's comparison",
    "the post-hook message's comparison",
    "the stage's comparison",
    "the call hash's comparison",
    "the needs-approval comparison",
    "the divergence on a model call the record does not have, on the run whose budget is raised",
    "the model answer's substitution, in order",
    "the recorded decision's substitution",
    "the stored result's substitution",
    "the budget's charge from model calls",
    "the budget's charge from workspace commands",
    "the budget's charge from children's spend",
    "the end's comparison",
    "the compactor's reset at a stored `RunResumed`",
    "the re-ask count's reset at a stored `RunResumed`",
    "the lost-workspace notice at a stored `RunResumed`",
    "the skipping of superseded answers",
    "the routing of the re-run's writes away from the store",
    "the suppression of telemetry",
    "the rebuild's result rule",
    "its usage and cost rule",
    "its end rule",
    "its approval rule",
    "its key rule",
    "its turn rule",
    "its setup rule",
    "the rebuild's snapshot read",
    "the `in-memory store` refusal",
    "the `not ended` refusal",
    "the `not recorded` refusal for a model call without a usable row (none, or a null `event_seq`)",
    "the `not recorded` refusal for a null request hash",
    "the `not recorded` refusal for a missing stage",
    "the `not recorded` refusal for a missing terminal event",
    "the `child` refusal, on the named child run",
    "the `plan` refusal, on the named plan run",
    "the `budget_lease` refusal, on the named lease run",
    "the `mcp` refusal, on the named MCP run",
    "the tenancy predicate on rebuilding",
    "the tenancy predicate on re-running",
)


def _example(*args, python=(sys.executable,), timeout=3600) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    if "--offline" not in args:
        env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([*python, str(EXAMPLE), *args], cwd=REPO, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _failed(out: str) -> list[str]:
    return [line[len("[FAIL] "):].split(" -- ")[0] for line in out.splitlines() if line.startswith("[FAIL]")]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Example 53's runs, built once on FakeProvider; every row of its tenancies removed after."""
    manifest = tmp_path_factory.mktemp("ex53") / "manifest.json"
    done = _example("--build", str(manifest), "--seed", "7")
    try:
        assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-3000:]
        yield manifest
    finally:
        if manifest.exists():
            gone = _example("--remove", str(manifest))
            assert gone.returncode == 0, gone.stdout[-3000:] + gone.stderr[-3000:]


# =================================================================================================
# FR-215 on FakeProvider
# =================================================================================================


def test_example_53_offline_shows_the_in_memory_refusal_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("[PASS]") == 1 and "[FAIL]" not in done.stdout, done.stdout


@needs_db
def test_example_53_holds_every_check(built):
    done = _example("--check", str(built))
    assert done.returncode == 0 and not _failed(done.stdout), done.stdout[-6000:] + done.stderr[-3000:]
    assert done.stdout.count("[PASS]") == CHECKS, done.stdout


def test_the_removals_are_ac_124s_subjects_each_once():
    assert len(AC_124) == 40 and tuple(removals.REMOVALS) == AC_124


def test_every_removal_still_matches_the_code_it_removes(monkeypatch):
    """A removal whose text the code no longer holds would test nothing: each applies, exactly."""
    for subject in [*removals.REMOVALS, *removals.HALVES]:
        with monkeypatch.context() as patched:
            removals.apply(patched, subject)


@needs_db
@pytest.mark.parametrize("subject", [*AC_124, *removals.HALVES])
def test_without_its_subject_the_check_it_guards_fails(built, subject):
    """Each check the subject guards fails -- each branch's, where it has branches -- and so does each
    half of a subject made of two lines, alone."""
    done = _example("--check", str(built), python=removals.launcher(subject))
    failed = _failed(done.stdout)
    unfailed = [p for p in removals.guarded(subject) if not any(re.search(p, name) for name in failed)]
    assert done.returncode == 1 and not unfailed, (
        f"{subject}: no failure matches {unfailed} among {failed}\n" + done.stdout[-3000:] + done.stderr[-3000:])


def test_example_53_is_listed_for_the_distribution():
    from tests.test_distribution import EXPECTED_EXAMPLES

    assert {"52_replay.py", "53_replay_contention.py"} <= EXPECTED_EXAMPLES


# =================================================================================================
# On Docker, before review
# =================================================================================================


@pytest.mark.docker
@pytest.mark.parametrize("run", range(10))
def test_on_docker_example_53_holds_every_check(run):
    done = _example("--postgres", "--docker", "--seed", str(530 + run), timeout=7200)
    assert done.returncode == 0 and not _failed(done.stdout), done.stdout[-6000:] + done.stderr[-3000:]
    assert done.stdout.count("[PASS]") == CHECKS + 1, done.stdout  # and its rows removed
