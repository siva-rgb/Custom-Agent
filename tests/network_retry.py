"""One retry for a test that failed only because the network did (M66, owner 2026-12-19).

Six gate runs of M66 failed on outside causes alone -- a Wi-Fi drop left example.com unresolved,
the live gateway reset a connection -- while every offline test passed. So a test whose call fails
with a recognised network cause runs once more, and every retry is listed at the end of the
session under "RETRIED after a network failure". A fault in the code fails both attempts and is
reported as it is; a test that fails for any other reason, or in its setup or teardown, is never
retried. The conftest imports these hooks; tests/test_network_retry.py loads this module into a
pytest run of its own with `-p network_retry` to prove each of those.
"""

from __future__ import annotations

import re

import pytest
from _pytest.runner import runtestprotocol

# The live gateway unavailable, rate-limiting or timing out (the transient ModelError classes, as a
# run reports them: "ClassName: message"), or a real DNS name left unresolved by an egress proxy.
NETWORK_FAILURE = re.compile(
    r"\b(ModelProviderUnavailable|ModelRateLimited|ModelTimeout): "
    r"|the refusals recorded were \[[^\]]*'unresolved'"
)
RETRIED: list[str] = []


def network_failure(reports) -> str | None:
    """The network cause the call failed with, or None: only the call failed, and for that."""
    if any(r.failed for r in reports if r.when != "call"):
        return None
    for report in reports:
        if report.when == "call" and report.failed:
            found = NETWORK_FAILURE.search(str(report.longrepr))
            return found.group(0) if found else None
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
    reports = runtestprotocol(item, nextitem=nextitem, log=False)
    reason = network_failure(reports)
    if reason:
        RETRIED.append(f"{item.nodeid}: {reason}")
        # runtestprotocol gives a re-run item fresh fixtures itself (test_network_retry's `fresh` case)
        reports = runtestprotocol(item, nextitem=nextitem, log=False)
    for report in reports:
        item.ihook.pytest_runtest_logreport(report=report)
    item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
    return True


@pytest.fixture
def retry_reported(request):
    """A retry a test makes itself (the live golden eval retries its own run), listed with the rest."""
    return lambda reason: RETRIED.append(f"{request.node.nodeid}: {reason}")


def pytest_terminal_summary(terminalreporter):
    if RETRIED:
        terminalreporter.section("RETRIED after a network failure")
        for line in RETRIED:
            terminalreporter.write_line(f"RETRIED {line}")
