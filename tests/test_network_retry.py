"""M66 (owner, 2026-12-19): tests/network_retry.py retries a network failure once, visibly, and
nothing else. Each case runs in a pytest session of its own (`-p network_retry`), outside this
suite's conftest, so the hook is observed doing what the gates rely on: what ran, how often, and
what the session printed."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent

CASES = '''
import pytest
from pathlib import Path

HERE = Path(__file__).parent


def attempt(name):
    """Counts this test's attempts in a file beside it, and returns which attempt this is."""
    counter = HERE / name
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    return n


def test_gateway_blip(retry_reported):
    if attempt("gateway_blip") == 1:
        raise AssertionError("ModelProviderUnavailable: upstream connect error")


def test_dns_blip():
    if attempt("dns_blip") == 1:
        raise AssertionError("SYN-1: the refusals recorded were ['not_listed', 'unresolved']")


def test_gateway_down_for_good():
    attempt("gateway_down")
    raise AssertionError("ModelProviderUnavailable: connection refused")


def test_a_code_fault():
    attempt("code_fault")
    raise AssertionError("expected 3 echo calls, got 2")


def test_unresolved_said_some_other_way():
    attempt("other_unresolved")
    raise AssertionError("the plan is unresolved")


@pytest.fixture
def breaks_on_teardown():
    yield
    raise RuntimeError("teardown fault")


def test_network_failure_with_a_teardown_fault(breaks_on_teardown):
    attempt("teardown_fault")
    raise AssertionError("ModelTimeout: no answer in 60 s")


@pytest.fixture
def fresh():
    return []


async def test_fresh_fixtures_on_the_second_attempt(fresh):
    assert fresh == [], "the second attempt was given the first attempt's fixture"
    fresh.append(1)
    if attempt("fresh") == 1:
        raise AssertionError("ModelRateLimited: slow down")


def test_a_retry_made_inside_a_test(retry_reported):
    attempt("inside")
    retry_reported("the first attempt failed at the model boundary")
'''


def run_cases(tmp_path):
    (tmp_path / "test_cases.py").write_text(CASES, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(TESTS)}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "network_retry", "-p", "no:cacheprovider", "-q",
         "-rA", "test_cases.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    attempts = {p.name: int(p.read_text()) for p in tmp_path.iterdir() if p.is_file() and p.suffix == ""}
    return done, attempts


def test_a_network_failure_runs_once_more_visibly_and_nothing_else_does(tmp_path):
    done, attempts = run_cases(tmp_path)
    out = done.stdout

    assert attempts == {
        "gateway_blip": 2, "dns_blip": 2, "gateway_down": 2, "fresh": 2,
        "code_fault": 1, "other_unresolved": 1, "teardown_fault": 1, "inside": 1,
    }, out
    # A blip that clears passes; a cause that persists fails; a fault in the code is reported.
    for name in ("test_gateway_blip", "test_dns_blip", "test_fresh_fixtures_on_the_second_attempt",
                 "test_a_retry_made_inside_a_test"):
        assert f"PASSED test_cases.py::{name}" in out, out
    for name in ("test_gateway_down_for_good", "test_a_code_fault", "test_unresolved_said_some_other_way",
                 "test_network_failure_with_a_teardown_fault"):
        assert f"FAILED test_cases.py::{name}" in out, out
    assert done.returncode == 1, out

    # Every retry is listed at the end, with its cause, and only retries are.
    section = out[out.index("RETRIED after a network failure"):]
    listed = sorted(line for line in section.splitlines() if line.startswith("RETRIED test_cases.py::"))
    assert listed == sorted([
        "RETRIED test_cases.py::test_gateway_blip: ModelProviderUnavailable: ",
        "RETRIED test_cases.py::test_dns_blip: the refusals recorded were ['not_listed', 'unresolved'",
        "RETRIED test_cases.py::test_gateway_down_for_good: ModelProviderUnavailable: ",
        "RETRIED test_cases.py::test_fresh_fixtures_on_the_second_attempt: ModelRateLimited: ",
        "RETRIED test_cases.py::test_a_retry_made_inside_a_test: the first attempt failed at the model boundary",
    ]), out


def test_a_session_with_no_retry_prints_no_retry_section(tmp_path):
    (tmp_path / "test_cases.py").write_text("def test_fine():\n    pass\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(TESTS)}
    done = subprocess.run([sys.executable, "-m", "pytest", "-p", "network_retry", "-p", "no:cacheprovider",
                           "-q", "test_cases.py"], cwd=tmp_path, env=env, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stdout
    assert "RETRIED" not in done.stdout, done.stdout
