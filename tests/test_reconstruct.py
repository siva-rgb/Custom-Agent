"""FR-208 to FR-210 (M62): a stored run rebuilt turn by turn and checked against its stored state.

Each test builds runs in this file's own tenancies (`SYN-m62r`, `SYN-m62o`, used by nothing else), and
the fixture removes every run of those tenancies afterwards. The rule tests use synthetic rows of the
shapes the SDK writes and touch no database.
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from agentsdk import RunConfig, Runner
from agentsdk.config import normalise_database_url
from agentsdk.errors import RunNotFound, RunNotReplayable
from agentsdk.tools import ApprovalPolicy
from tests.test_crash_recovery import APPROVER, REGISTRY, Script, agent, plain, runner_for

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER = "SYN-m62r", "p-m62r", "SYN-m62o"
pytestmark = pytest.mark.skipif(not DSN, reason="needs Postgres")


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", ([TENANT, OTHER],))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("interruptions", "standing_decisions", "workspace_commands"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
        for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


def runner(tools, script):
    return runner_for(tools, script)


def config(tenant=TENANT):
    return RunConfig(tenant_id=tenant, project_id=PROJECT, max_turns=6)


def counts():
    with psycopg.connect(DSN) as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("runs", "messages", "run_events", "interruptions", "interruption_decisions",
                          "paused_turns", "execution_manifests")}


async def test_a_plain_run_and_tool_turns_rebuild_with_no_discrepancy():
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True), plain("c", ran)]
    script = Script([("a", "c0"), ("b", "c1")], [("c", "c2")])
    async with runner(tools, script) as r:
        result = await r.run(agent("a", "b", "c"), "go", config())
        before = counts()
        record = await r.reconstruct(result.run_id, TENANT, PROJECT)
    assert counts() == before, "a rebuild wrote"
    assert [t.message["sequence_no"] is not None for t in record.turns if t.message] and len(record.turns) == 3
    assert [[c.call["id"] for c in t.calls] for t in record.turns] == [["c0", "c1"], ["c2"], []]
    assert all(c.result is not None and len(c.tool_called) == 1 for t in record.turns for c in t.calls)
    report = record.check()
    assert report.discrepancies == [], report.discrepancies
    for rule in ("results", "usage", "cost", "end", "keys", "turns", "setup"):
        assert report.examined.get(rule, 0) > 0, (rule, report.examined)


async def test_a_decided_approval_is_placed_and_judged():
    ran = []
    tools = [plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    async with runner(tools, Script([("ask", "c0")])) as r:
        handle = await r.start(agent("ask"), "go", config())
        import asyncio

        for _ in range(200):
            views = await r.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)
            if views and views[0].waiting:
                break
            await asyncio.sleep(0.05)
        await r.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        await handle.result()
        record = await r.reconstruct(handle.run_id, TENANT, PROJECT)
    [call] = record.turns[0].calls
    assert len(call.interruptions) == 1 and call.interruptions[0]["decision"]["decision"] == "approve"
    report = record.check()
    assert report.discrepancies == [] and report.examined.get("approvals") == 1, report


async def test_an_altered_result_is_reported_by_the_rule_that_names_it():
    ran = []
    async with runner([plain("a", ran)], Script([("a", "c0")])) as r:
        result = await r.run(agent("a"), "go", config())
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute("UPDATE runs SET prompt_tokens = prompt_tokens + 1 WHERE run_id = %s", (result.run_id,))
        report = (await r.reconstruct(result.run_id, TENANT, PROJECT)).check()
    assert [d.subject for d in report.discrepancies] == ["usage: prompt_tokens"], report.discrepancies


async def test_another_tenancys_run_raises_run_not_found_naming_nothing():
    async with runner([], Script()) as r:
        result = await r.run(agent(), "go", config(OTHER))
        with pytest.raises(RunNotFound) as caught:
            await r.reconstruct(result.run_id, TENANT, PROJECT)
    assert result.run_id not in str(caught.value) and OTHER not in str(caught.value)


async def test_the_in_memory_store_is_refused():
    r = Runner({"m": Script()}, model_registry=REGISTRY)
    with pytest.raises(RunNotReplayable) as caught:
        await r.reconstruct("00000000-0000-0000-0000-000000000000", TENANT, PROJECT)
    assert caught.value.reason == "in-memory store"


async def test_a_rebuild_reads_one_snapshot(monkeypatch):
    """FR-208: a message committed by another connection after the rebuild's first read is not seen by
    it, and is by a fresh rebuild. The barrier fires exactly once."""
    import uuid

    from agentsdk import postgres

    async with runner([], Script()) as r:
        result = await r.run(agent(), "go", config())
        real, fired = postgres._checkout, []

        def commit_a_message():
            with psycopg.connect(DSN, autocommit=True) as other:
                other.execute(
                    "INSERT INTO messages (message_id, run_id, tenant_id, project_id, sequence_no, role, content)"
                    " SELECT %s, %s, %s, %s, max(sequence_no) + 1, 'user', 'late' FROM messages WHERE run_id = %s",
                    (str(uuid.uuid4()), result.run_id, TENANT, PROJECT, result.run_id))

        class Proxy:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def execute(self, sql, *args, **kwargs):
                found = self._conn.execute(sql, *args, **kwargs)
                if str(sql).startswith("SELECT r.status") and not fired:
                    fired.append(1)
                    commit_a_message()
                return found

        class Wrapped:
            def __init__(self, dsn):
                self._cm = real(dsn)

            def __enter__(self):
                return Proxy(self._cm.__enter__())

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        monkeypatch.setattr(postgres, "_checkout", Wrapped)
        first = await r.reconstruct(result.run_id, TENANT, PROJECT)
        monkeypatch.setattr(postgres, "_checkout", real)
        fresh = await r.reconstruct(result.run_id, TENANT, PROJECT)
    assert fired == [1], "the barrier never fired"
    assert "late" not in [m["content"] for m in first.messages], "the rebuild saw a write after its snapshot"
    assert "late" in [m["content"] for m in fresh.messages]


# --- FR-210: example 51 ----------------------------------------------------------------------------------

EXAMPLE = Path(__file__).resolve().parent.parent / "scripts" / "51_reconstruct.py"
# 7 crash points built, 29 kinds rebuilt (5 plan nodes among them), the rules over the set, 11 alterations,
# the snapshot, the other tenancy, the row counts, the removal.
EXAMPLE_CHECKS = 53


def _example(*args, env_extra=None, timeout=1800):
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, str(EXAMPLE), *args], cwd=EXAMPLE.parent.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def test_example_51_offline_shows_the_in_memory_refusal_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("[PASS]") == 1 and "[FAIL]" not in done.stdout, done.stdout


def test_example_51_on_postgres_holds_every_check():
    done = _example("--postgres", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]})
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "[FAIL]" not in done.stdout and done.stdout.count("[PASS]") == EXAMPLE_CHECKS, done.stdout


# --- Each rule branch, on stored rows built to need it (pre-review: each fails without its branch) ---

RUN = "00000000-0000-4000-8000-000000000001"


def model_called(turn, names, cost="0.01", usage=5):
    return {"event_type": "ModelCalled", "payload": {
        "turn": turn, "tool_calls": names, "stop_reason": "tool_calls" if names else "end_turn",
        "usage": {"prompt_tokens": usage}, "cost_usd": cost}}


def numbered(events):
    for n, event in enumerate(events, 1):
        event["sequence_no"] = n
        event.setdefault("tool_call_id", None)
    return events


def raw_run(status="completed", results=None, cost="0.01", parent=None, interruptions=(), extra_events=(),
            terminal=True, started_at="t"):
    """The rows `run_record` returns for one tool turn (call c0 of tool a) and a final answer."""
    from decimal import Decimal

    from agentsdk.executor import idempotency_key

    results = [{"tool_call_id": "c0", "content": "ok", "is_error": False}] if results is None else results
    events = [{"event_type": "RunStarted", "payload": {}}, model_called(1, ["a"], cost)]
    events.append({"event_type": "ToolCalled", "payload": {"tool_call_id": "c0", "started_at": started_at,
                                                           "idempotency_key": idempotency_key(RUN, 2, 0)}})
    events += [dict(e) for e in extra_events] + [model_called(2, [], cost)]
    if terminal:
        kind = {"completed": "RunCompleted", "failed": "RunFailed"}.get(status, "RunCancelled")
        events.append({"event_type": kind, "payload": {"status": status}})
    messages = [{"sequence_no": 1, "role": "user", "content": "go", "tool_calls": [], "tool_results": []},
                {"sequence_no": 2, "role": "assistant", "content": "",
                 "tool_calls": [{"id": "c0", "name": "a", "arguments": {}}], "tool_results": []},
                {"sequence_no": 3, "role": "tool", "content": None, "tool_calls": [], "tool_results": results},
                {"sequence_no": 4, "role": "assistant", "content": "done", "tool_calls": [], "tool_results": []}]
    return {"run_id": RUN, "tenant_id": TENANT, "project_id": PROJECT, "status": status, "owner": None,
            "lease_expires_at": None, "parent_run_id": parent, "usage": {"prompt_tokens": 10},
            "cost_usd": None if cost is None else str(Decimal(cost) * 2), "manifest": {"run_id": RUN},
            "messages": messages, "events": numbered(events), "interruptions": list(interruptions),
            "commands": [], "paused_turn": None, "children": [], "plans": [], "nodes": []}


def subjects(raw):
    from agentsdk.replay import build

    return [d.subject for d in build(raw).check().discrepancies]


def approval(decision):
    item = {"interruption_id": "i1", "kind": "tool_approval", "tool_call_id": "c0"}
    return [{"interruption": item, "decision": None if decision is None else {"decision": decision}}]


ASKED = [{"event_type": "ApprovalRequested", "payload": {"interruption": "i1", "tool_call_id": "c0"}}]  # loop.py's


def test_the_clean_rows_have_no_discrepancy():
    assert subjects(raw_run()) == []


def test_command_costs_count_and_a_null_one_counts_zero():
    from decimal import Decimal

    commands = [{"event_type": "WorkspaceCommandEnded", "payload": {"tool_call_id": "c0", "cost_usd": "0.005"}},
                {"event_type": "WorkspaceCommandEnded", "payload": {"tool_call_id": "c0", "cost_usd": None}}]
    raw = raw_run(extra_events=commands)
    raw["cost_usd"] = str(Decimal(raw["cost_usd"]) + Decimal("0.005"))
    assert subjects(raw) == [], "a command's cost was not counted, or a null one not counted as zero"
    raw["cost_usd"] = str(Decimal(raw["cost_usd"]) + Decimal("1"))
    assert subjects(raw) == ["cost_usd"], "a null command cost stopped the cost rule from comparing"


def test_a_null_model_cost_exempts_the_cost_rule():
    raw = raw_run(cost=None)
    raw["cost_usd"] = "1"
    assert subjects(raw) == []


def test_a_terminal_event_whose_status_disagrees_is_reported():
    raw = raw_run()
    raw["status"] = "failed"
    assert subjects(raw) == ["end: status"]


def test_a_rejected_call_that_did_not_run_is_clean_and_one_that_ran_is_reported():
    assert subjects(raw_run(started_at=None, extra_events=ASKED, interruptions=approval("reject"))) == []
    assert subjects(raw_run(extra_events=ASKED, interruptions=approval("reject"))) == ["approvals: call c0 ran"]


def test_a_pending_interruption_of_an_ended_run_is_reported():
    assert subjects(raw_run(started_at=None, extra_events=ASKED, interruptions=approval(None))) == [
        "approvals: pending i1"]


def test_a_call_is_judged_by_its_result_source_when_no_tool_called_is_stored():
    from agentsdk.replay import build

    rejected = [{"tool_call_id": "c0", "content": "no", "is_error": True,
                 "provenance": {"source_uri": "urn:agentsdk:decision:x"}}]
    raw = raw_run(results=rejected, extra_events=ASKED, interruptions=approval("reject"))
    raw["events"] = numbered([e for e in raw["events"] if e["event_type"] != "ToolCalled"])
    report = build(raw).check()
    assert report.discrepancies == [] and report.examined.get("approvals") == 1, report


def test_a_wrong_key_alone_is_reported():
    raw = raw_run()
    next(e for e in raw["events"] if e["event_type"] == "ToolCalled")["payload"]["idempotency_key"] = "wrong"
    assert subjects(raw) == ["keys: call c0"]


def test_a_tool_called_matching_no_call_is_reported():
    stray = [{"event_type": "ToolCalled", "payload": {"tool_call_id": "zz", "started_at": "t"}}]
    assert subjects(raw_run(extra_events=stray)) == ["keys: ToolCalled zz matches no call"]


def test_an_orchestrators_criterion_tool_called_is_exempt_and_counted():
    from agentsdk.replay import build

    criterion = [{"event_type": "ToolCalled", "payload": {"tool_call_id": "criterion-1", "started_at": "t"}}]
    raw = raw_run(extra_events=criterion)
    assert subjects(raw) == ["keys: ToolCalled criterion-1 matches no call"], "exempted in a run with no plan"
    raw["plans"] = [{"version": 1}]
    report = build(raw).check()
    assert report.discrepancies == [] and report.exempted.get("skip:criterion ToolCalled") == 1, report


def test_only_the_last_assistant_message_of_a_failed_run_is_exempt():
    raw = raw_run(status="failed", results=[])
    raw["messages"] = raw["messages"][:2]  # failed after its calls were issued: its last message
    raw["events"] = numbered([raw["events"][0], raw["events"][1], raw["events"][-1]])
    raw["cost_usd"], raw["usage"] = "0.01", {"prompt_tokens": 5}
    assert subjects(raw) == []
    assert "results: turn of message 2" in subjects(raw_run(status="failed", results=[]))


def test_an_unfinished_stop_reason_exempts_its_turn():
    raw = raw_run(results=[])
    raw["events"] = numbered([e for e in raw["events"] if e["event_type"] != "ToolCalled"])
    raw["events"][1]["payload"]["stop_reason"] = "max_tokens"
    assert subjects(raw) == []


def test_an_orphan_child_is_exempt_from_usage_and_end():
    raw = raw_run(status="cancelled", parent="00000000-0000-4000-8000-000000000009", terminal=False)
    raw["usage"], raw["cost_usd"] = {"prompt_tokens": 0}, "0"  # its row holds none of its calls' usage
    assert subjects(raw) == []
    raw["parent_run_id"] = None  # the same rows of a top-level run: reported
    assert "usage: prompt_tokens" in subjects(raw)


def test_a_billed_call_with_no_model_called_is_exempt_from_usage_and_a_stored_one_is_checked():
    from agentsdk.replay import build

    raw = raw_run(status="failed")
    raw["messages"] = raw["messages"][:3]  # the hook raised on the last call: its message never stored
    raw["usage"] = {"prompt_tokens": 1}  # and its ModelCalled stored alone (the usual case): checked
    assert subjects(raw) == ["usage: prompt_tokens"]
    raw["events"] = numbered([e for e in raw["events"] if e["payload"].get("turn") != 2])  # its write swallowed
    raw["usage"] = {"prompt_tokens": 10}  # the row counts a call no event holds (owner, M62 r1 N1)
    report = build(raw).check()
    assert report.discrepancies == [] and report.exempted.get("usage") == 1, report
    raw["status"] = "completed"
    raw["events"][-1]["payload"]["status"] = "completed"
    raw["events"][-1]["event_type"] = "RunCompleted"
    assert "usage: prompt_tokens" in subjects(raw), "a completed run is never exempt"


def test_an_orphan_childs_earlier_message_missing_a_result_is_reported():
    raw = raw_run(status="cancelled", parent="00000000-0000-4000-8000-000000000009", terminal=False, results=[])
    assert subjects(raw) == ["results: turn of message 2"]


def test_a_stray_result_after_a_message_without_calls_is_reported():
    raw = raw_run()
    raw["messages"].append({"sequence_no": 5, "role": "tool", "content": None, "tool_calls": [],
                            "tool_results": [{"tool_call_id": "c9", "content": "x", "is_error": False}]})
    assert subjects(raw) == ["results: turn of message 4"]


def test_a_call_whose_message_was_never_stored_before_a_resume_is_left_without_it():
    from agentsdk.replay import build

    raw = raw_run()
    crashed = model_called(1, ["a"], cost="0")
    rest = raw["events"][1:]
    for event in rest:
        if event["event_type"] == "ModelCalled":
            event["payload"]["turn"] += 1
    raw["events"] = numbered([raw["events"][0], crashed, {"event_type": "RunResumed", "payload": {}}] + rest)
    record = build(raw)
    assert record.turns[0].message is None and record.turns[1].message["sequence_no"] == 2
    raw["usage"] = {"prompt_tokens": 15}  # the crashed call was billed too
    assert subjects(raw) == []


async def test_the_rebuild_transaction_is_read_only_and_the_counter_sees_a_control_write(monkeypatch):
    from agentsdk import postgres

    async with runner([], Script()) as r:
        result = await r.run(agent(), "go", config())
        real, seen = postgres._checkout, []

        class Proxy:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def execute(self, sql, *args, **kwargs):
                found = self._conn.execute(sql, *args, **kwargs)
                if str(sql).startswith("SELECT r.status") and not seen:
                    seen.append(self._conn.execute("SHOW transaction_read_only").fetchone()[0])
                return found

        class Wrapped:
            def __init__(self, dsn):
                self._cm = real(dsn)

            def __enter__(self):
                return Proxy(self._cm.__enter__())

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        monkeypatch.setattr(postgres, "_checkout", Wrapped)
        await r.reconstruct(result.run_id, TENANT, PROJECT)
        monkeypatch.setattr(postgres, "_checkout", real)
        before = counts()
        with psycopg.connect(DSN, autocommit=True) as conn:  # the control: a write the counter must see
            conn.execute("INSERT INTO messages (message_id, run_id, tenant_id, project_id, sequence_no, role, content)"
                         " SELECT gen_random_uuid(), %s, %s, %s, max(sequence_no) + 1, 'user', 'x'"
                         " FROM messages WHERE run_id = %s", (result.run_id, TENANT, PROJECT, result.run_id))
        after = counts()
    assert seen == ["on"], f"the rebuild's transaction was not read-only: {seen}"
    assert after["messages"] == before["messages"] + 1, "the row counter did not see a control write"


# --- M62 round 1's repairs, each on stored rows of the shape the SDK writes (each fails without its repair) ---


def message(seq, role, content="", calls=(), results=()):
    return {"sequence_no": seq, "role": role, "content": content,
            "tool_calls": [{"id": i, "name": n, "arguments": {}} for i, n in calls], "tool_results": list(results)}


def rows(events, messages, status, usage, cost, **extra):
    raw = {"run_id": RUN, "tenant_id": TENANT, "project_id": PROJECT, "status": status, "owner": None,
           "lease_expires_at": None, "parent_run_id": None, "usage": {"prompt_tokens": usage}, "cost_usd": cost,
           "manifest": {"run_id": RUN}, "messages": messages, "events": numbered(events), "interruptions": [],
           "commands": [], "paused_turn": None, "children": [], "plans": [], "nodes": []}
    raw.update(extra)
    return raw


def tool_called(call_id, seq, position=0, started_at="t"):
    from agentsdk.executor import idempotency_key

    return {"event_type": "ToolCalled", "payload": {"tool_call_id": call_id, "started_at": started_at,
                                                    "idempotency_key": idempotency_key(RUN, seq, position)}}


FAILED = {"event_type": "RunFailed", "payload": {"status": "failed"}}
DONE = {"event_type": "RunCompleted", "payload": {"status": "completed"}}
OK = [{"tool_call_id": "c0", "content": "ok", "is_error": False}]


def test_a_halt_after_a_re_ask_leaves_only_the_halted_call_without_a_message():
    from agentsdk.replay import build

    raw = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, []), model_called(2, []), FAILED],
               [message(1, "user", "go"), message(2, "assistant", "not json"), message(3, "user", "re-ask")],
               "failed", 10, "0.02")
    record = build(raw)
    assert [t.message and t.message["sequence_no"] for t in record.turns] == [2, None]
    assert [m["sequence_no"] for m in record.turns[0].user_messages] == [3]
    assert record.check().discrepancies == []


def test_a_recovered_call_then_a_halt_keeps_the_message_with_its_own_call():
    from agentsdk.replay import build

    raw = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, ["a"]),
                {"event_type": "RunResumed", "payload": {}}, tool_called("c0", 2, started_at=None),
                {"event_type": "ToolOutcomeUnknown", "payload": {"tool_call_id": "c0"}}, model_called(2, []), FAILED],
               [message(1, "user", "go"), message(2, "assistant", calls=[("c0", "a")]), message(3, "tool", results=OK)],
               "failed", 10, "0.02")
    record = build(raw)
    assert [t.message and t.message["sequence_no"] for t in record.turns] == [2, None]
    report = record.check()
    assert report.discrepancies == [] and report.examined.get("keys") == 1, report


def two_approved_turns(decided=True):
    events = [{"event_type": "RunStarted", "payload": {}}]
    interruptions = []
    for n, seq in ((1, 2), (2, 4)):
        events += [model_called(n, ["ask"]),
                   {"event_type": "ApprovalRequested", "payload": {"interruption": f"i{n}", "tool_call_id": "c0"}},
                   {"event_type": "ApprovalDecided", "payload": {"interruption": f"i{n}", "tool_call_id": "c0"}},
                   tool_called("c0", seq)]
        interruptions.append({"interruption": {"interruption_id": f"i{n}", "kind": "tool_approval",
                                               "tool_call_id": "c0"},
                              "decision": {"decision": "approve"} if decided else None})
    events += [model_called(3, []), DONE]
    messages = [message(1, "user", "go"), message(2, "assistant", calls=[("c0", "ask")]), message(3, "tool", results=OK),
                message(4, "assistant", calls=[("c0", "ask")]), message(5, "tool", results=OK),
                message(6, "assistant", "done")]
    return rows(events, messages, "completed", 15, "0.03", interruptions=interruptions)


def test_approvals_are_placed_by_the_events_that_name_them_and_a_missing_decision_is_reported():
    from agentsdk.replay import build

    record = build(two_approved_turns())
    assert [len(c.interruptions) for t in record.turns for c in t.calls] == [1, 1]
    report = record.check()
    assert report.discrepancies == [] and report.examined.get("approvals") == 2, report
    assert not any(k.startswith("skip:") for k in report.exempted), report.exempted
    assert subjects(two_approved_turns(decided=False)) == ["approvals: call c0 ran"] * 2


def test_a_childs_approval_event_in_its_parents_stream_is_skipped_and_counted():
    from agentsdk.replay import build

    child = [{"event_type": "ApprovalRequested", "payload": {"interruption": "child-1", "tool_call_id": "x"}}]
    report = build(raw_run(extra_events=child)).check()
    assert report.discrepancies == [] and report.exempted.get("skip:child approval event") == 1, report


def test_an_input_request_whose_call_id_repeats_across_turns_is_a_counted_skip():
    from agentsdk.replay import build

    raw = two_approved_turns()
    raw["events"] = numbered([e for e in raw["events"] if not e["event_type"].startswith("Approval")])
    raw["interruptions"] = [{"interruption": {"interruption_id": "q1", "kind": "input", "tool_call_id": "c0"},
                             "decision": None}]
    record = build(raw)
    assert all(not c.interruptions for t in record.turns for c in t.calls)
    assert record.check().exempted.get("skip:interruption") == 1


def test_an_unmatched_command_is_a_counted_skip_and_a_matched_one_joins_its_call():
    from agentsdk.replay import build

    raw = raw_run()
    raw["commands"] = [{"tool_call_id": "c0", "command_id": "k1"}, {"tool_call_id": "nope", "command_id": "k2"}]
    record = build(raw)
    assert [c["command_id"] for c in record.turns[0].calls[0].commands] == ["k1"]
    assert record.check().exempted.get("skip:unmatched command") == 1


def test_a_tool_called_in_a_turn_with_no_message_or_before_any_model_call_is_reported():
    halted = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, ["a"]), tool_called("zz", 9), FAILED],
                  [message(1, "user", "go")], "failed", 5, "0.01")
    assert subjects(halted) == ["keys: ToolCalled zz matches no call"]
    early = raw_run()
    early["events"] = numbered([early["events"][0], tool_called("yy", 9)] + early["events"][1:])
    assert subjects(early) == ["keys: ToolCalled yy matches no call"]


def test_an_open_turn_carries_its_turn_record_and_is_exempt_from_results():
    from agentsdk.replay import build

    raw = raw_run(status="running", results=[], terminal=False)
    raw["messages"], raw["paused_turn"] = raw["messages"][:2], {"sequence_no": 2}
    raw["events"] = numbered(raw["events"][:3])
    record = build(raw)
    assert record.turns[0].turn_record == {"sequence_no": 2}
    report = record.check()
    assert report.discrepancies == [] and report.exempted.get("results") == 1, report
    assert report.exempted.get("end") == 1, "a running run's end is counted exempt"


def test_a_null_cost_is_counted_exempt():
    from agentsdk.replay import build

    raw = raw_run()
    raw["cost_usd"] = None
    report = build(raw).check()
    assert report.discrepancies == [] and report.exempted.get("cost") == 1 and "cost" not in report.examined


def test_a_running_row_with_a_terminal_event_is_exempt_only():
    from agentsdk.replay import build

    raw = raw_run()
    raw["status"] = "running"
    report = build(raw).check()
    assert report.exempted.get("end") == 1 and "end" not in report.examined, report


def test_a_terminal_event_without_a_status_is_judged_by_its_type():
    raw = raw_run(status="failed")
    raw["events"][-1]["payload"] = {}
    assert subjects(raw) == []
    raw["status"] = "cancelled"
    assert subjects(raw) == ["end: status"]


def test_records_written_before_a_field_existed_are_counted_never_raised_or_reported():
    from agentsdk.replay import build

    raw = raw_run()
    for event in raw["events"]:
        event["payload"].pop("turn", None)
    raw["usage"] = {"prompt_tokens": None}
    report = build(raw).check()
    assert report.discrepancies == [], report.discrepancies
    assert report.exempted.get("turns") == 1 and report.exempted.get("usage: column") == 1, report.exempted


def test_a_rewritten_turn_followed_by_another_model_call_is_paired_by_order_and_counted():
    from agentsdk.replay import build

    raw = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, ["a"]), model_called(2, []), FAILED],
               [message(1, "user", "go"), message(2, "assistant", "rewritten"), message(3, "user", "re-ask")],
               "failed", 10, "0.02")
    record = build(raw)
    assert [t.message and t.message["sequence_no"] for t in record.turns] == [2, None]
    report = record.check()
    assert report.discrepancies == [] and report.exempted.get("skip:pairing") == 1, report


def test_a_halt_whose_model_called_is_stored_has_its_usage_checked():
    raw = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, []), FAILED],
               [message(1, "user", "go")], "failed", 5, "0.01")
    assert subjects(raw) == []
    raw["usage"] = {"prompt_tokens": 12}  # more than its one stored call: reported, not exempt
    assert subjects(raw) == ["usage: prompt_tokens"]


def test_a_failed_runs_usage_below_its_events_is_reported():
    raw = raw_run(status="failed")
    raw["usage"] = {"prompt_tokens": 3}  # less than its stored calls: no billed call is missing an event
    assert subjects(raw) == ["usage: prompt_tokens"]


# --- M62 round 2's repairs (each fails without its repair) ---

RESUMED = {"event_type": "RunResumed", "payload": {}}


def test_a_halted_call_killed_and_recovered_with_the_same_calls_is_a_counted_pairing_skip():
    """F1: two same-named calls, a resume between them, one message, and no event saying whose it is:
    paired by order and counted, never paired silently. Control: the call's own ToolCalled decides it."""
    from agentsdk.replay import build

    raw = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, []), RESUMED, model_called(2, []), DONE],
               [message(1, "user", "go"), message(2, "assistant", "done")], "completed", 10, "0.02")
    report = build(raw).check()
    assert report.exempted.get("skip:pairing") == 1, report.exempted
    decided = rows([{"event_type": "RunStarted", "payload": {}}, model_called(1, ["a"]), RESUMED,
                    tool_called("c0", 2), model_called(2, ["a"]), FAILED],
                   [message(1, "user", "go"), message(2, "assistant", calls=[("c0", "a")]),
                    message(3, "tool", results=OK)], "failed", 10, "0.02")
    record = build(decided)
    assert [t.message and t.message["sequence_no"] for t in record.turns] == [2, None]
    assert "skip:pairing" not in record.check().exempted


def test_the_usage_exemption_counts_cost_exempt_too():
    """F2: the usage and cost clause's exemption is counted for both rules."""
    from agentsdk.replay import build

    report = build(raw_run(status="running", terminal=False)).check()
    assert report.exempted.get("usage") == 1 and report.exempted.get("cost") == 1, report.exempted
    assert "cost" not in report.examined, report.examined
    billed = raw_run(status="failed")
    billed["usage"] = {"prompt_tokens": 15}  # a billed call with no stored ModelCalled (DECISION-dcb72137)
    report = build(billed).check()
    assert report.exempted.get("usage") == 1 and report.exempted.get("cost") == 1, report.exempted
    assert "cost" not in report.examined, report.examined


def test_a_running_runs_message_missing_a_result_is_exempt():
    """F4 (X13): a running run's results are exempt, counted; the same rows ended are reported."""
    from agentsdk.replay import build

    report = build(raw_run(status="running", terminal=False, results=[])).check()
    assert report.discrepancies == [] and report.exempted.get("results", 0) >= 1, report
    assert subjects(raw_run(results=[])) != []


def test_a_workspace_lost_result_marks_a_call_that_did_not_run():
    """F4 (X16): with no ToolCalled stored, a WorkspaceLost result is judged not run, never unjudged."""
    from agentsdk.replay import build

    lost = [{"tool_call_id": "c0", "content": "lost", "is_error": True,
             "provenance": {"source_uri": "urn:agentsdk:tool-error:WorkspaceLost:x"}}]
    raw = raw_run(results=lost, extra_events=ASKED, interruptions=approval("reject"))
    raw["events"] = numbered([e for e in raw["events"] if e["event_type"] != "ToolCalled"])
    report = build(raw).check()
    assert report.discrepancies == [] and report.examined.get("approvals") == 1, report


async def test_a_child_of_another_tenancy_is_not_read():
    """F4 (X4), NFR-67: the children query is scoped by tenant. The other tenancy's row is written
    directly, which the SDK cannot do; the same tenancy's child is the control."""
    async with runner([], Script()) as r:
        parent = (await r.run(agent(), "go", config())).run_id
        same = (await r.run(agent(), "go", config())).run_id
        other = (await r.run(agent(), "go", config(OTHER))).run_id
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute("UPDATE runs SET parent_run_id = %s WHERE run_id = ANY(%s)", (parent, [same, other]))
        record = await r.reconstruct(parent, TENANT, PROJECT)
    assert record.children == [same], record.children
