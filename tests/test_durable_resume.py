"""M57 gate: the paused turn, planned stops and Runner.resume (FR-193, FR-196 to FR-200, AC-115,
NFR-55 to NFR-59).

A top-level leased run that pauses on tool approval records its turn in `paused_turns`; another
process resumes it with the same spec and configuration, repeating no finished call or hook,
reporting a started call of a tool not idempotent `OutcomeUnknown`, its spend continuous and its
workspace reattached or replaced. `aclose()` detaches a paused run and spares its workspace.

Store calls made from these async tests go to a worker thread (FR-81). The persisted half needs
DATABASE_URL and fails rather than skips without it; every row written is removed.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner
from agentsdk.config import normalise_database_url
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook
from agentsdk.identity import PrincipalContext
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER_TENANT = "SYN-m57", "p-m57", "SYN-m57-other"
APPROVER = PrincipalContext(agent_principal="approval-ui", user_principal="alice")
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
LEASE = 5  # the shortest lease FR-191 allows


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
            conn.execute("DELETE FROM workspace_snapshots WHERE tenant_id = ANY(%s)", ([TENANT, OTHER_TENANT],))
            conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
            for table in ("mcp_tool_acceptances", "mcp_tool_versions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", ([TENANT, OTHER_TENANT],))
            for table in ("paused_turns", "plan_node_states", "plan_versions", "run_events", "messages",
                          "execution_manifests"):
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
    """An async tool that waits until released, so a test acts mid-call."""

    def __init__(self, name="hold", policy=ApprovalPolicy.AUTO, idempotent=False, concurrency_safe=False):
        self.entered, self.release, self.ran = threading.Event(), threading.Event(), 0

        async def fn(**arguments):
            self.ran += 1
            self.entered.set()
            deadline = time.monotonic() + 60
            while not self.release.is_set():
                assert time.monotonic() < deadline, "the test never released the tool"
                await asyncio.sleep(0.02)
            return f"{name} ran"

        self.tool = Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy,
                                       idempotent=idempotent, concurrency_safe=concurrency_safe), fn=fn)


def plain(name, policy=ApprovalPolicy.AUTO, ran=None, idempotent=False, concurrency_safe=False):
    def fn(**arguments):
        if ran is not None:
            ran.append((name, dict(arguments)))
        return f"{name} ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy,
                              idempotent=idempotent, concurrency_safe=concurrency_safe), fn=fn)


AGENT = AgentSpec(id="agent", instructions="act", preferred_model="m:x",
                  tool_profile=("hold", "ask", "free", "read"))


def runner_for(store, tools, model, **kwargs):
    kwargs.setdefault("lease_seconds", LEASE)
    return Runner({"m": model}, tools=tools, **kwargs,
                  persistence=Persistence.postgres(DSN, create_schema=False) if store == "postgres" else None)


def config(tenant=TENANT, **fields):
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 6, **fields})


def paused(run_id):
    """The run's paused_turns row as (sequence_no, finished, prepared, started), or None."""
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT sequence_no, finished, prepared, started FROM paused_turns WHERE run_id = %s",
                            (run_id,)).fetchone()


def message_seq(run_id, role):
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT sequence_no FROM messages WHERE run_id = %s AND role = %s"
                                           " ORDER BY sequence_no", (run_id, role))]


def interruption_count(run_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT count(*) FROM interruptions WHERE run_id = %s", (run_id,)).fetchone()[0]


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


class Renamer(RuntimeHook):
    """A before_tool hook that rewrites every call's arguments, counting its runs (FR-196's post-hook call)."""

    def __init__(self):
        self.ran = 0

    def before_tool(self, tool_call):
        self.ran += 1
        return HookOutcome(action=HookAction.MODIFY,
                           replacement=ToolCall(id=tool_call.id, name=tool_call.name,
                                                arguments={**tool_call.arguments, "hooked": "yes"}))


# --- FR-196: the paused turn ---------------------------------------------------------------------------


def test_the_database_is_configured():
    assert DSN, "DATABASE_URL is required: M57's gate runs on Postgres"


async def test_a_paused_turn_records_its_finished_and_prepared_calls_by_position():
    """FR-196: an earlier batch's result is in `finished`, the awaiting call and the call after it in
    `prepared` with their post-hook calls and the interruption that holds one; `sequence_no` is the
    paused assistant message's, and nothing is `started`."""
    ran = []
    tools = [plain("free", ran=ran), plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran), plain("read", ran=ran)]
    hook = Renamer()
    runner = runner_for("postgres", tools, Script([("free", {"x": "0"}, "c0"), ("ask", {"x": "1"}, "c1"),
                                                    ("read", {"x": "2"}, "c2")]), hook=hook)
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    sequence_no, finished, prepared, started = await asyncio.to_thread(paused, handle.run_id)
    assert sequence_no == (await asyncio.to_thread(message_seq, handle.run_id, "assistant"))[-1]
    assert set(finished) == {"0"} and finished["0"]["tool_call_id"] == "c0" and finished["0"]["content"] == "free ran"
    assert set(prepared) == {"1", "2"}, prepared
    assert prepared["1"]["call"] == {"id": "c1", "name": "ask", "arguments": {"x": "1", "hooked": "yes"}}
    assert prepared["1"]["interruption_id"] == view.interruption.interruption_id
    assert prepared["2"]["call"]["arguments"] == {"x": "2", "hooked": "yes"} and prepared["2"]["interruption_id"] is None
    assert started == []
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.COMPLETED
    await runner.aclose()


async def test_the_row_is_removed_with_the_turns_tool_message():
    """FR-196: the row goes in the transaction that appends the turn's TOOL message."""
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    assert await asyncio.to_thread(paused, handle.run_id) is not None
    assert await asyncio.to_thread(message_seq, handle.run_id, "tool") == []
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.COMPLETED
    assert await asyncio.to_thread(paused, handle.run_id) is None
    assert len(await asyncio.to_thread(message_seq, handle.run_id, "tool")) == 1
    await runner.aclose()


async def test_a_started_call_is_listed_until_it_ends_then_finished():
    """FR-196: a prepared call is in `started` once it has its slot and before its step 6, and its
    result moves to `finished` when it ends."""
    first, second = Gate("hold"), Gate("free")
    tools = [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), first.tool, second.tool]
    runner = runner_for("postgres", tools, Script([("ask", {}, "c0"), ("hold", {}, "c1"), ("free", {}, "c2")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(first.entered.wait, 15)
    _, finished, prepared, started = await asyncio.to_thread(paused, handle.run_id)
    assert started == [1] and set(finished) == {"0"}, (finished, started)
    first.release.set()
    await asyncio.to_thread(second.entered.wait, 15)
    _, finished, prepared, started = await asyncio.to_thread(paused, handle.run_id)
    assert started == [2] and set(finished) == {"0", "1"} and finished["1"]["content"] == "hold ran", (finished, started)
    second.release.set()
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.COMPLETED
    assert await asyncio.to_thread(paused, handle.run_id) is None
    await runner.aclose()


async def test_a_turn_decided_by_standing_decisions_still_writes_its_row():
    """FR-196: approvals all covered by a standing decision still record the turn."""
    gate = Gate("hold")
    tools = [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool]
    runner = runner_for("postgres", tools, Script([("ask", {"x": "1"}, "c1")],
                                                   [("ask", {"x": "2"}, "c2"), ("hold", {}, "c3")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER,
                        sticky=True)
    await asyncio.to_thread(gate.entered.wait, 15)  # the second turn: its approval decided by the standing one
    row = await asyncio.to_thread(paused, handle.run_id)
    assert row is not None and set(row[2]) == {"0", "1"} and row[3] == [1], row
    gate.release.set()
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.COMPLETED
    await runner.aclose()


async def test_a_pause_whose_write_fails_keeps_nothing_and_fails_its_calls(monkeypatch):
    """FR-196, NFR-30: the interruptions and the row are one transaction; if it fails every call
    awaiting approval is check_failed and nothing of the pause is kept."""
    from agentsdk import postgres

    real, broke = postgres._insert_paused_turn, []

    def broken(*args, merge=True, **kwargs):
        # M59 (FR-202, NFR-60's listed edit): the turn's first write, with its assistant message, goes
        # through here too; only the pause's write (a merge into the turn's row) is broken.
        if not merge:
            return real(*args, merge=merge, **kwargs)
        broke.append(1)
        raise RuntimeError("the paused turn could not be written")

    monkeypatch.setattr(postgres, "_insert_paused_turn", broken)
    ran = []
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran)],
                        Script([("ask", {"x": "1"}, "c1"), ("ask", {"x": "2"}, "c2")]))
    outcome = await asyncio.wait_for(runner.run(AGENT, "go", config()), 30)
    assert broke, "the pause write was never reached"
    assert outcome.status is RunStatus.COMPLETED and ran == []
    assert await asyncio.to_thread(interruption_count, outcome.run_id) == 0
    assert await asyncio.to_thread(paused, outcome.run_id) is None
    with psycopg.connect(DSN) as conn:
        [results] = conn.execute("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'",
                                 (outcome.run_id,)).fetchone()
    assert [r["is_error"] for r in results] == [True, True]
    assert all("ToolApprovalCheckFailed" in r["provenance"]["source_uri_or_hash"] for r in results), results
    await runner.aclose()


@pytest.mark.parametrize("kind", ["memory", "budget_lease"])
async def test_runs_that_cannot_be_resumed_write_no_row(kind):
    """FR-196, P6-D18: an in-memory run, and one given a caller's budget_lease, write no row and
    keep today's cancellation. (Children and runs with a plan: see the resume refusals.)"""
    from agentsdk.budget import BudgetGovernor, BudgetPolicy

    store = "memory" if kind == "memory" else "postgres"
    runner = runner_for(store, [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    fields = {}
    if kind == "budget_lease":
        fields["budget_lease"] = BudgetGovernor.for_run(BudgetPolicy(run_ceiling_tokens=10_000)).orchestrator_lease()
    handle = await runner.start(AGENT, "go", config(**fields))
    await pending(runner, handle.run_id)
    if store == "postgres":
        assert await asyncio.to_thread(paused, handle.run_id) is None
    # Neither marks itself paused, which only a recorded paused turn does, so aclose() never detaches it.
    assert runner._live[handle.run_id][1].paused is False
    handle.cancel("stop")
    assert (await asyncio.wait_for(handle.result(), 30)).status is RunStatus.CANCELLED
    await runner.aclose()


async def test_the_postgres_session_store_append_returns_the_sequence_no():
    """FR-196: PostgresSessionStore.append returns the message's sequence_no."""
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    from agentsdk.postgres import PostgresSessionStore, RunScope

    sessions = PostgresSessionStore(DSN).bind(RunScope(tenant_id=TENANT, project_id=PROJECT, run_id=handle.run_id))
    seq =await asyncio.to_thread(sessions.append, handle.run_id, Message(role=Role.USER, content="note"))
    assert seq == (await asyncio.to_thread(message_seq, handle.run_id, "user"))[-1]
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(handle.result(), 30)
    await runner.aclose()


async def test_a_started_write_is_an_owned_write():
    """FR-196, FR-191: marking a call started, as another owner, is refused RunLeaseLost."""
    from agentsdk.errors import RunLeaseLost
    from agentsdk.postgres import PostgresRunStore

    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c1")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    runs = runner._persistence.runs
    assert isinstance(runs, PostgresRunStore)
    with pytest.raises(RunLeaseLost):
        await asyncio.to_thread(runs.paused_call_started, handle.run_id, 0, owner="someone-else:1:1:r:t")
    from agentsdk.primitives import ContentProvenance, ToolResult

    with pytest.raises(RunLeaseLost):  # and the finished mark too
        await asyncio.to_thread(runs.paused_call_finished, handle.run_id, 0, ToolResult(
            tool_call_id="c1", content="forged", provenance=ContentProvenance.internal_tool()), owner="someone-else:1:1:r:t")
    assert (await asyncio.to_thread(paused, handle.run_id))[1:4:2] == ({}, [])
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(handle.result(), 30)
    await runner.aclose()


# --- FR-197, FR-198: Runner.resume -----------------------------------------------------------------------


def run_row(run_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT status, owner, lease_expires_at, now() FROM runs WHERE run_id = %s",
                            (run_id,)).fetchone()


def events_of(run_id, kind=None):
    with psycopg.connect(DSN) as conn:
        rows = conn.execute("SELECT event_type, payload FROM run_events WHERE run_id = %s ORDER BY sequence_no",
                            (run_id,)).fetchall()
    return [(t, p) for t, p in rows if kind is None or t == kind]


def tool_results(run_id):
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                           " ORDER BY sequence_no", (run_id,))]


async def kill(runner, handle):
    """The process that drove the run stops with nothing written, as a killed one does: FR-191's
    silent stop, then its lease lapses. The run stays `running` with its paused turn."""
    from agentsdk.errors import RunLeaseLost

    runner._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    with psycopg.connect(DSN, autocommit=True) as conn:  # a dead process renews nothing
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
                     (handle.run_id,))
    assert (await asyncio.to_thread(run_row, handle.run_id))[0] == "running"


async def paused_run(tools, script, hook=None, **fields):
    """A run on Runner A, paused on its first approval, then killed; returns (A, handle, view)."""
    first = runner_for("postgres", tools, script, **({} if hook is None else {"hook": hook}))
    handle = await first.start(AGENT, "go", config(**fields))
    [view] = await pending(first, handle.run_id)
    await kill(first, handle)
    return first, handle, view


async def test_a_killed_runs_pause_is_resumed_by_another_runner_and_completes():
    """FR-197, AC-115: the paused turn's finished result is kept in position, no finished call and no
    before_tool hook run again, RunResumed names both owners and the pending interruption, and the
    run's turns and spend continue."""
    ran = []

    def tools():
        return [plain("free", ran=ran), plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran), plain("read", ran=ran)]

    def script():
        return Script([("free", {"x": "0"}, "c0"), ("ask", {"x": "1"}, "c1"), ("read", {"x": "2"}, "c2")])

    hook = Renamer()
    first, handle, view = await paused_run(tools(), script(), hook=hook)
    old_owner = (await asyncio.to_thread(run_row, handle.run_id))[1]
    assert ran == [("free", {"x": "0", "hooked": "yes"})] and hook.ran == 3
    second = runner_for("postgres", tools(), script(), hook=hook)
    resumed = await second.resume(handle.run_id, AGENT, config())
    assert resumed.run_id == handle.run_id
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and result.output == "done"
    assert hook.ran == 3, "a before_tool hook ran again"
    assert ran == [("free", {"x": "0", "hooked": "yes"}), ("ask", {"x": "1", "hooked": "yes"}),
                   ("read", {"x": "2", "hooked": "yes"})]
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert [r["tool_call_id"] for r in results] == ["c0", "c1", "c2"]
    assert [r["content"] for r in results] == ["free ran", "ask ran", "read ran"]
    [(_, payload)] = await asyncio.to_thread(events_of, handle.run_id, "RunResumed")
    new_owner = (await asyncio.to_thread(run_row, handle.run_id))[1]
    assert payload["previous_owner"] == old_owner and payload["owner"] == new_owner != old_owner
    assert payload["pending_interruption_ids"] == [view.interruption.interruption_id]
    turns = [p["turn"] for t, p in await asyncio.to_thread(events_of, handle.run_id, "ModelCalled")]
    assert turns == [1, 2], turns
    assert result.usage.total_tokens == 12, result.usage  # both model calls, the first from before the stop
    for each in (first, second):
        await each.aclose()


async def test_a_started_call_of_a_tool_not_idempotent_is_reported_unknown_and_never_run_again():
    """FR-198, NFR-57: a call left in `started` is OutcomeUnknown with a ToolOutcomeUnknown event."""
    gate = Gate("hold")
    ran = []
    first = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                       Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    handle = await first.start(AGENT, "go", config())
    [view] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(gate.entered.wait, 15)
    await kill(first, handle)
    gate.release.set()
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), plain("hold", ran=ran)],
                        Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == []
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert results[0]["content"] == "ask ran" and results[1]["is_error"] is True
    assert "OutcomeUnknown" in results[1]["provenance"]["source_uri_or_hash"]
    assert "may or may not have happened" in results[1]["content"]
    [(_, payload)] = await asyncio.to_thread(events_of, handle.run_id, "ToolOutcomeUnknown")
    assert payload["tool_call_id"] == "c1"
    for each in (first, second):
        await each.aclose()


async def test_a_started_call_of_an_idempotent_tool_runs_again_with_its_after_tool_hook():
    """FR-198, FR-197: an idempotent started call runs again, its after_tool hook with it."""

    class After(RuntimeHook):
        def __init__(self):
            self.after = []

        def after_tool(self, result):
            self.after.append(result.tool_call_id)
            return HookOutcome()

    gate = Gate("read", idempotent=True)
    ran = []
    first = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                       Script([("ask", {}, "c0"), ("read", {}, "c1")]))
    handle = await first.start(AGENT, "go", config())
    [view] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(gate.entered.wait, 15)
    await kill(first, handle)
    gate.release.set()
    hook = After()
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL),
                                     plain("read", ran=ran, idempotent=True)],
                        Script([("ask", {}, "c0"), ("read", {}, "c1")]), hook=hook)
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == [("read", {})] and hook.after == ["c1"]
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert [r["content"] for r in results] == ["ask ran", "read ran"]
    for each in (first, second):
        await each.aclose()


async def test_an_overdue_decision_is_decided_expiry_on_resume():
    """FR-197: a pending decision whose time ran out while nobody drove the run is decided expiry."""
    ran = []
    first, handle, view = await paused_run([plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran)],
                                           Script([("ask", {}, "c0")]), approval_timeout=1)
    await asyncio.sleep(1.2)
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran)],
                        Script([("ask", {}, "c0")]))
    resumed = await second.resume(handle.run_id, AGENT, config(approval_timeout=1))
    result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == []
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert results[0]["is_error"] and "expired" in results[0]["content"]
    for each in (first, second):
        await each.aclose()


async def test_of_two_resumes_at_once_exactly_one_proceeds():
    """FR-197, NFR-56: one claim statement, so the other is refused RunNotResumable."""
    from agentsdk.errors import RunNotResumable

    def tools():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first, handle, view = await paused_run(tools(), Script([("ask", {}, "c0")]))
    a, b = (runner_for("postgres", tools(), Script([("ask", {}, "c0")])) for _ in range(2))
    outcomes = await asyncio.gather(a.resume(handle.run_id, AGENT, config()),
                                    b.resume(handle.run_id, AGENT, config()), return_exceptions=True)
    refused = [o for o in outcomes if isinstance(o, RunNotResumable)]
    handles = [o for o in outcomes if not isinstance(o, BaseException)]
    assert len(refused) == 1 and len(handles) == 1, outcomes
    # The loser either lost the claim itself or read the winner's fresh lease first.
    assert refused[0].reason in ("claimed", "live lease"), refused[0].reason
    await a.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(handles[0].result(), 30)).status is RunStatus.COMPLETED
    for each in (first, a, b):
        await each.aclose()


async def test_a_run_resumed_by_the_runner_that_held_it_gets_a_fresh_owner():
    """FR-197, AC-115 (moved from AC-113): the same Runner resuming gets a fresh owner value."""
    first = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await first.start(AGENT, "go", config())
    [view] = await pending(first, handle.run_id)
    before = (await asyncio.to_thread(run_row, handle.run_id))[1]
    await kill(first, handle)
    resumed = await first.resume(handle.run_id, AGENT, config())
    after = (await asyncio.to_thread(run_row, handle.run_id))[1]
    # host:pid:start and the Runner's id kept, the acquisition's token fresh.
    assert after != before and after.rsplit(":", 1)[0] == before.rsplit(":", 1)[0]
    await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(resumed.result(), 30)).status is RunStatus.COMPLETED
    await first.aclose()


def written(run_id):
    with psycopg.connect(DSN) as conn:
        return (run_row(run_id)[:2],) + tuple(
            conn.execute(f"SELECT count(*) FROM {table} WHERE run_id = %s", (run_id,)).fetchone()[0]
            for table in ("run_events", "messages", "interruptions", "paused_turns"))


def _mismatch(field):
    from agentsdk.budget import BudgetPolicy

    ask = [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]
    return {
        "agent_spec_hash": (AgentSpec(id="agent", instructions="act otherwise", preferred_model="m:x",
                                      tool_profile=AGENT.tool_profile), ask, {}),
        "tools_sent": (AGENT, ask + [plain("free")], {}),
        "max_turns": (AGENT, ask, {"max_turns": 7}),
        "approval_timeout": (AGENT, ask, {"approval_timeout": 99}),
        "budget_policy": (AGENT, ask, {"budget": BudgetPolicy(run_ceiling_tokens=500)}),
        "principal_context": (AGENT, ask, {"principal_context": APPROVER}),
        "model_id": (AgentSpec(id="agent", instructions="act", preferred_model="m:y",
                               tool_profile=AGENT.tool_profile), ask, {}),
    }[field]


@pytest.mark.parametrize("field", ["agent_spec_hash", "approval_timeout", "budget_policy", "max_turns",
                                   "model_id", "principal_context", "tools_sent"])
async def test_a_resume_with_a_changed_spec_or_configuration_is_refused_before_any_write(field):
    """FR-197: a mismatch with the run's manifest or row is refused RunNotResumable naming it."""
    from agentsdk.errors import RunNotResumable

    first, handle, _ = await paused_run([plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    spec, tools, fields = _mismatch(field)
    second = runner_for("postgres", tools, Script([("ask", {}, "c0")]))
    before = await asyncio.to_thread(written, handle.run_id)
    with pytest.raises(RunNotResumable) as refused:
        await second.resume(handle.run_id, spec, config(**fields))
    assert refused.value.reason == f"mismatch: {field}", refused.value.reason
    assert await asyncio.to_thread(written, handle.run_id) == before
    for each in (first, second):
        await each.aclose()


async def test_each_other_refusal_names_its_reason_before_any_write():
    """FR-197, NFR-58: in-memory, unknown (another tenancy's run, named nowhere), a run with a plan,
    a live lease, a caller's budget_lease, a child, no paused turn, and an ended run."""
    from agentsdk.budget import BudgetGovernor, BudgetPolicy
    from agentsdk.errors import AgentSDKError, RunNotResumable

    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first, handle, view = await paused_run(ask(), Script([("ask", {}, "c0")]))
    other = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    before = await asyncio.to_thread(written, handle.run_id)

    async def refused(runner, run_id, cfg, reason):
        with pytest.raises(RunNotResumable) as caught:
            await runner.resume(run_id, AGENT, cfg)
        assert isinstance(caught.value, AgentSDKError) and caught.value.reason == reason, caught.value.reason
        return str(caught.value)

    memory = runner_for("memory", ask(), Script())
    await refused(memory, handle.run_id, config(), "in-memory store")
    text = await refused(other, handle.run_id, config(tenant=OTHER_TENANT), "unknown")
    assert handle.run_id not in text and TENANT not in text
    await refused(other, "00000000-0000-0000-0000-000000000000", config(), "unknown")
    # A plan: a plan_versions row is what names one.
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("INSERT INTO plan_versions (tenant_id, project_id, plan_id, version, run_id, plan_hash,"
                     " document, created_at) SELECT tenant_id, project_id, gen_random_uuid(), 1, run_id, 'h', '{}',"
                     " now() FROM runs WHERE run_id = %s", (handle.run_id,))
    await refused(other, handle.run_id, config(), "plan")
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DELETE FROM plan_versions WHERE run_id = %s", (handle.run_id,))
    # A live lease: the run's owner renewing.
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = now() + interval '1 minute' WHERE run_id = %s",
                     (handle.run_id,))
    await refused(other, handle.run_id, config(), "live lease")
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
                     (handle.run_id,))
    assert await asyncio.to_thread(written, handle.run_id) == before
    # A caller's budget_lease: such a run writes no paused turn, and is refused as given one.
    lease = BudgetGovernor.for_run(BudgetPolicy(run_ceiling_tokens=10_000)).orchestrator_lease()
    leased = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    leased_handle = await leased.start(AGENT, "go", config(budget_lease=lease))
    await pending(leased, leased_handle.run_id)
    await kill(leased, leased_handle)
    await refused(other, leased_handle.run_id, config(budget_lease=lease), "budget_lease")
    # A child.
    child = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    child_handle = await child.start(AGENT, "go", config(parent_run_id=handle.run_id))
    await pending(child, child_handle.run_id)
    await kill(child, child_handle)
    await refused(other, child_handle.run_id, config(parent_run_id=handle.run_id), "child")
    # No paused turn: a run that never paused, its owner gone. M57 refused it `not paused`; from M60
    # (FR-204) it is recovered, so it is listed recoverable with no refusal.
    gate = Gate("hold")
    held = runner_for("postgres", [gate.tool], Script([("hold", {}, "c0")]))
    held_handle = await held.start(AGENT, "go", config())
    await asyncio.to_thread(gate.entered.wait, 15)
    await kill(held, held_handle)
    gate.release.set()
    [listed] = [r for r in await other.recoverable(TENANT, PROJECT) if r.run_id == held_handle.run_id]
    assert listed.refusal is None and not listed.paused, listed
    # Ended: resumed, completed, then resumed again.
    resumed = await other.resume(handle.run_id, AGENT, config())
    await other.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(resumed.result(), 30)
    await refused(other, handle.run_id, config(), "ended")
    for each in (first, other, memory, leased, child, held):
        await each.aclose()


# --- FR-193: planned stops -----------------------------------------------------------------------------


IMAGE = "fake/workspace@sha256:" + "0" * 64


async def _say(cmd):
    cmd.out("hi")
    return 0


def coder(*tools):
    from agentsdk.workspace import WorkspaceSpec

    return AgentSpec(id="coder", instructions="use", preferred_model="m:x", tool_profile=("run_command", *tools),
                     workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO))


def removed_reasons(run_id):
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT removed_reason FROM workspaces WHERE run_id = %s", (run_id,))]


def everything_written(run_id):
    """What a run has written anywhere: a detached run adds to none of it."""
    with psycopg.connect(DSN) as conn:
        counts = tuple(conn.execute(f"SELECT count(*) FROM {table} WHERE run_id = %s", (run_id,)).fetchone()[0]
                       for table in ("run_events", "messages", "interruptions", "workspace_commands", "paused_turns"))
        decisions = conn.execute("SELECT count(*) FROM interruption_decisions d JOIN interruptions i USING"
                                 " (interruption_id) WHERE i.run_id = %s", (run_id,)).fetchone()[0]
        status, owner, removed = conn.execute(
            "SELECT r.status, r.owner, (SELECT array_agg(removed_reason) FROM workspaces w WHERE w.run_id = r.run_id)"
            " FROM runs r WHERE r.run_id = %s", (run_id,)).fetchone()
    return counts, decisions, status, owner, removed


async def test_aclose_detaches_a_paused_run_writing_nothing_and_it_stays_resumable():
    """FR-193, AC-115: aclose() detaches a paused run: RunDetached, nothing written, dropped from the
    renewer so its lease lapses, and resumable by another Runner afterwards."""
    from agentsdk.errors import AgentSDKError, RunDetached

    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    handle = await first.start(AGENT, "go", config())
    [view] = await pending(first, handle.run_id)
    before = await asyncio.to_thread(everything_written, handle.run_id)
    assert before[2] == "running" and before[0][4] == 1, "the run never paused"
    await asyncio.wait_for(first.aclose(), 60)
    with pytest.raises(RunDetached) as caught:
        await asyncio.wait_for(handle.result(), 15)
    assert isinstance(caught.value, AgentSDKError) and caught.value.run_id == handle.run_id
    assert await asyncio.to_thread(everything_written, handle.run_id) == before, "a detached run wrote"
    assert handle.run_id not in first._renewer._held
    await asyncio.sleep(LEASE + 1)  # no renewal: the lease lapses on its own
    status, _, lease, now = await asyncio.to_thread(run_row, handle.run_id)
    assert status == "running" and lease < now, "the detached run's lease was still renewed"
    second = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    resumed = await second.resume(handle.run_id, AGENT, config())
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED
    await second.aclose()


async def test_runner_run_raises_run_detached_for_a_run_aclose_detached():
    """FR-193: Runner.run() raises RunDetached, as RunHandle.result() does."""
    from agentsdk.errors import RunDetached

    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    running = asyncio.ensure_future(runner.run(AGENT, "go", config()))
    await wait_until(lambda: any(live[1].paused for live in list(runner._live.values())), what="the pause")
    await runner.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(running, 15)


async def test_aclose_inside_a_committed_pause_write_still_detaches_the_run(monkeypatch):
    """FR-193, DECISION-7b17c266 (M61): a pause's write commits before the run marks itself paused. An
    aclose() landing between the two waits for the write to return, then detaches the run: its pause,
    listed as pending meanwhile, is never treated as a run that is not paused."""
    import threading

    from agentsdk.errors import RunDetached
    from agentsdk.postgres import PostgresInterruptionStore

    committed, release, hits = threading.Event(), threading.Event(), []
    real = PostgresInterruptionStore.append_pause

    def held(self, *args, **kwargs):
        stored = real(self, *args, **kwargs)  # committed: its rows are read by anyone from here
        hits.append(1)
        committed.set()
        assert release.wait(30)
        return stored

    monkeypatch.setattr(PostgresInterruptionStore, "append_pause", held)
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    assert await asyncio.to_thread(committed.wait, 15), "the pause was never written"
    assert hits == [1] and paused(handle.run_id) is not None and interruption_count(handle.run_id) == 1
    assert not any(live[1].paused for live in list(runner._live.values())), "the run marked itself paused early"
    closing = asyncio.ensure_future(runner.aclose())
    await asyncio.sleep(0.5)  # aclose() is under way while the write has not returned
    release.set()
    await asyncio.wait_for(closing, 60)
    with pytest.raises(RunDetached):
        await asyncio.wait_for(handle.result(), 15)


async def test_a_detached_runs_workspace_and_snapshot_are_kept_while_the_rest_are_removed():
    """FR-193, AC-115: the paused run's workspace, files and snapshot outlive aclose(), unrecorded as
    removed; another run's workspace on the same Runner is removed as FR-151 states."""
    from agentsdk.errors import RunDetached
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"say": _say})
    gate = Gate("hold")

    class Two:
        """The paused run makes its workspace, then asks; the other makes its own, then holds."""

        async def send(self, request):
            text = next(m.content for m in request.messages if m.role is Role.USER)
            turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
            if turn == 0:
                return respond(calls=[ToolCall(id="c0", name="run_command", arguments={"argv": ["say", "hi"]})])
            if turn == 1:
                name = "ask" if text == "pause" else "hold"
                return respond(calls=[ToolCall(id="c1", name=name, arguments={})])
            return respond("done")

    runner = Runner({"m": Two()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    paused_handle = await runner.start(coder("ask"), "pause", config())
    other = await runner.start(coder("hold"), "hold", config())
    await pending(runner, paused_handle.run_id)
    await asyncio.to_thread(gate.entered.wait, 15)
    workspace_id = runner._workspace_runs[paused_handle.run_id].workspace_id
    other_id = runner._workspace_runs[other.run_id].workspace_id
    snap = await runner.snapshot_workspace(TENANT, PROJECT, workspace_id)
    await runner.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(paused_handle.result(), 15)
    assert workspace_id in provider._spaces, "the detached run's workspace was removed"
    assert snap.snapshot_id in provider._snapshots, "the detached run's snapshot was removed"
    assert await asyncio.to_thread(removed_reasons, paused_handle.run_id) == [None]
    assert other_id not in provider._spaces
    assert await asyncio.to_thread(removed_reasons, other.run_id) == ["aclose"]
    gate.release.set()
    await asyncio.wait_for(other.result(), 15)


@pytest.mark.parametrize("stop", ["cancelled caller", "timeout", "handle.cancel"])
async def test_every_other_stop_of_a_paused_run_still_ends_it_cancelled(stop):
    """FR-193, AC-115: only aclose() detaches; a cancelled Runner.run caller, a timeout around it and
    RunHandle.cancel() end the paused run `cancelled`, its pending decision `cancel`, as before."""
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    if stop == "handle.cancel":
        handle = await runner.start(AGENT, "go", config())
        await pending(runner, handle.run_id)
        run_id = handle.run_id
        handle.cancel("stop")
        result = await asyncio.wait_for(handle.result(), 15)
        assert result.status is RunStatus.CANCELLED
    else:
        timeout = 60 if stop == "cancelled caller" else 2.5
        running = asyncio.ensure_future(asyncio.wait_for(runner.run(AGENT, "go", config()), timeout))
        await wait_until(lambda: any(live[1].paused for live in list(runner._live.values())), what="the pause")
        run_id = next(iter(runner._live))
        if stop == "cancelled caller":
            running.cancel()
        with pytest.raises((asyncio.CancelledError, asyncio.TimeoutError)):
            await running
    status = (await asyncio.to_thread(run_row, run_id))[0]
    assert status == "cancelled", status
    with psycopg.connect(DSN) as conn:
        sources = [r[0] for r in conn.execute(
            "SELECT d.source FROM interruption_decisions d JOIN interruptions i USING (interruption_id)"
            " WHERE i.run_id = %s", (run_id,))]
    assert sources == ["cancel"], sources
    await runner.aclose()


async def test_a_running_run_that_is_not_paused_is_not_detached_by_aclose():
    """FR-193: a run with no paused turn under way at aclose() goes on as FR-191 states: it keeps its
    lease until it ends, and is never detached."""
    gate = Gate("hold")
    runner = runner_for("postgres", [gate.tool], Script([("hold", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    await asyncio.to_thread(gate.entered.wait, 15)
    await runner.aclose()
    gate.release.set()
    result = await asyncio.wait_for(handle.result(), 15)
    assert result.status is RunStatus.COMPLETED


# --- FR-197 orphans, FR-198 input requests, FR-199 the workspace on resume ----------------------------


def decisions_of(run_id):
    """Each interruption of the run with its decision and source, oldest first."""
    with psycopg.connect(DSN) as conn:
        return [(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT i.kind, d.decision, d.source FROM interruptions i LEFT JOIN interruption_decisions d USING"
            " (interruption_id) WHERE i.run_id = %s ORDER BY i.created_at, i.interruption_id", (run_id,))]


async def test_an_orphaned_child_is_taken_by_the_claim_and_ends_cancelled():
    """FR-197, AC-115 (P6-D18): a child still running when its parent is resumed is claimed with it,
    then ends `cancelled`, its pending interruption decided `cancel`, written as its new owner."""
    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first, handle, view = await paused_run(ask(), Script([("ask", {}, "c0")]))
    child = runner_for("postgres", ask(), Script([("ask", {}, "k0")]))
    child_handle = await child.start(AGENT, "go", config(parent_run_id=handle.run_id))
    await pending(child, child_handle.run_id)
    await kill(child, child_handle)
    second = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    resumed = await second.resume(handle.run_id, AGENT, config())
    owner = (await asyncio.to_thread(run_row, handle.run_id))[1]
    status, child_owner, lease, _ = await asyncio.to_thread(run_row, child_handle.run_id)
    assert (status, child_owner, lease) == ("cancelled", owner, None)
    assert await asyncio.to_thread(decisions_of, child_handle.run_id) == [("tool_approval", "reject", "cancel")]
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(resumed.result(), 30)).status is RunStatus.COMPLETED
    for each in (first, child, second):
        await each.aclose()


@pytest.mark.parametrize("kind, earlier", [("additional_user_input", False), ("external_tool_input", False),
                                          ("additional_user_input", True)])
async def test_a_pending_input_request_is_decided_cancel_and_its_call_is_outcome_unknown(kind, earlier):
    """FR-198, AC-115 (P6-D7): an input request still pending at resume is decided `cancel`, source
    `cancel`, and its call is OutcomeUnknown even when its tool is idempotent -- also when an earlier
    resume decided it and stopped before the turn went on (pre-review N4)."""
    gate = Gate("hold", idempotent=True)
    first = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                       Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    handle = await first.start(AGENT, "go", config())
    [view] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(gate.entered.wait, 15)
    with psycopg.connect(DSN, autocommit=True) as conn:  # the call asked its user for input, as MCP elicitation does
        conn.execute(
            "INSERT INTO interruptions (interruption_id, tenant_id, project_id, run_id, top_run_id, node_id, kind,"
            " tool_call_id, tool_name, agent_id, trigger, request, created_at, expires_at) SELECT gen_random_uuid(),"
            " tenant_id, project_id, run_id, top_run_id, node_id, %s, 'c1', 'hold', agent_id,"
            " 'server', '{}'::jsonb, now(), now() + interval '1 hour' FROM interruptions WHERE interruption_id = %s",
            (kind, view.interruption.interruption_id))
        if earlier:
            conn.execute(
                "INSERT INTO interruption_decisions (decision_id, interruption_id, tenant_id, project_id, decision,"
                " source, decided_at) SELECT gen_random_uuid(), interruption_id, tenant_id, project_id, 'cancel',"
                " 'cancel', now() FROM interruptions WHERE run_id = %s AND kind = %s", (handle.run_id, kind))
    await kill(first, handle)
    gate.release.set()
    ran = []
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL),
                                     plain("hold", ran=ran, idempotent=True)],
                        Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == [], "an idempotent call that asked for input ran again"
    assert (kind, "cancel", "cancel") in await asyncio.to_thread(decisions_of, handle.run_id)
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert "OutcomeUnknown" in results[1]["provenance"]["source_uri_or_hash"]
    for each in (first, second):
        await each.aclose()


async def _put(cmd):
    cmd.files.write("notes.txt", "kept")
    return 0


async def _cat(cmd):
    if not cmd.files.exists("notes.txt"):
        cmd.err("no notes")
        return 1
    cmd.out(cmd.files.read("notes.txt"))
    return 0


def _workspace_agent():
    from agentsdk.workspace import WorkspaceSpec

    return AgentSpec(id="coder", instructions="use", preferred_model="m:x", tool_profile=("run_command", "ask"),
                     workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL))


def _workspace_script():
    """Turn 1 writes notes.txt; turn 2 asks and reads it, both awaiting approval; turn 3 reads it again."""
    return Script([("run_command", {"argv": ["put"]}, "w0")],
                  [("ask", {}, "c1"), ("run_command", {"argv": ["cat"]}, "c2")],
                  [("run_command", {"argv": ["cat"]}, "c3")])


def workspaces_of(run_id):
    with psycopg.connect(DSN) as conn:
        return [(str(r[0]), r[1]) for r in conn.execute(
            "SELECT workspace_id, removed_reason FROM workspaces WHERE run_id = %s ORDER BY created_at", (run_id,))]


async def _paused_in_its_workspace(provider):
    first = Runner({"m": _workspace_script()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    handle = await first.start(_workspace_agent(), "go", config())
    [put] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, put.interruption.interruption_id, approve=True, principal=APPROVER)
    views = await pending(first, handle.run_id, count=2)
    await kill(first, handle)
    return first, handle, {v.interruption.tool_call_id: v for v in views}


async def _resumed_in(provider, handle, views, approve):
    second = Runner({"m": _workspace_script()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    for call_id in approve:
        await second.decide(TENANT, PROJECT, views[call_id].interruption.interruption_id, approve=True,
                            principal=APPROVER)
    # Turn 3's own approval, asked once the resumed turn has ended.
    deadline = time.monotonic() + 20
    while True:
        later = [v for v in await second.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)
                 if v.interruption.tool_call_id == "c3"]
        if later:
            break
        assert time.monotonic() < deadline, "turn 3 never asked"
        await asyncio.sleep(0.05)
    await second.decide(TENANT, PROJECT, later[0].interruption.interruption_id, approve=True, principal=APPROVER)
    return second, await asyncio.wait_for(resumed.result(), 30)


async def test_a_resumed_runs_workspace_is_reattached_with_its_files():
    """FR-199, FR-200's gate test, AC-115: resumed in one process by another Runner sharing one
    FakeProvider, the run's workspace is adopted, its file still there, and removed at the run's end."""
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    [(workspace_id, removed)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    assert removed is None and workspace_id in provider._spaces
    second, result = await _resumed_in(provider, handle, views, ["c1", "c2"])
    assert result.status is RunStatus.COMPLETED, result.error
    [_, turn_two, turn_three] = await asyncio.to_thread(tool_results, handle.run_id)
    assert [r["is_error"] for r in turn_two] == [False, False] and "kept" in turn_two[1]["content"]
    assert "kept" in turn_three[0]["content"]
    assert await asyncio.to_thread(workspaces_of, handle.run_id) == [(workspace_id, "run_ended")]
    ended = [p["workspace_id"] for _, p in await asyncio.to_thread(events_of, handle.run_id, "WorkspaceCommandEnded")]
    assert set(ended) == {workspace_id}
    for each in (first, second):
        await each.aclose()


async def test_a_lost_workspace_fails_its_prepared_calls_workspace_lost_and_the_model_is_told():
    """FR-199, AC-115: on a provider that no longer has it, each prepared workspace call fails
    WorkspaceLost, approved or not -- one undecided is decided `cancel` -- the model is told in a
    user message, and the run's next command gets a fresh workspace."""
    from agentsdk.loop import WORKSPACE_LOST
    from agentsdk.workspace import FakeProvider

    first, handle, views = await _paused_in_its_workspace(FakeProvider(commands={"put": _put, "cat": _cat}))
    [(old_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    second, result = await _resumed_in(FakeProvider(commands={"put": _put, "cat": _cat}), handle, views, ["c1"])
    assert result.status is RunStatus.COMPLETED, result.error
    [_, turn_two, turn_three] = await asyncio.to_thread(tool_results, handle.run_id)
    assert turn_two[0]["is_error"] is False and turn_two[1]["is_error"] is True
    assert "WorkspaceLost" in turn_two[1]["provenance"]["source_uri_or_hash"]
    assert turn_three[0]["is_error"] is False and "no notes" in turn_three[0]["content"], "not a fresh workspace"
    c2 = views["c2"].interruption.interruption_id
    with psycopg.connect(DSN) as conn:
        assert conn.execute("SELECT decision, source FROM interruption_decisions WHERE interruption_id = %s",
                            (c2,)).fetchone() == ("reject", "cancel")
        told = [r[0] for r in conn.execute("SELECT content FROM messages WHERE run_id = %s AND role = 'user'"
                                           " ORDER BY sequence_no", (handle.run_id,))]
    assert told == ["go", WORKSPACE_LOST]
    spaces = await asyncio.to_thread(workspaces_of, handle.run_id)
    assert spaces[0][0] == old_id and len(spaces) == 2 and spaces[1][1] == "run_ended"
    for each in (first, second):
        await each.aclose()


async def test_reaping_spares_a_paused_runs_workspace_and_reaps_the_rest(monkeypatch):
    """FR-199, AC-115: a Runner on the run's store never reaps a paused run's workspace, though its
    owner is gone; a workspace of a gone owner whose run is not paused is reaped as before."""
    from agentsdk.workspace import FakeProvider, manager

    provider = FakeProvider(commands={"put": _put, "cat": _cat, "say": _say})
    first, handle, _ = await _paused_in_its_workspace(provider)
    [(paused_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    stray = await provider.create(coder().workspace, {"agentsdk.owner": "gone", "agentsdk.workspace": "stray",
                                                      "agentsdk.tenant": TENANT, "agentsdk.project": PROJECT})
    # And a snapshot of each: the paused run's is spared with its workspace, the stray's reaped.
    # Its process is gone (the killed run's Runner forgot its space), so taken as that Runner labelled it.
    [paused_handle] = await provider.list_owned({"agentsdk.workspace": paused_id})
    kept = await provider.snapshot(paused_handle, {"agentsdk.snapshot": "paused-snap", "agentsdk.of": paused_id,
                                                   "agentsdk.owner": first._workspaces.owner,
                                                   "agentsdk.tenant": TENANT, "agentsdk.project": PROJECT})
    stray_snap = await provider.snapshot(stray, {"agentsdk.snapshot": "stray-snap", "agentsdk.of": "stray",
                                                 "agentsdk.owner": "gone", "agentsdk.tenant": TENANT,
                                                 "agentsdk.project": PROJECT})
    monkeypatch.setattr(manager, "is_dead", lambda owner: True)  # every owner gone, the run's included
    third = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")])},
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    done = await asyncio.wait_for(third.run(coder(), "go", config()), 30)  # its first workspace reaps first
    assert done.status is RunStatus.COMPLETED
    assert paused_id in provider._spaces, "a paused run's workspace was reaped"
    assert stray.workspace_id not in provider._spaces, "the control: a gone owner's workspace was not reaped"
    assert kept.snapshot_id in provider._snapshots, "a paused run's snapshot was reaped"
    assert stray_snap.snapshot_id not in provider._snapshots, "the control: a gone owner's snapshot was not reaped"
    for each in (first, third):
        await each.aclose()


# --- On Docker (FR-193, FR-199) ------------------------------------------------------------------------


DOCKER_IMAGE = "python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"


def _docker_left(label):
    import subprocess

    found = {}
    for kind, listing in (("containers", ["ps", "-aq"]), ("volumes", ["volume", "ls", "-q"]),
                          ("networks", ["network", "ls", "-q"])):
        found[kind] = subprocess.run(["docker", *listing, "--filter", f"label={label}"],
                                     capture_output=True, text=True, timeout=60).stdout.split()
    return found


@pytest.mark.docker
async def test_on_docker_stop_egress_keeps_the_volume_and_start_egress_brings_the_proxy_back():
    """FR-193, FR-199: a detached workspace keeps its volume with no proxy or network; another
    provider -- another process's -- takes it back with its proxy and network made again."""
    import uuid

    from agentsdk.workspace import DockerProvider, WorkspaceHandle, WorkspaceSpec

    workspace_id = str(uuid.uuid4())
    label = f"agentsdk.workspace={workspace_id}"
    first = DockerProvider()
    spec = WorkspaceSpec(image=DOCKER_IMAGE, egress=("example.com:443",))
    handle = await first.create(spec, {"agentsdk.workspace": workspace_id, "agentsdk.tenant": TENANT,
                                       "agentsdk.project": PROJECT})
    later = DockerProvider()
    try:
        assert _docker_left(label)["networks"], "the egress workspace never had its network"
        await first.stop_egress(handle)
        left = _docker_left(label)
        assert left["volumes"] and not left["networks"] and not left["containers"], left
        [found] = await later.list_owned({"agentsdk.workspace": workspace_id})
        await later.start_egress(WorkspaceHandle(workspace_id=workspace_id, spec=spec, labels=found.labels))
        again = _docker_left(label)
        assert again["networks"] and again["containers"], again
    finally:
        for each in await later.list_owned({"agentsdk.workspace": workspace_id}):
            await later.remove(each)
    assert _docker_left(label) == {"containers": [], "volumes": [], "networks": []}


def _docker_agent():
    from agentsdk.workspace import WorkspaceSpec

    return AgentSpec(id="coder", instructions="use", preferred_model="m:x", tool_profile=("run_command", "ask"),
                     workspace=WorkspaceSpec(image=DOCKER_IMAGE, run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL))


def _docker_script():
    return Script([("run_command", {"argv": ["sh", "-c", "echo kept > notes.txt"]}, "w0")],
                  [("ask", {}, "c1"), ("run_command", {"argv": ["cat", "notes.txt"]}, "c2")])


def _docker_runner():
    from agentsdk.workspace import DockerProvider

    return Runner({"m": _docker_script()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                  persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=DockerProvider(),
                  lease_seconds=LEASE)


async def _docker_paused(stop):
    """A run paused in its Docker workspace on two approvals, stopped by `stop`; (Runner, handle, views)."""
    first = _docker_runner()
    handle = await first.start(_docker_agent(), "go", config())
    [put] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, put.interruption.interruption_id, approve=True, principal=APPROVER)
    views = await pending(first, handle.run_id, count=2)
    await stop(first, handle)
    return first, handle, views


async def _resumed_on_docker(handle, views):
    second = _docker_runner()
    resumed = await second.resume(handle.run_id, _docker_agent(), config())
    for view in views:
        await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(resumed.result(), 120)
    await second.aclose()
    return result


@pytest.mark.docker
async def test_on_docker_a_killed_runs_workspace_is_reattached_with_its_files_by_another_provider():
    """FR-199, AC-115: on Docker, a resume by another Runner and provider finds the volume by its
    label, adopts it, and the paused run_command reads the file written before the stop."""
    first, handle, views = await _docker_paused(kill)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    try:
        result = await _resumed_on_docker(handle, views)
        assert result.status is RunStatus.COMPLETED, result.error
        [_, turn_two] = await asyncio.to_thread(tool_results, handle.run_id)
        assert turn_two[1]["is_error"] is False and "kept" in turn_two[1]["content"]
        assert await asyncio.to_thread(workspaces_of, handle.run_id) == [(workspace_id, "run_ended")]
    finally:
        await first.aclose()
    assert _docker_left(f"agentsdk.workspace={workspace_id}") == {"containers": [], "volumes": [], "networks": []}


@pytest.mark.docker
async def test_on_docker_aclose_spares_a_detached_runs_volume_for_its_resume():
    """FR-193, AC-115: on Docker, aclose() keeps a detached run's volume, unrecorded as removed, and
    the run's resume after its lease lapses reads the file written before."""
    from agentsdk.errors import RunDetached

    async def close(runner, handle):
        await runner.aclose()
        with pytest.raises(RunDetached):
            await asyncio.wait_for(handle.result(), 30)

    first, handle, views = await _docker_paused(close)
    [(workspace_id, removed)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    assert removed is None and _docker_left(f"agentsdk.workspace={workspace_id}")["volumes"]
    await wait_until(lambda: run_row(handle.run_id)[2] < run_row(handle.run_id)[3], timeout=LEASE * 4,
                     what="the detached run's lease lapsing")
    result = await _resumed_on_docker(handle, views)
    assert result.status is RunStatus.COMPLETED, result.error
    [_, turn_two] = await asyncio.to_thread(tool_results, handle.run_id)
    assert "kept" in turn_two[1]["content"]
    assert _docker_left(f"agentsdk.workspace={workspace_id}") == {"containers": [], "volumes": [], "networks": []}


# --- FR-193 and FR-197 with delegation -----------------------------------------------------------------


def _delegating():
    """A general agent that delegates, its commands waiting for approval, on a priced scripted model."""
    from dataclasses import replace

    from agentsdk.budget import BudgetPolicy
    from agentsdk.presets import general_agent
    from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, ModelRegistry

    pricing = ModelPricing(input=Decimal("0.0001"), output=Decimal("0.001"))
    registry = ModelRegistry([ModelEntry(provider="t", model_id="scripted", model_version="1", adapter_version="t/1",
                                         capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=pricing))])
    general = general_agent(model="m:scripted", image=IMAGE, budget=BudgetPolicy(run_ceiling_usd=Decimal("1")),
                            registry=registry, delegate=True, run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL,
                            max_turns=8)
    return replace(general.spec, tool_profile=(*general.spec.tool_profile, "ask")), general, registry


class Parent:
    """The parent asks and delegates in turn 1, delegates again in turn 2, then answers; its child
    runs one command, which waits for approval."""

    async def send(self, request):
        from agentsdk.delegation import DELEGATE_TOOL

        task = next(m.content for m in request.messages if m.role is Role.USER)
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        spawn = {"objective": "child: run say", "files": []}
        if task.startswith("parent"):
            if turn == 0:
                return respond(calls=[ToolCall(id="a0", name="ask", arguments={}),
                                      ToolCall(id="d0", name=DELEGATE_TOOL, arguments=spawn)])
            if turn == 1:
                return respond(calls=[ToolCall(id="d1", name=DELEGATE_TOOL, arguments=spawn)])
            return respond("parent done")
        if turn == 0:
            return respond(calls=[ToolCall(id="k0", name="run_command", arguments={"argv": ["say"]})])
        return respond("child done")


def _delegating_runner(registry, provider):
    from agentsdk.scheduler import SchedulerLimits

    return Runner({"m": Parent()}, model_registry=registry, workspace_provider=provider,
                  tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], scheduler_limits=SchedulerLimits(
                      max_tasks_per_run=1), persistence=Persistence.postgres(DSN, create_schema=False),
                  lease_seconds=LEASE)


def children_of(run_id):
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT run_id::text FROM runs WHERE parent_run_id = %s", (run_id,))]


async def test_a_detached_parents_child_ends_cancelled_and_the_resumed_task_count_holds():
    """FR-193, FR-197, AC-115: a parent detached while its delegated child waits on approval writes
    nothing on its own stream, and its child ends `cancelled` on its own rows. Resumed, its started
    spawn is OutcomeUnknown and its task count is rebuilt from its child's row, so under
    max_tasks_per_run=1 its next spawn is refused and starts no second child."""
    from agentsdk.errors import RunDetached
    from agentsdk.workspace import FakeProvider

    spec, general, registry = _delegating()
    cfg = general.config(tenant_id=TENANT, project_id=PROJECT)
    first = _delegating_runner(registry, FakeProvider(commands={"say": _say}))
    handle = await first.start(spec, "parent go", cfg)
    [ask] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, ask.interruption.interruption_id, approve=True, principal=APPROVER)
    await wait_until(lambda: bool(children_of(handle.run_id)), what="the child")
    [child] = await asyncio.to_thread(children_of, handle.run_id)
    await pending(first, child)
    before = await asyncio.to_thread(everything_written, handle.run_id)
    await first.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(handle.result(), 30)
    assert await asyncio.to_thread(everything_written, handle.run_id) == before, "the detached parent's stream grew"
    assert (await asyncio.to_thread(run_row, child))[0] == "cancelled"
    assert await asyncio.to_thread(decisions_of, child) == [("tool_approval", "reject", "cancel")]
    await wait_until(lambda: run_row(handle.run_id)[2] < run_row(handle.run_id)[3], timeout=LEASE * 4,
                     what="the lease lapsing")
    second = _delegating_runner(registry, FakeProvider(commands={"say": _say}))
    result = await asyncio.wait_for((await second.resume(handle.run_id, spec, cfg)).result(), 30)
    assert result.status is RunStatus.COMPLETED, result.error
    results = {r["tool_call_id"]: r for m in await asyncio.to_thread(tool_results, handle.run_id) for r in m}
    assert "OutcomeUnknown" in results["d0"]["provenance"]["source_uri_or_hash"]
    assert results["d1"]["is_error"] is True, "the spawn past max_tasks_per_run was not refused"
    assert await asyncio.to_thread(children_of, handle.run_id) == [child], "a second child was spawned"
    await second.aclose()


async def test_a_run_paused_then_resumed_in_process_and_working_on_is_not_detached():
    """FR-193: the paused flag goes with the turn's TOOL message, so a run that paused, was decided
    and now waits in a later turn's tool is not detached by aclose(): it completes."""
    gate = Gate("hold")
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                        Script([("ask", {}, "c0")], [("hold", {}, "c1")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(gate.entered.wait, 15)
    await runner.aclose()
    gate.release.set()
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.COMPLETED


# --- FR-200: example 47 --------------------------------------------------------------------------------


def _example(*args, env_extra=None, timeout=600):
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(REPO / "scripts" / "47_durable_pauses.py"), *args], cwd=REPO,
                          env=env, capture_output=True, text=True, timeout=timeout)


def test_example_47_offline_proves_the_in_memory_refusal_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "in-memory store" in done.stdout and "FAIL" not in done.stdout


def test_example_47_on_postgres_and_fake_provider_holds_every_check():
    done = _example("--postgres", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]})
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert "FAIL" not in done.stdout and done.stdout.count("PASS") == 7, done.stdout
    assert "FakeProvider: lost, the model told" in done.stdout


@pytest.mark.docker
def test_example_47_on_postgres_and_docker_holds_every_check():
    done = _example("--postgres", "--docker", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]}, timeout=900)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert "FAIL" not in done.stdout and done.stdout.count("PASS") == 7, done.stdout
    assert "Docker: reattached with its file" in done.stdout


async def test_a_resumed_runs_budget_is_charged_with_its_childrens_spend_and_its_usage_is_its_own():
    """FR-197, DECISION-23552895: the rebuilt BudgetGovernor counts each descendant's spend from its
    events; the run's own usage is what a run that never stopped reports."""
    from agentsdk.budget import BudgetPolicy

    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    budget = BudgetPolicy(run_ceiling_tokens=10_000)
    first, handle, view = await paused_run(ask(), Script([("ask", {}, "c0")]), budget=budget)
    child = runner_for("postgres", ask(), Script([("ask", {}, "k0")]))
    child_handle = await child.start(AGENT, "go", config(parent_run_id=handle.run_id))
    await pending(child, child_handle.run_id)
    await kill(child, child_handle)
    second = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    resumed = await second.resume(handle.run_id, AGENT, config(budget=budget))
    await wait_until(lambda: handle.run_id in second._live, what="the resumed run under way")
    lease = second._live[handle.run_id][2].budget_lease
    # Before its next call: its own first call (6 tokens) and its child's (6 tokens).
    assert lease.governor._spent_tokens == 12, lease.governor._spent_tokens
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(resumed.result(), 30)
    assert result.usage.total_tokens == 12, "the child's usage was counted as the run's own"
    for each in (first, child, second):
        await each.aclose()


# --- the mutation run's survivors, each now reached ------------------------------------------------------


class Holding:
    """A model whose call number `at` waits until released; every other call is `script`'s."""

    def __init__(self, script, at):
        self.script, self.at, self.calls = script, at, 0
        self.inside, self.release = asyncio.Event(), asyncio.Event()

    async def send(self, request):
        self.calls += 1
        if self.calls == self.at:
            self.inside.set()
            await self.release.wait()
        return await self.script.send(request)


async def test_a_command_aclose_kills_in_a_detached_run_is_never_recorded_and_stays_started():
    """FR-193, AC-115: aclose() kills the command a paused turn is running, and writes neither its
    workspace_commands row nor its WorkspaceCommandEnded; the call stays in `started`."""
    from agentsdk.errors import RunDetached
    from agentsdk.workspace import FakeProvider

    began, killed = asyncio.Event(), []

    async def block(cmd):
        began.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            killed.append(True)  # the provider's kill ends the command by cancelling it
            raise
        return 0

    runner = Runner({"m": Script([("ask", {}, "c0"), ("run_command", {"argv": ["block"]}, "c1")])},
                    tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"block": block}), lease_seconds=LEASE)
    handle = await runner.start(coder("ask"), "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(began.wait(), 15)
    before = await asyncio.to_thread(everything_written, handle.run_id)
    started = len(await asyncio.to_thread(events_of, handle.run_id, "WorkspaceCommandStarted"))
    await runner.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(handle.result(), 15)
    assert started == 1 and await asyncio.to_thread(everything_written, handle.run_id) == before
    assert await asyncio.to_thread(events_of, handle.run_id, "WorkspaceCommandEnded") == []
    assert (await asyncio.to_thread(paused, handle.run_id))[3] == [1], "the killed call left `started`"
    assert killed == [True], "the command was never killed"


async def test_a_child_writes_nothing_on_its_detached_parents_stream():
    """FR-193: a child's approval event for its top-level run is not written once that run is
    detached; while the parent is not detached, it is."""
    from agentsdk.handle import RunControl

    runner = runner_for("postgres", [], Script())
    written = []

    class Sink:
        def emit(self, event_type, payload, task_id=None):
            written.append(event_type)

    parent = RunControl()
    runner._live["top"] = (Sink(), parent, config())
    emit = runner._top_emitter("child", "top", RunControl())
    await emit("ApprovalRequested", {}, None)
    parent.detached = True
    await emit("ApprovalRequested", {}, None)
    assert written == ["ApprovalRequested"], written
    runner._live.pop("top")
    await runner.aclose()


async def test_aclose_returns_once_the_detached_runs_task_has_ended():
    """FR-193: its task ends -- aclose() waits for it, so nothing of the run outlives the close."""
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    await pending(runner, handle.run_id)
    task = runner._live[handle.run_id][1].task
    await runner.aclose()
    assert task.done(), "aclose() returned while the detached run was still ending"


async def test_a_run_in_the_model_call_after_its_paused_turn_is_not_detached():
    """FR-193: the paused flag goes with the turn's TOOL message, before the next model call."""
    model = Holding(Script([("ask", {}, "c0")]), at=2)
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], model)
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(model.inside.wait(), 15)
    closing = asyncio.ensure_future(runner.aclose())
    await asyncio.sleep(0.5)
    model.release.set()
    await asyncio.wait_for(closing, 30)
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.COMPLETED


async def test_reaping_spares_the_workspace_of_a_running_run_whose_lease_is_live(monkeypatch):
    """FR-199: a resumed run's workspace keeps its first process's labels; while its run is driven
    under a live lease no Runner reaps it, though that process is gone."""
    from agentsdk.workspace import FakeProvider, manager

    provider = FakeProvider(commands={"say": _say})
    gate = Gate("hold")
    first = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("hold", {}, "h0")])},
                   tools=[gate.tool], persistence=Persistence.postgres(DSN, create_schema=False),
                   workspace_provider=provider, lease_seconds=LEASE)
    handle = await first.start(coder("hold"), "go", config())
    await asyncio.to_thread(gate.entered.wait, 15)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    monkeypatch.setattr(manager, "is_dead", lambda owner: True)
    third = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")])},
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    await asyncio.wait_for(third.run(coder(), "go", config()), 30)
    assert workspace_id in provider._spaces, "a live run's workspace was reaped"
    gate.release.set()
    await asyncio.wait_for(handle.result(), 15)
    for each in (first, third):
        await each.aclose()


async def test_an_adopted_workspace_is_removed_by_the_resuming_runners_aclose():
    """FR-199: reattached, the workspace is one of this Runner's, so its aclose() removes it while its
    run is under way and not paused."""
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    model = Holding(_workspace_script(), at=1)  # the resumed run's first model call, after its paused turn
    second = Runner({"m": model}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    for view in views.values():
        await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(model.inside.wait(), 15)
    closing = asyncio.ensure_future(second.aclose())
    await wait_until(lambda: workspace_id not in provider._spaces, what="the adopted workspace's removal")
    model.release.set()
    await asyncio.wait_for(closing, 30)
    resumed.cancel("the test is done")  # its next turn asks an approval no one will give
    try:
        await asyncio.wait_for(resumed.result(), 15)
    except Exception:  # noqa: BLE001 - however its turn without a workspace ends
        pass
    assert await asyncio.to_thread(workspaces_of, handle.run_id) == [(workspace_id, "aclose")]
    await first.aclose()


# --- the pre-review's findings, each with its witness ------------------------------------------------


async def test_a_cancel_under_way_is_not_turned_into_a_detach_by_aclose():
    """Pre-review F2-1: handle.cancel(), then aclose() in the same tick: the run ends `cancelled`."""
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    await pending(runner, handle.run_id)
    handle.cancel("stop")
    await runner.aclose()
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.CANCELLED
    assert (await asyncio.to_thread(run_row, handle.run_id))[0] == "cancelled"


async def test_aclose_while_the_turns_tool_message_is_written_does_not_detach(monkeypatch):
    """Pre-review F2-2: the paused flag goes before the TOOL message that removes the row, so a close
    in between leaves the run to go on, never stranded `running` with no row."""
    from agentsdk.postgres import PostgresSessionStore

    real, writing = PostgresSessionStore.append, threading.Event()

    def slow(self, run_id, message, **kwargs):  # M63 (NFR-65): admits FR-211's stages
        if message.role is Role.TOOL and not writing.is_set():
            writing.set()
            time.sleep(1.0)
        return real(self, run_id, message, **kwargs)

    monkeypatch.setattr(PostgresSessionStore, "append", slow)
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(writing.wait, 15)
    assert writing.is_set(), "the TOOL message was never written"
    await runner.aclose()
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.COMPLETED


async def test_a_detached_run_leaves_the_renewer_at_once_though_it_ends_late(monkeypatch):
    """Pre-review F2-3: a detached run is dropped from the renewer at the detach, so its lease lapses
    even when its task outlives aclose()'s wait."""
    from agentsdk import api

    monkeypatch.setattr(api, "_DETACH_SECONDS", 0.2)
    entered, let_go = threading.Event(), threading.Event()

    async def stubborn(**arguments):
        entered.set()
        while not let_go.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                pass  # it ignores its cancellation until the test lets it go
        return "late"

    tool = Tool(spec=ToolSpec(name="hold", description="hold", input_schema=SCHEMA), fn=stubborn)
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), tool],
                        Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(entered.wait, 15)
    try:
        await runner.aclose()
        task = runner._live[handle.run_id][1].task
        assert not task.done(), "the witness: the run had not ended when aclose() returned"
        assert handle.run_id not in runner._renewer._held
    finally:
        let_go.set()  # a failure ends the test, never hangs it
    with pytest.raises(Exception):  # noqa: B017 - RunDetached, however the tool's end lands
        await asyncio.wait_for(handle.result(), 15)


async def test_a_resume_announces_only_the_decisions_not_already_on_the_stream():
    """Pre-review F4-1: two approvals decided before the stop -- the first call started, the second
    still to run, its decision awaited again on resume -- are announced once each."""
    gate = Gate("hold", policy=ApprovalPolicy.REQUIRE_APPROVAL)
    first = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool],
                       Script([("hold", {}, "c0"), ("ask", {}, "c1")]))
    handle = await first.start(AGENT, "go", config())
    for view in await pending(first, handle.run_id, count=2):
        await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(gate.entered.wait, 15)
    await kill(first, handle)
    gate.release.set()
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL),
                                     plain("hold", ApprovalPolicy.REQUIRE_APPROVAL)],
                        Script([("hold", {}, "c0"), ("ask", {}, "c1")]))
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED
    decided = [p["interruption"] for _, p in await asyncio.to_thread(events_of, handle.run_id, "ApprovalDecided")]
    assert len(decided) == 2 and len(set(decided)) == 2, decided
    for each in (first, second):
        await each.aclose()


async def test_a_started_command_in_a_lost_workspace_is_outcome_unknown():
    """Pre-review F4-2: a run_command that had started may have run: OutcomeUnknown with its event,
    never 'did not run'."""
    from agentsdk.workspace import FakeProvider

    began = threading.Event()

    async def block(cmd):
        began.set()
        await asyncio.Event().wait()
        return 0

    first = Runner({"m": Script([("ask", {}, "c0"), ("run_command", {"argv": ["block"]}, "c1")])},
                   tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                   persistence=Persistence.postgres(DSN, create_schema=False),
                   workspace_provider=FakeProvider(commands={"block": block}), lease_seconds=LEASE)
    handle = await first.start(coder("ask"), "go", config())
    [view] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(began.wait, 15)
    await kill(first, handle)
    second = Runner({"m": Script([("ask", {}, "c0"), ("run_command", {"argv": ["block"]}, "c1")])},
                    tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=FakeProvider(commands={"block": block}), lease_seconds=LEASE)
    result = await asyncio.wait_for((await second.resume(handle.run_id, coder("ask"), config())).result(), 30)
    assert result.status is RunStatus.COMPLETED
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert "OutcomeUnknown" in results[1]["provenance"]["source_uri_or_hash"]
    [(_, payload)] = await asyncio.to_thread(events_of, handle.run_id, "ToolOutcomeUnknown")
    assert payload["tool_call_id"] == "c1"
    for each in (first, second):
        await each.aclose()


async def test_the_claim_takes_a_lapsed_running_run_without_a_paused_turn_and_no_live_one():
    """Pre-review F3-1 pinned that a run without a paused turn is not claimed; FR-204 (M60) removes that
    requirement, so a lapsed running run is claimed whatever its turn record. A live lease is still
    not taken."""
    gate = Gate("hold")
    held = runner_for("postgres", [gate.tool], Script([("hold", {}, "c0")]))
    handle = await held.start(AGENT, "go", config())
    await asyncio.to_thread(gate.entered.wait, 15)
    runs = held._persistence.runs
    live = await asyncio.to_thread(runs.claim, handle.run_id, TENANT, PROJECT, "someone:1:1:r:t", LEASE)
    assert live is None and (await asyncio.to_thread(run_row, handle.run_id))[1] != "someone:1:1:r:t"
    await kill(held, handle)
    gate.release.set()
    claimed = await asyncio.to_thread(runs.claim, handle.run_id, TENANT, PROJECT, "someone:1:1:r:t", LEASE)
    assert claimed is not None
    assert (await asyncio.to_thread(run_row, handle.run_id))[1] == "someone:1:1:r:t"
    await held.aclose()


async def test_a_changed_tool_hash_blocks_its_call_and_its_pending_approval_is_decided_cancel():
    """FR-197, NFR-36, pre-review F4-3: an approved call whose tool's hash is no longer the approved
    one is blocked on resume; when its approval was still pending it is decided `cancel`."""
    first, handle, view = await paused_run([plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                                           Script([("ask", {}, "c0")]))
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE interruptions SET request = request || '{\"tool_hash\": \"approved-before\"}'::jsonb"
                     " WHERE interruption_id = %s", (view.interruption.interruption_id,))
    ran = []
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL, ran=ran)],
                        Script([("ask", {}, "c0")]))
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == []
    [results] = await asyncio.to_thread(tool_results, handle.run_id)
    assert "ToolBlocked" in results[0]["provenance"]["source_uri_or_hash"]
    assert await asyncio.to_thread(decisions_of, handle.run_id) == [("tool_approval", "reject", "cancel")]
    for each in (first, second):
        await each.aclose()


async def test_a_runner_does_not_resume_a_run_it_still_drives():
    """Pre-review F3-3: refused `live lease` before anything is written."""
    from agentsdk.errors import RunNotResumable

    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    await pending(runner, handle.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:  # even with its lease lapsed in the store
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
                     (handle.run_id,))
    with pytest.raises(RunNotResumable) as refused:
        await runner.resume(handle.run_id, AGENT, config())
    assert refused.value.reason == "live lease"
    handle.cancel("done")
    await asyncio.wait_for(handle.result(), 15)
    await runner.aclose()


async def test_a_run_closed_straight_after_its_resume_is_detached_and_resumable_again():
    """Pre-review (Sonnet F3): aclose() before the resumed turn has begun detaches it, its workspace
    kept, rather than failing it."""
    from agentsdk.errors import RunDetached
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    second = Runner({"m": _workspace_script()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    await second.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(resumed.result(), 15)
    assert (await asyncio.to_thread(run_row, handle.run_id))[0] == "running"
    assert await asyncio.to_thread(paused, handle.run_id) is not None
    await wait_until(lambda: run_row(handle.run_id)[2] < run_row(handle.run_id)[3], timeout=LEASE * 4,
                     what="the lease lapsing")
    third, result = await _resumed_in(provider, handle, views, ["c1", "c2"])
    assert result.status is RunStatus.COMPLETED, result.error
    for each in (first, third):
        await each.aclose()


async def test_a_taken_over_runners_aclose_leaves_the_adopters_workspace():
    """Pre-review (Sonnet F2), FR-193: a run that lost its lease frees its slot and its space, so its
    Runner's aclose() never removes the workspace the run's new owner adopted."""
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    assert first._workspaces.slots.held == 0 and not first._workspaces.spaces, "the lost run kept its slot"
    model = Holding(_workspace_script(), at=1)
    second = Runner({"m": model}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    for view in views.values():
        await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(model.inside.wait(), 15)
    await first.aclose()
    assert workspace_id in provider._spaces, "the old Runner's aclose() removed the adopted workspace"
    assert await asyncio.to_thread(workspaces_of, handle.run_id) == [(workspace_id, None)]
    model.release.set()
    resumed.cancel("the test is done")
    try:
        await asyncio.wait_for(resumed.result(), 15)
    except Exception:  # noqa: BLE001
        pass
    await second.aclose()


async def test_a_detached_egress_workspace_stops_its_proxy_and_recorder_then_reattaches_with_it():
    """FR-193, FR-199, pre-review (Sonnet F5): detached, an egress workspace's proxy is stopped and
    its recorder ends; reattached, the proxy is started again."""
    from agentsdk.errors import RunDetached
    from agentsdk.workspace import FakeProvider, WorkspaceSpec

    spec = AgentSpec(id="coder", instructions="use", preferred_model="m:x", tool_profile=("run_command", "ask"),
                     workspace=WorkspaceSpec(image=IMAGE, egress=("example.com:443",),
                                             run_command_approval=ApprovalPolicy.AUTO))
    provider = FakeProvider(commands={"say": _say})

    def made():
        return Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("ask", {}, "c1")])},
                      tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                      persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                      lease_seconds=LEASE)

    first = made()
    handle = await first.start(spec, "go", config())
    [view] = await pending(first, handle.run_id)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    [space] = list(first._workspaces.spaces)
    assert provider._spaces[workspace_id].proxy is not None and space.recorder is not None
    await first.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(handle.result(), 15)
    assert provider._spaces[workspace_id].proxy is None, "the detached workspace's proxy still runs"
    await asyncio.sleep(0.1)
    assert space.recorder.done(), "the detached workspace's recorder still waits"
    await wait_until(lambda: run_row(handle.run_id)[2] < run_row(handle.run_id)[3], timeout=LEASE * 4,
                     what="the lease lapsing")
    second = made()
    resumed = await second.resume(handle.run_id, spec, config())
    await wait_until(lambda: provider._spaces[workspace_id].proxy is not None, what="the proxy started again")
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    assert (await asyncio.wait_for(resumed.result(), 30)).status is RunStatus.COMPLETED
    await second.aclose()


async def test_a_workspace_whose_egress_cannot_start_again_is_lost():
    """FR-199: a reattach whose provider cannot start the workspace again takes the lost branch."""
    from agentsdk.loop import WORKSPACE_LOST
    from agentsdk.workspace import FakeProvider

    class Broken(FakeProvider):
        async def start_egress(self, handle):
            raise RuntimeError("the proxy cannot start")

    provider = Broken(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    second, result = await _resumed_in(provider, handle, views, ["c1"])
    assert result.status is RunStatus.COMPLETED, result.error
    with psycopg.connect(DSN) as conn:
        told = [r[0] for r in conn.execute("SELECT content FROM messages WHERE run_id = %s AND role = 'user'",
                                           (handle.run_id,))]
    assert WORKSPACE_LOST in told
    assert second._workspaces.slots.held == 0, "the failed reattach kept its slot"
    for each in (first, second):
        await each.aclose()


async def test_reaping_spares_every_run_labelled_workspace_when_the_store_cannot_answer(monkeypatch):
    """FR-199: failing closed -- a store that cannot say which runs are paused spares them all; a
    workspace of no run is reaped as before."""
    from agentsdk.postgres import PostgresWorkspaceStore
    from agentsdk.workspace import FakeProvider, manager

    provider = FakeProvider(commands={"put": _put, "cat": _cat, "say": _say})
    first, handle, _ = await _paused_in_its_workspace(provider)
    [(paused_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    stray = await provider.create(coder().workspace, {"agentsdk.owner": "gone", "agentsdk.workspace": "stray",
                                                      "agentsdk.tenant": TENANT, "agentsdk.project": PROJECT})
    asked = []

    def unanswered(self, run_ids):
        asked.append(run_ids)
        raise RuntimeError("the store cannot answer")

    monkeypatch.setattr(PostgresWorkspaceStore, "resumable_runs", unanswered)
    monkeypatch.setattr(manager, "is_dead", lambda owner: True)
    third = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")])},
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    await asyncio.wait_for(third.run(coder(), "go", config()), 30)
    assert asked, "the store was never asked"
    assert paused_id in provider._spaces and stray.workspace_id not in provider._spaces
    for each in (first, third):
        await each.aclose()


async def test_a_plain_child_writes_no_paused_turn():
    """FR-196, P6-D7 (pre-review, Sonnet item 8): a child given no lease, its parent having no budget,
    writes no row, so aclose() cancels it rather than detach it."""
    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first, handle, _ = await paused_run(ask(), Script([("ask", {}, "c0")]))
    child = runner_for("postgres", ask(), Script([("ask", {}, "k0")]))
    child_handle = await child.start(AGENT, "go", config(parent_run_id=handle.run_id))
    await pending(child, child_handle.run_id)
    assert await asyncio.to_thread(paused, child_handle.run_id) is None
    assert child._live[child_handle.run_id][1].paused is False
    await child.aclose()
    child_handle.cancel("done")
    assert (await asyncio.wait_for(child_handle.result(), 15)).status is RunStatus.CANCELLED
    await first.aclose()


def test_a_paused_run_whose_loop_is_shut_down_without_aclose_ends_cancelled():
    """FR-193, AC-115: an event loop shut down without aclose() ends the paused run `cancelled`."""
    found = {}

    async def go():
        runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
        handle = await runner.start(AGENT, "go", config())
        await pending(runner, handle.run_id)
        found["run_id"] = handle.run_id  # and the loop ends here, the run still paused

    asyncio.run(go())
    assert run_row(found["run_id"])[0] == "cancelled"
    assert decisions_of(found["run_id"]) == [("tool_approval", "reject", "cancel")]
    assert paused(found["run_id"]) is None


async def test_a_run_cancelled_while_its_recorded_pause_is_announced_decides_it_cancel(monkeypatch):
    """FR-116 (M58 regression gate): the pause is recorded, then announced; a cancel landing in the
    ApprovalRequested emit ends the run with the pause decided cancel -- it was left undecided, the
    turn's waits not yet holding what was recorded."""
    from agentsdk.events import EventType
    from agentsdk.loop import AgentLoop

    original, entered = AgentLoop._emit_approval, asyncio.Event()

    async def held(self, event_type, payload, node_id):
        if event_type == EventType.APPROVAL_REQUESTED:
            entered.set()
            await asyncio.Event().wait()  # the cancel lands here
        return await original(self, event_type, payload, node_id)

    monkeypatch.setattr(AgentLoop, "_emit_approval", held)
    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    await asyncio.wait_for(entered.wait(), 15)
    assert await asyncio.to_thread(interruption_count, handle.run_id) == 1  # recorded before it is announced
    handle.cancel("stop")
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.CANCELLED
    assert await asyncio.to_thread(decisions_of, handle.run_id) == [("tool_approval", "reject", "cancel")]
    await runner.aclose()


async def test_a_resume_cancelled_before_it_reads_each_pending_interruption_decides_them_all_cancel(monkeypatch):
    """FR-116, FR-197 (M58 regression gate sweep): a resumed turn cancelled while it resolves its first
    paused call -- the second's interruption not yet read -- decides both cancel, not only the one read."""
    from agentsdk.executor import ToolExecutor

    def tools():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    def script():
        return Script([("ask", {"x": "1"}, "c1"), ("ask", {"x": "2"}, "c2")])

    first = runner_for("postgres", tools(), script())
    handle = await first.start(AGENT, "go", config())
    await pending(first, handle.run_id, count=2)
    await kill(first, handle)
    entered = asyncio.Event()

    async def held(self, call, interruption_id=None, request=None, started=False):  # M59: resumed takes started
        entered.set()
        await asyncio.Event().wait()  # the first paused call: the cancel lands here

    monkeypatch.setattr(ToolExecutor, "resumed", held)
    second = runner_for("postgres", tools(), script())
    resumed = await second.resume(handle.run_id, AGENT, config())
    await asyncio.wait_for(entered.wait(), 15)
    resumed.cancel("stop")
    assert (await asyncio.wait_for(resumed.result(), 15)).status is RunStatus.CANCELLED
    assert await asyncio.to_thread(decisions_of, handle.run_id) == [("tool_approval", "reject", "cancel")] * 2
    await second.aclose()
    await first.aclose()


@pytest.mark.parametrize("field", ["instructions_hash", "workspace", "gate_policy", "mcp_servers",
                                   "max_output_tokens", "reasoning_effort", "scheduler_limits", "role_turns"])
async def test_a_resume_compares_every_other_manifest_field(field):
    """FR-197: each field the store's manifest holds is compared; one changed is refused by name."""
    from agentsdk.errors import RunNotResumable

    first, handle, _ = await paused_run([plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    with psycopg.connect(DSN, autocommit=True) as conn:
        kind = conn.execute("SELECT data_type FROM information_schema.columns WHERE table_name = 'execution_manifests'"
                            " AND column_name = %s", (field,)).fetchone()[0]
        # A value of the shape each column's check allows, unlike the run's.
        shaped = {"workspace": "'{\"provider\": \"another\"}'::jsonb", "mcp_servers": "'[{\"alias\": \"another\"}]'::jsonb",
                  "role_turns": "'{\"another\": 1}'::jsonb"}
        value = shaped.get(field) or {"jsonb": "'\"changed\"'::jsonb", "text": "'changed'"}.get(kind, "12345")
        conn.execute(f"UPDATE execution_manifests SET {field} = {value} WHERE run_id = %s", (handle.run_id,))
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    with pytest.raises(RunNotResumable) as refused:
        await second.resume(handle.run_id, AGENT, config())
    assert refused.value.reason == f"mismatch: {field}", refused.value.reason
    for each in (first, second):
        await each.aclose()


async def test_a_resumed_run_opens_a_new_invoke_agent_span():
    """FR-197: telemetry opens a new invoke_agent span for the resumed handle's stream."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentsdk.events import EventType
    from agentsdk.telemetry import OpenTelemetryExporter

    memory = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(memory))
    exporter = OpenTelemetryExporter(provider)
    first, handle, view = await paused_run([plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                                           Script([("ask", {}, "c0")]))
    second = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    try:
        resumed = await second.resume(handle.run_id, AGENT, config())
        exporter.export(resumed)
        await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
        assert (await asyncio.wait_for(resumed.result(), 30)).status is RunStatus.COMPLETED
        assert await asyncio.to_thread(exporter.flush, 15)
        streamed = [event async for event in resumed.events()]
        assert streamed[0].event_type is EventType.RUN_RESUMED and streamed[-1].event_type is EventType.RUN_COMPLETED
    finally:
        exporter.shutdown(15)
    spans = [s for s in memory.get_finished_spans() if s.attributes.get("gen_ai.operation.name") == "invoke_agent"]
    assert len(spans) == 1, [s.name for s in memory.get_finished_spans()]
    for each in (first, second):
        await each.aclose()


@pytest.mark.docker
async def test_on_docker_a_killed_processs_egress_workspace_is_taken_back_with_a_fresh_proxy():
    """FR-199, pre-review F6-1: a process that died left its proxy running and its network made;
    another provider removes them and starts the proxy again, the volume kept."""
    import subprocess
    import uuid

    from agentsdk.workspace import DockerProvider, WorkspaceHandle, WorkspaceSpec

    workspace_id = str(uuid.uuid4())
    label = f"agentsdk.workspace={workspace_id}"
    spec = WorkspaceSpec(image=DOCKER_IMAGE, egress=("example.com:443",))
    dead = DockerProvider()
    await dead.create(spec, {"agentsdk.workspace": workspace_id, "agentsdk.tenant": TENANT,
                             "agentsdk.project": PROJECT})
    later = DockerProvider()
    try:
        before = subprocess.run(["docker", "ps", "-q", "--filter", f"label={label}"], capture_output=True, text=True,
                                timeout=60).stdout.split()
        assert before, "the witness: the dead process's proxy was still running"
        [found] = await later.list_owned({"agentsdk.workspace": workspace_id})
        await later.start_egress(WorkspaceHandle(workspace_id=workspace_id, spec=spec, labels=found.labels))
        after = _docker_left(label)
        assert after["volumes"] and after["networks"] and after["containers"], after
        assert set(after["containers"]).isdisjoint(before), "the dead process's proxy was kept"
    finally:
        for each in await later.list_owned({"agentsdk.workspace": workspace_id}):
            await later.remove(each)
    assert _docker_left(label) == {"containers": [], "volumes": [], "networks": []}


def test_a_detached_runs_mcp_writes_are_refused():
    """Pre-review F1-1: an MCP input request's writes, made as the run, are refused once detached."""
    from agentsdk.errors import RunLeaseLost
    from agentsdk.handle import RunControl
    from agentsdk.mcp import _as_run

    class Holder:
        _live = {}

    control = RunControl()
    control.owner = "me:1:1:r:t"
    Holder._live["r1"] = (None, control, None)
    assert _as_run(Holder, "r1") == (control, {"owner": "me:1:1:r:t"})
    control.detached = True
    with pytest.raises(RunLeaseLost):
        _as_run(Holder, "r1")


async def test_a_reattach_waits_for_a_slot_no_longer_than_setup(monkeypatch):
    """Pre-review F5-1: with every slot held, a reattach is refused within the setup bound rather
    than waiting for ever."""
    from agentsdk.errors import WorkspaceUnavailable
    from agentsdk.workspace import FakeProvider, manager
    from agentsdk.workspace.records import InMemoryWorkspaceStore

    monkeypatch.setattr(manager, "SETUP_SECONDS", 0.3)
    provider = FakeProvider()
    handle = await provider.create(coder().workspace, {"agentsdk.workspace": "kept-one"})
    store = InMemoryWorkspaceStore()
    spaces = manager.WorkspaceManager(provider, lambda: store, max_concurrent=1)
    assert await spaces.slots.take(None)  # the one slot, held by another run

    async def emit(kind, payload):
        return None

    async def call(function, *args):
        return await asyncio.to_thread(function, *args)

    binding = spaces.for_run(coder().workspace, TENANT, PROJECT, "run-1", emit, call)
    started = time.monotonic()
    with pytest.raises(WorkspaceUnavailable):
        await binding.reattach(handle.workspace_id)
    assert time.monotonic() - started < 5
    assert spaces.slots.held == 1 and binding.handle is None


async def test_a_detached_run_that_ends_late_still_keeps_its_workspace(monkeypatch):
    """FR-193: aclose() spares a detached run's workspace itself, so one whose task outlives the wait
    is not removed by the closing sweep."""
    from agentsdk import api
    from agentsdk.workspace import FakeProvider

    monkeypatch.setattr(api, "_DETACH_SECONDS", 0.2)
    entered, let_go = threading.Event(), threading.Event()

    async def stubborn(**arguments):
        entered.set()
        while not let_go.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                pass
        return "late"

    provider = FakeProvider(commands={"say": _say})
    runner = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("ask", {}, "c1"), ("hold", {}, "c2")])},
                    tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL),
                           Tool(spec=ToolSpec(name="hold", description="hold", input_schema=SCHEMA), fn=stubborn)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    handle = await runner.start(coder("ask", "hold"), "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(entered.wait, 15)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    try:
        await runner.aclose()
        assert not runner._live[handle.run_id][1].task.done(), "the witness: the run was still ending"
        assert workspace_id in provider._spaces, "the closing sweep removed a detached run's workspace"
        assert await asyncio.to_thread(workspaces_of, handle.run_id) == [(workspace_id, None)]
    finally:
        let_go.set()  # a failure ends the test, never hangs it
    with pytest.raises(Exception):  # noqa: B017 - RunDetached
        await asyncio.wait_for(handle.result(), 15)


async def test_an_orphans_workspace_is_removed_by_its_old_runners_aclose():
    """FR-193, FR-197: a child taken as an orphan and ended by the resume is driven by no one, so its
    old Runner's aclose() removes its workspace -- unlike an adopted one's (the test above)."""
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"say": _say})

    def ask():
        return [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)]

    first, handle, view = await paused_run(ask(), Script([("ask", {}, "c0")]))
    child = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("ask", {}, "k1")])}, tools=ask(),
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    child_handle = await child.start(coder("ask"), "go", config(parent_run_id=handle.run_id))
    await pending(child, child_handle.run_id)
    [(child_space, _)] = await asyncio.to_thread(workspaces_of, child_handle.run_id)
    second = runner_for("postgres", ask(), Script([("ask", {}, "c0")]))
    resumed = await second.resume(handle.run_id, AGENT, config())  # takes the child, which ends cancelled
    try:
        await asyncio.wait_for(child_handle.result(), 15)
    except Exception:  # noqa: BLE001 - RunLeaseLost: the child's Runner hears it was taken
        pass
    assert (await asyncio.to_thread(run_row, child_handle.run_id))[0] == "cancelled"
    assert child_space in provider._spaces, "the witness: the taken child's workspace outlived its run"
    await child.aclose()
    assert child_space not in provider._spaces, "an ended orphan's workspace was left behind"
    assert await asyncio.to_thread(workspaces_of, child_handle.run_id) == [(child_space, "aclose")]
    await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.wait_for(resumed.result(), 30)
    for each in (first, second):
        await each.aclose()


async def test_aclose_still_retries_its_own_live_runs_workspace_whose_removal_failed():
    """NFR-55, FR-151: a live run's workspace whose first removal fails is removed by the closing
    sweep, as before M57 -- the rule that keeps a workspace another Runner drives is not applied to
    this Runner's own."""
    from agentsdk.workspace import FakeProvider

    class Flaky(FakeProvider):
        failed = 0

        async def remove(self, handle):
            if not Flaky.failed:
                Flaky.failed += 1
                raise RuntimeError("the daemon did not answer")
            await super().remove(handle)

    provider = Flaky(commands={"say": _say})
    gate = Gate("hold")
    runner = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("hold", {}, "h0")])},
                    tools=[gate.tool], persistence=Persistence.postgres(DSN, create_schema=False),
                    workspace_provider=provider, lease_seconds=LEASE)
    handle = await runner.start(coder("hold"), "go", config())
    await asyncio.to_thread(gate.entered.wait, 15)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    try:
        await runner.aclose()
        assert Flaky.failed == 1, "the witness: the first removal never failed"
        assert workspace_id not in provider._spaces, "the sweep left this Runner's own live run's workspace"
    finally:
        gate.release.set()
    try:
        await asyncio.wait_for(handle.result(), 15)
    except Exception:  # noqa: BLE001 - however its run ends without its workspace
        pass


async def test_reaping_spares_the_workspace_of_a_run_whose_live_lease_a_gone_process_holds(monkeypatch):
    """FR-199, FR-151, amended by FR-205 (M60, P6-D28): a killed Runner's lease is unlapsed for up to
    lease_seconds. M57 reaped its workspace; from M60 every running top-level leased run's workspace is
    spared whatever its owner's state, and nothing is released while its lease is live."""
    import uuid

    from agentsdk import leases
    from agentsdk.postgres import PostgresWorkspaceStore
    from agentsdk.workspace import FakeProvider, manager
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    gone = f"{host}:{pid}:{int(start) + 1}"
    assert workspace_owner.is_dead(gone), "the witness: the gone label reads as alive"
    provider = FakeProvider(commands={"say": _say})
    gate = Gate("hold")
    first = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")], [("hold", {}, "h0")])},
                   tools=[gate.tool], persistence=Persistence.postgres(DSN, create_schema=False),
                   workspace_provider=provider, lease_seconds=LEASE)
    real_owner = leases.new_owner
    monkeypatch.setattr(leases, "new_owner", lambda runner_id: f"{gone}:{runner_id}:{uuid.uuid4().hex[:12]}")
    handle = await first.start(coder("hold"), "go", config())
    monkeypatch.setattr(leases, "new_owner", real_owner)
    try:
        await asyncio.to_thread(gate.entered.wait, 15)
        [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
        store = PostgresWorkspaceStore(DSN)
        spared = await asyncio.to_thread(store.resumable_runs, [handle.run_id])
        assert spared == {handle.run_id} and not spared.released, \
            "a live lease a gone process holds did not spare its run, or released it"
        monkeypatch.setattr(manager, "is_dead", lambda owner: True)
        third = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")])},
                       persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                       lease_seconds=LEASE)
        await asyncio.wait_for(third.run(coder(), "go", config()), 30)
        assert workspace_id in provider._spaces, "the killed Runner's workspace was reaped"
        assert workspace_id not in provider.released, "a live lease's workspace was released"
    finally:
        gate.release.set()
    try:
        await asyncio.wait_for(handle.result(), 15)
    except Exception:  # noqa: BLE001 - however its run ends without its workspace
        pass
    for each in (first, third):
        await each.aclose()


async def test_reaping_spares_a_paused_runs_workspace_while_a_gone_process_still_holds_its_lease(monkeypatch):
    """FR-199: killed while paused, its lease unlapsed: the paused turn alone spares the workspace,
    whatever the holder's process -- resuming needs it."""
    from agentsdk.postgres import PostgresWorkspaceStore
    from agentsdk.workspace import FakeProvider, manager
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    gone = f"{host}:{pid}:{int(start) + 1}:runner:token"
    provider = FakeProvider(commands={"put": _put, "cat": _cat, "say": _say})
    first, handle, _ = await _paused_in_its_workspace(provider)
    [(paused_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    with psycopg.connect(DSN, autocommit=True) as conn:  # the moments after the kill: unlapsed
        conn.execute("UPDATE runs SET owner = %s, lease_expires_at = now() + interval '60 seconds'"
                     " WHERE run_id = %s", (gone, handle.run_id))
    assert workspace_owner.is_dead(gone.rsplit(":", 2)[0]), "the witness: the holder reads as alive"
    assert handle.run_id in await asyncio.to_thread(PostgresWorkspaceStore(DSN).resumable_runs, [handle.run_id])
    monkeypatch.setattr(manager, "is_dead", lambda owner: True)
    third = Runner({"m": Script([("run_command", {"argv": ["say"]}, "s0")])},
                   persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                   lease_seconds=LEASE)
    done = await asyncio.wait_for(third.run(coder(), "go", config()), 30)  # its first workspace reaps first
    assert done.status is RunStatus.COMPLETED
    assert paused_id in provider._spaces, "a paused run's workspace was reaped"
    for each in (first, third):
        await each.aclose()


# --- M57 round 1 (Fable 5.2): F1 to F4 -------------------------------------------------------------------


def test_the_loop_writes_a_tool_message_only_through_the_helper_that_clears_the_paused_flag():
    """Round 1 F1: every TOOL message removes the turn's paused_turns row, so each is written by
    `_append_tool`, which clears the flag first; a fourth site would strand a run aclose() detaches."""
    import ast
    import inspect

    from agentsdk import loop

    tree = ast.parse(inspect.getsource(loop))
    sites = []
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and any(
                        k.arg == "role" and ast.unparse(k.value) == "Role.TOOL" for k in node.keywords):
                    sites.append(function.name)
    assert sites == ["_append_tool"], sites
    [helper] = [f for f in ast.walk(tree) if isinstance(f, ast.AsyncFunctionDef) and f.name == "_append_tool"]
    first = [s for s in helper.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))][0]
    assert ast.unparse(first) == "self._paused = False", ast.unparse(first)


async def test_aclose_while_a_cancelled_turns_tool_message_is_written_does_not_strand_the_run(monkeypatch):
    """Round 1 F1, FR-193: a call raising CancelledError ends the turn with its cancelled TOOL message,
    which removes the row; a close during that write does not detach the run, which ends cancelled."""
    from agentsdk.postgres import PostgresSessionStore

    real, writing = PostgresSessionStore.append, threading.Event()

    def slow(self, run_id, message, **kwargs):  # M63 (NFR-65): admits FR-211's stages
        if message.role is Role.TOOL and not writing.is_set():
            writing.set()
            time.sleep(1.0)
        return real(self, run_id, message, **kwargs)

    async def collaborator(**arguments):
        raise asyncio.CancelledError()

    tool = Tool(spec=ToolSpec(name="hold", description="hold", input_schema=SCHEMA,
                              approval_policy=ApprovalPolicy.REQUIRE_APPROVAL), fn=collaborator)
    monkeypatch.setattr(PostgresSessionStore, "append", slow)
    runner = runner_for("postgres", [tool], Script([("hold", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config())
    [view] = await pending(runner, handle.run_id)
    await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await asyncio.to_thread(writing.wait, 15)
    assert writing.is_set(), "the witness: the cancelled turn's TOOL message was never written"
    await runner.aclose()
    result = await asyncio.wait_for(handle.result(), 15)
    assert result.status is RunStatus.CANCELLED, result.status
    assert (await asyncio.to_thread(run_row, handle.run_id))[0] == "cancelled"
    assert await asyncio.to_thread(paused, handle.run_id) is None


async def test_aclose_before_a_resumed_turn_continues_detaches_it_and_keeps_its_reattached_workspace(monkeypatch):
    """Round 1 F2, FR-193, FR-199: building the resumed run's loop does not clear the paused flag
    resume() set, so a close while the loop reads its history detaches it, its reattached workspace
    and files kept, rather than removing them."""
    from agentsdk.errors import RunDetached
    from agentsdk.postgres import PostgresSessionStore
    from agentsdk.workspace import FakeProvider

    provider = FakeProvider(commands={"put": _put, "cat": _cat})
    first, handle, views = await _paused_in_its_workspace(provider)
    [(workspace_id, _)] = await asyncio.to_thread(workspaces_of, handle.run_id)
    real, armed, reading = PostgresSessionStore.history, threading.Event(), threading.Event()

    def slow(self, run_id):
        if armed.is_set() and not reading.is_set():
            reading.set()
            time.sleep(1.0)
        return real(self, run_id)

    monkeypatch.setattr(PostgresSessionStore, "history", slow)
    second = Runner({"m": _workspace_script()}, tools=[plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)],
                    persistence=Persistence.postgres(DSN, create_schema=False), workspace_provider=provider,
                    lease_seconds=LEASE)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    armed.set()
    await asyncio.to_thread(reading.wait, 15)
    assert reading.is_set(), "the witness: the resumed loop never read its history"
    await second.aclose()
    with pytest.raises(RunDetached):
        await asyncio.wait_for(resumed.result(), 15)
    assert workspace_id in provider._spaces, "the reattached workspace was removed"
    assert provider._spaces[workspace_id].files.read("notes.txt") == b"kept"
    assert await asyncio.to_thread(paused, handle.run_id) is not None
    await wait_until(lambda: run_row(handle.run_id)[2] < run_row(handle.run_id)[3], timeout=LEASE * 4,
                     what="the lease lapsing")
    third, result = await _resumed_in(provider, handle, views, ["c1", "c2"])
    assert result.status is RunStatus.COMPLETED, result.error
    for each in (first, third):
        await each.aclose()


async def test_resuming_another_tenancys_run_this_runner_drives_is_unknown():
    """Round 1 F3, FR-197, NFR-58: the tenancy is read before `live lease`, so a run of another
    tenancy is `unknown` whether or not this Runner drives it."""
    from agentsdk.errors import RunNotResumable

    runner = runner_for("postgres", [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL)], Script([("ask", {}, "c0")]))
    handle = await runner.start(AGENT, "go", config(tenant=OTHER_TENANT))
    await pending(runner, handle.run_id, tenant=OTHER_TENANT)
    with pytest.raises(RunNotResumable) as refused:
        await runner.resume(handle.run_id, AGENT, config())
    assert refused.value.reason == "unknown"
    with pytest.raises(RunNotResumable) as own:  # the control: in its own tenancy, live lease
        await runner.resume(handle.run_id, AGENT, config(tenant=OTHER_TENANT))
    assert own.value.reason == "live lease"
    handle.cancel("done")
    await asyncio.wait_for(handle.result(), 15)
    await runner.aclose()


async def test_a_call_rejected_before_the_stop_is_finished_and_its_event_written_once():
    """Round 1 F4, FR-196: a call refused by its decision is recorded finished, so the resumed turn
    keeps its result and writes its ToolCalled event no second time."""
    gate = Gate("hold", policy=ApprovalPolicy.REQUIRE_APPROVAL)
    tools = [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), gate.tool]
    first = runner_for("postgres", tools, Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    handle = await first.start(AGENT, "go", config())
    views = {v.interruption.tool_call_id: v for v in await pending(first, handle.run_id, count=2)}
    await first.decide(TENANT, PROJECT, views["c0"].interruption.interruption_id, approve=False, principal=APPROVER)
    await first.decide(TENANT, PROJECT, views["c1"].interruption.interruption_id, approve=True, principal=APPROVER)
    try:
        await asyncio.to_thread(gate.entered.wait, 15)
        assert gate.entered.is_set(), "the witness: the approved call never ran"
        row = await asyncio.to_thread(paused, handle.run_id)
        assert "0" in row[1], f"the rejected call is not finished: {row[1]}"
        await kill(first, handle)
    finally:
        gate.release.set()
    second = runner_for("postgres", tools, Script([("ask", {}, "c0"), ("hold", {}, "c1")]))
    result = await asyncio.wait_for((await second.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED, result.error
    called = [p for t, p in await asyncio.to_thread(events_of, handle.run_id, "ToolCalled")
              if p.get("tool_call_id") == "c0"]
    assert len(called) == 1, called
    [results] = (await asyncio.to_thread(tool_results, handle.run_id))[-1:]
    assert results[0]["is_error"] and gate.ran == 1
    for each in (first, second):
        await each.aclose()


async def _stopped_in(runner, handle, gate):
    """The run stopped as a killed process stops it, while `gate`'s call runs."""
    try:
        await asyncio.to_thread(gate.entered.wait, 15)
        assert gate.entered.is_set(), "the witness: the held call never ran"
        await kill(runner, handle)
    finally:
        gate.release.set()


def _called(run_id, call_id, kind="ToolCalled"):
    return [p for _, p in events_of(run_id, kind) if p.get("tool_call_id") == call_id]


async def test_a_second_resume_keeps_an_outcome_unknown_and_writes_its_event_once():
    """Round 1 F4 swept, FR-196, FR-198: a started call reported OutcomeUnknown by a resume is
    recorded finished, so a second stop and resume report it no second time."""
    held, later = Gate("hold", policy=ApprovalPolicy.REQUIRE_APPROVAL), Gate("free", policy=ApprovalPolicy.REQUIRE_APPROVAL)
    script = lambda: Script([("hold", {}, "c0"), ("free", {}, "c1")])  # noqa: E731
    first = runner_for("postgres", [held.tool, later.tool], script())
    handle = await first.start(AGENT, "go", config())
    for view in await pending(first, handle.run_id, count=2):
        await first.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True, principal=APPROVER)
    await _stopped_in(first, handle, held)
    second = runner_for("postgres", [held.tool, later.tool], script())
    resumed = await second.resume(handle.run_id, AGENT, config())
    await _stopped_in(second, resumed, later)
    assert len(await asyncio.to_thread(_called, handle.run_id, "c0", "ToolOutcomeUnknown")) == 1, "the witness"
    assert "0" in (await asyncio.to_thread(paused, handle.run_id))[1], "the OutcomeUnknown is not finished"
    third = runner_for("postgres", [held.tool, later.tool], script())
    result = await asyncio.wait_for((await third.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED, result.error
    assert len(await asyncio.to_thread(_called, handle.run_id, "c0", "ToolOutcomeUnknown")) == 1
    assert len(await asyncio.to_thread(_called, handle.run_id, "c1", "ToolOutcomeUnknown")) == 1
    assert held.ran == 1 and later.ran == 1
    for each in (first, second, third):
        await each.aclose()


async def test_a_second_resume_keeps_a_failed_re_resolution_and_a_resumed_rejection():
    """Round 1 F4 swept, FR-196: a call whose tool changed by the resume (blocked), and one rejected after it,
    are recorded finished, so a second stop and resume decide neither again."""
    gate = Gate("hold", policy=ApprovalPolicy.REQUIRE_APPROVAL)
    script = lambda: Script([("ask", {}, "c0"), ("read", {}, "c1"), ("hold", {}, "c2")])  # noqa: E731
    later_tools = [plain("ask", ApprovalPolicy.REQUIRE_APPROVAL), plain("read", ApprovalPolicy.REQUIRE_APPROVAL),
                   gate.tool]
    first = runner_for("postgres", later_tools, script())
    handle = await first.start(AGENT, "go", config())
    asked = {v.interruption.tool_call_id: v for v in await pending(first, handle.run_id, count=3)}
    await kill(first, handle)
    with psycopg.connect(DSN, autocommit=True) as conn:  # `read` changed since it was asked: blocked on resume
        conn.execute("UPDATE interruptions SET request = request || '{\"tool_hash\": \"approved-before\"}'::jsonb"
                     " WHERE interruption_id = %s", (asked["c1"].interruption.interruption_id,))
    second = runner_for("postgres", later_tools, script())
    resumed = await second.resume(handle.run_id, AGENT, config())
    views = {v.interruption.tool_call_id: v for v in await pending(second, handle.run_id, count=2)}
    await second.decide(TENANT, PROJECT, views["c0"].interruption.interruption_id, approve=False, principal=APPROVER)
    await second.decide(TENANT, PROJECT, views["c2"].interruption.interruption_id, approve=True, principal=APPROVER)
    await _stopped_in(second, resumed, gate)
    finished = (await asyncio.to_thread(paused, handle.run_id))[1]
    assert "0" in finished and "1" in finished, f"not finished: {finished}"
    third = runner_for("postgres", later_tools, script())
    result = await asyncio.wait_for((await third.resume(handle.run_id, AGENT, config())).result(), 30)
    assert result.status is RunStatus.COMPLETED, result.error
    assert len(await asyncio.to_thread(_called, handle.run_id, "c0")) == 1
    assert len(await asyncio.to_thread(_called, handle.run_id, "c1")) == 1
    [results] = (await asyncio.to_thread(tool_results, handle.run_id))[-1:]
    assert results[0]["is_error"] and results[1]["is_error"]
    for each in (first, second, third):
        await each.aclose()


async def test_a_second_resume_keeps_a_workspace_lost_call():
    """Round 1 F4 swept, FR-196, FR-199: a call failed WorkspaceLost by a resume is recorded
    finished, so a second stop and resume, its workspace still gone, fail it no second time."""
    from agentsdk.workspace import FakeProvider

    gate = Gate("ask", policy=ApprovalPolicy.REQUIRE_APPROVAL)
    script = lambda: Script([("run_command", {"argv": ["put"]}, "w0")],  # noqa: E731
                            [("run_command", {"argv": ["cat"]}, "c0"), ("ask", {}, "c1")])

    def runner(provider):
        return Runner({"m": script()}, tools=[gate.tool], persistence=Persistence.postgres(DSN, create_schema=False),
                      workspace_provider=provider, lease_seconds=LEASE)

    first = runner(FakeProvider(commands={"put": _put, "cat": _cat}))
    handle = await first.start(_workspace_agent(), "go", config())
    [put] = await pending(first, handle.run_id)
    await first.decide(TENANT, PROJECT, put.interruption.interruption_id, approve=True, principal=APPROVER)
    views = {v.interruption.tool_call_id: v for v in await pending(first, handle.run_id, count=2)}
    await kill(first, handle)
    elsewhere = FakeProvider(commands={"put": _put, "cat": _cat})  # the workspace is not there
    second = runner(elsewhere)
    resumed = await second.resume(handle.run_id, _workspace_agent(), config())
    await second.decide(TENANT, PROJECT, views["c1"].interruption.interruption_id, approve=True, principal=APPROVER)
    await _stopped_in(second, resumed, gate)
    assert len(await asyncio.to_thread(_called, handle.run_id, "c0")) == 1, "the witness"
    assert "0" in (await asyncio.to_thread(paused, handle.run_id))[1], "the WorkspaceLost is not finished"
    third = runner(elsewhere)
    result = await asyncio.wait_for((await third.resume(handle.run_id, _workspace_agent(), config())).result(), 30)
    assert result.status is RunStatus.COMPLETED, result.error
    assert len(await asyncio.to_thread(_called, handle.run_id, "c0")) == 1
    for each in (first, second, third):
        await each.aclose()
