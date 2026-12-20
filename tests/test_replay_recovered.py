"""FR-214, AC-123 (M66): compacted, recovered, abandoned and delegating runs re-run as one continuous run.

At each stored `RunResumed` the re-run resets what a resume resets -- the compactor and the schema re-ask
count -- and places the lost-workspace notice where the record has it; a compaction answer a crash cut off
is skipped and charged as the resume charged it; a run killed after its compaction compacts again where its
resume did; whether a re-ask follows a `RunResumed` is taken from the record; and a delegating run's
children's recorded spend is charged to its budget at the `delegate_task` call whose result names the
child, or, for a child no result names, at the end of its turn -- so a stop that depends on it is
reproduced. Each run is driven live, killed in-process as FR-191's silent stop with its lease lapsed, and
recovered by another Runner, as `tests/test_crash_recovery.py` does; each re-run calls no model and writes
nothing. Example 52 builds the same kinds with real processes killed at example 49's crash points.

Runs are written in this file's own tenancies (`SYN-m66r`, `SYN-m66o`, used by nothing else), which the
fixture removes afterwards.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from dataclasses import replace
from decimal import Decimal

import psycopg
import pytest

from agentsdk import AgentSpec, ContextPolicy, Persistence, RunConfig, RunStatus, Runner
from agentsdk.budget import BudgetPolicy
from agentsdk.config import normalise_database_url
from agentsdk.delegation import Delegation
from agentsdk.errors import RunLeaseLost
from agentsdk.events import EventType
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook
from agentsdk.loop import WORKSPACE_LOST
from agentsdk.postgres import PostgresRunStore, PostgresSessionStore
from agentsdk.primitives import Role, ToolCall
from agentsdk.rerun import _beside
from agentsdk.scope import ToolScope
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec
from agentsdk.workspace import FakeProvider, WorkspaceSpec
from tests.test_crash_recovery import (IMAGE, REGISTRY, SCHEMA, Gate, Script, died_before_its_end, kill, lapse, plain,
                                       respond)

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER = "SYN-m66r", "p-m66r", "SYN-m66o"
needs_db = pytest.mark.skipif(not DSN, reason="needs Postgres")
CALL_USD = Decimal("0.0015")  # REGISTRY's price of one scripted call: 5 in, 1 out
OBJECT = {"type": "object", "properties": {"ok": {"type": "integer"}}, "required": ["ok"]}
COMPACTING = ContextPolicy(context_window=20_000, keep_recent_turns=1)
BULK = "x" * 120_000  # a tool result large enough to make the next turn compact


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if not DSN:
        return
    with psycopg.connect(DSN, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", ([TENANT, OTHER],))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("interruptions", "standing_decisions", "workspace_commands"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM workspace_snapshots WHERE tenant_id = ANY(%s)", ([TENANT, OTHER],))
        conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))
        for table in ("model_answers", "paused_turns", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


def rows(sql, *args):
    with psycopg.connect(DSN) as conn:
        return conn.execute(sql, args).fetchall()


def kinds(run_id):
    return [k for (k,) in rows("SELECT event_type FROM run_events WHERE run_id = %s ORDER BY sequence_no", run_id)]


def costs(run_id):
    return [Decimal(p["cost_usd"]) for (p,) in rows("SELECT payload FROM run_events WHERE run_id = %s AND event_type"
                                                     " = 'ModelCalled' ORDER BY sequence_no", run_id)]


def table_counts():
    """Every table's row count (NFR-66)."""
    with psycopg.connect(DSN) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            " AND table_type = 'BASE TABLE' ORDER BY table_name")]
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


def config(tenant=TENANT, **fields):
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 8, **fields})


def agent(*profile, **fields):
    return AgentSpec(id="agent", instructions="act", preferred_model="m:scripted", tool_profile=tuple(profile),
                     **fields)


def runner(tools, model, **kwargs):
    kwargs.setdefault("lease_seconds", 5)
    return Runner({"m": model}, tools=tools, persistence=Persistence.postgres(DSN, create_schema=False),
                  model_registry=REGISTRY, **kwargs)


class Plan:
    """Answers by where the request stands: a summarising request gets a summary and a child's briefing
    `ok`; otherwise `steps[key]` -- calls, or an answer's text -- keyed by the call id of the last TOOL
    result in the request, or `task` before any. `hold`, a key, blocks that call until the run is killed."""

    def __init__(self, steps, hold=None):
        self.steps, self.hold, self.sent, self.inside = steps, hold, 0, threading.Event()

    async def send(self, request):
        self.sent += 1
        first = request.messages[0].content or ""
        if first.startswith("--- turns to summarise"):
            return respond(f"the summary of call {self.sent}")
        if "child:" in first:
            return respond("ok")
        tools = [m for m in request.messages if m.role is Role.TOOL]
        key = tools[-1].tool_results[-1].tool_call_id if tools else "task"
        if key == self.hold:
            self.inside.set()
            await asyncio.sleep(3600)
        step = self.steps.get(key, "done")
        if isinstance(step, str):
            return respond(step)
        return respond(calls=[ToolCall(id=c[1], name=c[0], arguments=c[2] if len(c) > 2 else {}) for c in step])


class Answers:
    """Turn i answers `answers[i]`, counted by the assistant messages in its request; `hold_at`, a turn
    number, blocks that turn's call until the run is killed."""

    def __init__(self, *answers, hold_at=None):
        self.answers, self.hold_at, self.sent, self.inside = answers, hold_at, 0, threading.Event()

    async def send(self, request):
        self.sent += 1
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if self.hold_at is not None and turn + 1 == self.hold_at:
            self.inside.set()
            await asyncio.sleep(3600)
        return respond(self.answers[min(turn, len(self.answers) - 1)])


def bulky(ran):
    def fn(**_):
        ran.append("bulky")
        return BULK
    return Tool(spec=ToolSpec(name="bulky", description="bulky", input_schema=SCHEMA, max_output_chars=200_000), fn=fn)


async def replayed(run_id, agent_, model, tools=(), cfg=None, **kwargs):
    """The run re-run by a fresh Runner; no model call is made and every table's rows stay as they were."""
    sent, before = model.sent, table_counts()
    again = runner(list(tools), model, **kwargs)
    try:
        return await again.replay(run_id, agent_, cfg or config())
    finally:
        await again.aclose()
        assert model.sent == sent, "a re-run called the model"
        assert table_counts() == before, "a re-run wrote"


class Dies:
    """Set before the run starts: its process dies inside the session store's `method` when `at(*args)`
    holds -- before the write, or `after` it. `kill` waits for that point and loses the run, then lets the
    held call return having written nothing more (a shielded write is waited for), waits for the run to
    stop, lapses its lease and restores the store."""

    def __init__(self, monkeypatch, method, at, *, after=False):
        self.monkeypatch, self.method = monkeypatch, method
        self.real = real = getattr(PostgresSessionStore, method)
        self.entered, self.release = entered, release = threading.Event(), threading.Event()

        def dying(store, *args, **kwargs):
            if not entered.is_set() and at(*args):
                done = real(store, *args, **kwargs) if after else None
                entered.set()
                release.wait(60)
                return done
            return real(store, *args, **kwargs)

        monkeypatch.setattr(PostgresSessionStore, method, dying)

    async def kill(self, first, handle):
        assert await asyncio.to_thread(self.entered.wait, 30), f"{self.method} never reached its point"
        first._live[handle.run_id][1].lose("killed-by-test")
        self.release.set()
        with pytest.raises(RunLeaseLost):
            await asyncio.wait_for(handle.result(), 15)
        lapse(handle.run_id)
        self.monkeypatch.setattr(PostgresSessionStore, self.method, self.real)


def compacted(run_id, message, events, kind, *rest):
    return kind is EventType.CONTEXT_COMPACTED


async def recovered(make_runner, agent_, cfg=None):
    second = make_runner()
    async with second:
        return await (await second.resume(*agent_, cfg or config())).result()


# =================================================================================================
# A run recovered after a kill: one continuous run
# =================================================================================================


class FromTurn(RuntimeHook):
    """Changes each request from turn `at` on."""

    def __init__(self, at):
        self.at = at

    def before_model(self, request):
        if sum(1 for m in request.messages if m.role is Role.ASSISTANT) + 1 >= self.at:
            return HookOutcome(action=HookAction.MODIFY, replacement=replace(
                request, model_settings={**request.model_settings, "temperature": 0}))
        return HookOutcome()


@needs_db
async def test_a_run_killed_in_a_model_call_re_runs_across_its_resume_and_a_hook_seen_after_it_diverges_there():
    ran = []
    script = Script([("free", "f")], hold_at=2)
    first = runner([plain("free", ran)], script)
    handle = await first.start(agent("free"), "go", config())
    assert await asyncio.to_thread(script.inside.wait, 30)
    await kill(first, handle)
    result = await recovered(lambda: runner([plain("free", ran)], Script([("free", "f")])),
                             (handle.run_id, agent("free")))
    assert result.status is RunStatus.COMPLETED and kinds(handle.run_id).count("RunResumed") == 1
    model = Script([("free", "f")])
    done = await replayed(handle.run_id, agent("free"), model, [plain("free", ran)])
    assert (done.status, done.divergence, done.output) == (RunStatus.COMPLETED, None, "done"), done
    changed = await replayed(handle.run_id, agent("free"), model, [plain("free", ran)], hook=FromTurn(2))
    assert (changed.divergence.turn, changed.divergence.subject) == (2, "request"), changed.divergence
    await first.aclose()


@needs_db
async def test_a_run_killed_in_its_first_model_call_re_runs_and_a_hook_on_its_first_request_diverges_there():
    """Its RunResumed precedes every ModelCalled: there is nothing yet for the resume to reset."""
    ran = []
    script = Script([("free", "f")], hold_at=1)
    first = runner([plain("free", ran)], script)
    handle = await first.start(agent("free"), "go", config())
    assert await asyncio.to_thread(script.inside.wait, 30)
    await kill(first, handle)
    result = await recovered(lambda: runner([plain("free", ran)], Script([("free", "f")])),
                             (handle.run_id, agent("free")))
    found = kinds(handle.run_id)
    assert result.status is RunStatus.COMPLETED and found.index("RunResumed") < found.index("ModelCalled"), found
    model = Script([("free", "f")])
    done = await replayed(handle.run_id, agent("free"), model, [plain("free", ran)])
    assert (done.status, done.divergence, done.output) == (RunStatus.COMPLETED, None, "done"), done
    changed = await replayed(handle.run_id, agent("free"), model, [plain("free", ran)], hook=FromTurn(1))
    assert (changed.divergence.turn, changed.divergence.subject) == (1, "request"), changed.divergence
    await first.aclose()


@needs_db
async def test_the_re_ask_count_resets_at_a_resume_so_a_run_re_asked_on_both_sides_of_a_kill_re_runs():
    """FR-71's one re-ask before the kill, and another after it: a resume resets the count."""
    script = Answers("not json", "not json", '{"ok": 1}', hold_at=2)
    cfg = config(output_schema=OBJECT)
    first = runner([], script)
    handle = await first.start(agent(), "go", cfg)
    assert await asyncio.to_thread(script.inside.wait, 30)
    await kill(first, handle)
    result = await recovered(lambda: runner([], Answers("not json", "not json", '{"ok": 1}')),
                             (handle.run_id, agent()), cfg)
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    asked = rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content LIKE %s",
                 handle.run_id, "That answer did not match%")
    assert asked == [(2,)], asked
    done = await replayed(handle.run_id, agent(), Answers("unused"), cfg=cfg)
    assert (done.status, done.divergence) == (RunStatus.COMPLETED, None), done
    await first.aclose()


@needs_db
async def test_a_re_ask_the_resume_wrote_counts_after_it_as_the_record_has_it(monkeypatch):
    """Its process stopped after its second invalid answer, before its end was written: the resume decides
    that answer again with its count reset, re-asks, and the third invalid answer ends the run. Whether the
    re-ask follows the RunResumed is taken from the record (declared): the re-run re-asks there where the
    loop alone would have ended, and fails the third as the run did."""
    cfg = config(output_schema=OBJECT)
    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    first = runner([], Answers("not json"))
    async with first:
        ended = await first.run(agent(), "go", cfg)
    assert ended.error == "output_contract_violation", ended.error
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    [run_id] = held
    died_before_its_end(run_id)
    result = await recovered(lambda: runner([], Answers("not json")), (run_id, agent()), cfg)
    assert (result.status, result.error) == (RunStatus.FAILED, "output_contract_violation"), result.error
    order = [r for (r,) in rows("SELECT role FROM messages WHERE run_id = %s ORDER BY sequence_no", run_id)]
    assert order == ["user", "assistant", "user", "assistant", "user", "assistant"], order
    found = kinds(run_id)
    assert found.index("RunResumed") > [i for i, k in enumerate(found) if k == "ModelCalled"][1], found
    done = await replayed(run_id, agent(), Answers("unused"), cfg=cfg)
    assert (done.status, done.reason, done.divergence) == (RunStatus.FAILED, "output_contract_violation", None), done


@needs_db
async def test_a_re_ask_written_by_a_recovery_that_was_itself_killed_is_reset_by_the_last_resume(monkeypatch):
    """Two RunResumed in one gap: the first recovery re-asks and dies in its model call, the second resets
    the count again. The re-ask was written before the last RunResumed, so the re-run, as the run did,
    re-asks after the next invalid answer and fails the one after it."""
    cfg = config(output_schema=OBJECT)
    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    first = runner([], Answers("not json"))
    async with first:
        await first.run(agent(), "go", cfg)
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    [run_id] = held
    died_before_its_end(run_id)
    holding = Answers("not json", hold_at=3)
    second = runner([], holding)
    handle = await second.resume(run_id, agent(), cfg)
    assert await asyncio.to_thread(holding.inside.wait, 30)
    await kill(second, handle)
    result = await recovered(lambda: runner([], Answers("not json")), (run_id, agent()), cfg)
    assert (result.status, result.error) == (RunStatus.FAILED, "output_contract_violation"), result.error
    found = kinds(run_id)
    called = [i for i, k in enumerate(found) if k == "ModelCalled"]
    gap = found[called[1]:called[2]]
    assert len(called) == 4 and gap.count("RunResumed") == 2, found
    done = await replayed(run_id, agent(), Answers("unused"), cfg=cfg)
    assert (done.status, done.reason, done.divergence) == (RunStatus.FAILED, "output_contract_violation", None), done
    await second.aclose()


# =================================================================================================
# Compaction: as live, reset at a resume, a cut-off answer skipped and charged
# =================================================================================================


STEPS = {"task": [("free", "f")], "f": [("bulky", "b")], "b": "done"}


@needs_db
async def test_a_compacted_run_re_runs_and_a_raised_threshold_diverges_where_it_compacted():
    ran = []
    model = Plan(STEPS)
    live = runner([plain("free", ran), bulky(ran)], model)
    async with live:
        result = await live.run(agent("free", "bulky"), "go", config(context_policy=COMPACTING))
    assert result.status is RunStatus.COMPLETED and "ContextCompacted" in kinds(result.run_id), result.error
    done = await replayed(result.run_id, agent("free", "bulky"), model, [plain("free", ran), bulky(ran)],
                          config(context_policy=COMPACTING))
    assert (done.status, done.divergence) == (RunStatus.COMPLETED, None), done
    raised = await replayed(result.run_id, agent("free", "bulky"), model, [plain("free", ran), bulky(ran)],
                            config(context_policy=replace(COMPACTING, context_window=1_000_000)))
    assert (raised.divergence.turn, raised.divergence.subject) == (3, "purpose"), raised.divergence


@needs_db
async def test_a_compaction_cut_off_by_a_kill_is_skipped_and_its_spend_still_charged(monkeypatch):
    """Crash point (h): killed after the summarising call, before its summary was stored. The resume
    compacts again; the re-run skips the first answer, charged as the resume charged it -- so a ceiling the
    run's spend reaches only with it stops the re-run before its last call."""
    ran = []
    tools = [plain("free", ran), bulky(ran)]
    cfg = config(context_policy=COMPACTING)
    dies = Dies(monkeypatch, "append_with_event", compacted)
    first = runner(tools, Plan(STEPS))
    handle = await first.start(agent("free", "bulky"), "go", cfg)
    await dies.kill(first, handle)
    result =await recovered(lambda: runner(tools, Plan(STEPS)), (handle.run_id, agent("free", "bulky")), cfg)
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    found = kinds(handle.run_id)
    resumed = found.index("RunResumed")
    assert "ContextCompacted" not in found[:resumed] and found.count("ContextCompacted") == 1, found
    purposes = [p.get("purpose") for (p,) in rows("SELECT payload FROM run_events WHERE run_id = %s AND"
                                                  " event_type = 'ModelCalled' ORDER BY sequence_no", handle.run_id)]
    assert purposes == [None, None, "compaction", "compaction", None], purposes
    model = Plan(STEPS)
    done = await replayed(handle.run_id, agent("free", "bulky"), model, tools, cfg)
    assert (done.status, done.divergence) == (RunStatus.COMPLETED, None), done
    spent = costs(handle.run_id)
    stopped = await replayed(handle.run_id, agent("free", "bulky"), model, tools,
                             replace(cfg, budget=BudgetPolicy(run_ceiling_usd=sum(spent[:-1]))))
    assert (stopped.divergence.turn, stopped.divergence.subject) == (3, "end"), stopped.divergence
    await first.aclose()


@needs_db
async def test_a_run_killed_after_its_compaction_compacts_again_where_its_resume_did(monkeypatch):
    """Killed once its summary was stored, before its next turn: the resume's fresh compactor finds the
    history due and compacts again; the re-run resets its compactor there and does the same."""
    ran = []
    tools = [plain("free", ran), bulky(ran)]
    cfg = config(context_policy=COMPACTING)
    dies = Dies(monkeypatch, "append_with_event", compacted, after=True)
    first = runner(tools, Plan(STEPS))
    handle = await first.start(agent("free", "bulky"), "go", cfg)
    await dies.kill(first, handle)
    result =await recovered(lambda: runner(tools, Plan(STEPS)), (handle.run_id, agent("free", "bulky")), cfg)
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    found = kinds(handle.run_id)
    assert found.count("ContextCompacted") == 2 and "ContextCompacted" in found[:found.index("RunResumed")], found
    done = await replayed(handle.run_id, agent("free", "bulky"), Plan(STEPS), tools, cfg)
    assert (done.status, done.divergence) == (RunStatus.COMPLETED, None), done
    await first.aclose()


# =================================================================================================
# The lost-workspace notice
# =================================================================================================


async def _put(cmd):
    cmd.out("put\n")
    return 0


@needs_db
async def test_a_run_recovered_with_its_workspace_lost_re_runs_with_the_notice_where_it_was_stored():
    gate = Gate()
    steps = Script([("run_command", "w", {"argv": ["put"]})], [("hold", "h")])
    spec_ = agent("run_command", "hold", workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO))
    first = runner([gate.tool], steps, workspace_provider=FakeProvider(commands={"put": _put}))
    handle = await first.start(spec_, "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    await kill(first, handle)
    result = await recovered(lambda: runner([gate.tool], Script([("run_command", "w", {"argv": ["put"]})],
                                                                [("hold", "h")]),
                                            workspace_provider=FakeProvider(commands={"put": _put})),
                             (handle.run_id, spec_))
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content = %s",
                handle.run_id, WORKSPACE_LOST) == [(1,)]
    done = await replayed(handle.run_id, spec_, Script(), [gate.tool], workspace_provider=FakeProvider())
    assert (done.status, done.divergence) == (RunStatus.COMPLETED, None), done
    await first.aclose()


# =================================================================================================
# A delegating run: its children's spend charged (P6-D40)
# =================================================================================================


def delegating(*child_profile):
    child = agent(*child_profile, workspace=WorkspaceSpec(image=IMAGE))
    return agent("delegate_task", workspace=WorkspaceSpec(image=IMAGE), delegate=Delegation(agent=child))


@needs_db
async def test_a_stop_that_depends_on_a_childs_spend_is_reproduced_and_a_raised_budget_diverges():
    """The ceiling is over the parent's first call and under it with its child's: the live run stopped
    before its second turn, and the re-run, charging the child's recorded spend at the delegate_task call
    whose result names it, stops there too."""
    steps = {"task": [("delegate_task", "d", {"objective": "child: answer ok"})], "d": [("free", "f")]}
    cfg = config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD * Decimal("1.5")))
    ran = []
    live = runner([plain("free", ran)], Plan(steps), workspace_provider=FakeProvider())
    async with live:
        result = await live.run(delegating(), "go", cfg)
    [(child,)] = rows("SELECT run_id::text FROM runs WHERE parent_run_id = %s", result.run_id)
    assert (result.status, result.error) == (RunStatus.FAILED, "budget_exceeded"), result.error
    assert costs(result.run_id) == [CALL_USD] and costs(child) == [CALL_USD]
    model = Plan(steps)
    done = await replayed(result.run_id, delegating(), model, [plain("free", ran)], cfg,
                          workspace_provider=FakeProvider())
    assert (done.status, done.reason, done.divergence) == (RunStatus.FAILED, "budget_exceeded", None), done
    raised = await replayed(result.run_id, delegating(), model, [plain("free", ran)],
                            replace(cfg, budget=BudgetPolicy(run_ceiling_usd=Decimal("1"))),
                            workspace_provider=FakeProvider())
    assert (raised.divergence.turn, raised.divergence.subject) == (2, "model call"), raised.divergence


@needs_db
async def test_a_child_no_stored_result_names_is_charged_at_the_end_of_its_turn():
    """The parent killed while its child runs: the recovery reports the delegate_task call OutcomeUnknown,
    so no stored result names the child, and its rebuilt budget, charged with the child's spend, stops it
    before its second turn. The re-run charges the child at the end of that turn and stops there too."""
    gate = Gate()
    steps = {"task": [("delegate_task", "d", {"objective": "child: hold"})], "d": [("free", "f")]}
    cfg = config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD * Decimal("1.5")))
    ran = []

    class Child(Plan):
        async def send(self, request):
            if "child: hold" in (request.messages[0].content or ""):
                self.sent += 1
                held = [m for m in request.messages if m.role is Role.TOOL]
                return respond("ok") if held else respond(calls=[ToolCall(id="h", name="hold", arguments={})])
            return await super().send(request)

    first = runner([plain("free", ran), gate.tool], Child(steps), workspace_provider=FakeProvider())
    handle = await first.start(delegating("hold"), "go", cfg)
    assert await asyncio.to_thread(gate.entered.wait, 30), "the child never began its call"
    await kill(first, handle)
    await first.aclose()  # the child, still running in this process, ends cancelled with it
    lapse(handle.run_id)
    [(child, status)] = rows("SELECT run_id::text, status FROM runs WHERE parent_run_id = %s", handle.run_id)
    result = await recovered(lambda: runner([plain("free", ran), gate.tool], Child(steps),
                                            workspace_provider=FakeProvider()),
                             (handle.run_id, delegating("hold")), cfg)
    assert (result.status, result.error) == (RunStatus.FAILED, "budget_exceeded"), (status, result.error)
    [(tool_results,)] = rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'", handle.run_id)
    assert tool_results[0]["stage"] in ("unknown", "cancelled"), tool_results
    assert costs(child), "the child made no model call"
    done = await replayed(handle.run_id, delegating("hold"), Child(steps), [plain("free", ran), gate.tool], cfg,
                          workspace_provider=FakeProvider())
    assert (done.status, done.reason, done.divergence) == (RunStatus.FAILED, "budget_exceeded", None), done


async def _burn(cmd):
    cmd.cpu(2)
    return 0


@needs_db
async def test_a_childs_priced_command_is_charged_with_it_so_a_stop_that_depends_on_its_cost_is_reproduced():
    """The child's command costs 2 CPU-seconds at 0.001; the ceiling is four calls. The child, with nine
    tenths of the parent's remainder, makes its two calls; the parent, its own call and its child's spend
    charged, stops before its second turn only with the command's cost (three calls alone are under it).
    The re-run, charging the child's WorkspaceCommandEnded cost, stops there too."""
    price = Decimal("0.001")
    steps = {"task": [("delegate_task", "d", {"objective": "child: burn"})], "d": [("free", "f")]}
    cfg = config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD * 4, cpu_second_usd=price,
                                       delegation_fraction=Decimal("0.9")))
    ran = []

    class Child(Plan):
        async def send(self, request):
            if "child: burn" in (request.messages[0].content or ""):
                self.sent += 1
                done = any(m.role is Role.TOOL for m in request.messages)
                return respond("ok") if done else respond(calls=[ToolCall(id="c", name="run_command",
                                                                          arguments={"argv": ["burn"]})])
            return await super().send(request)

    child = agent("run_command", workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO))
    parent = agent("delegate_task", "free", workspace=WorkspaceSpec(image=IMAGE), delegate=Delegation(agent=child))
    live = runner([plain("free", ran)], Child(steps), workspace_provider=FakeProvider(commands={"burn": _burn}))
    async with live:
        result = await live.run(parent, "go", cfg)
    assert (result.status, result.error) == (RunStatus.FAILED, "budget_exceeded"), result.error
    [(child_id,)] = rows("SELECT run_id::text FROM runs WHERE parent_run_id = %s", result.run_id)
    assert costs(result.run_id) == [CALL_USD] and costs(child_id) == [CALL_USD] * 2
    [(spent,)] = rows("SELECT payload->>'cost_usd' FROM run_events WHERE run_id = %s AND event_type ="
                      " 'WorkspaceCommandEnded'", child_id)
    assert Decimal(spent) == 2 * price, spent
    done = await replayed(result.run_id, parent, Child(steps), [plain("free", ran)], cfg,
                          workspace_provider=FakeProvider())
    assert (done.status, done.reason, done.divergence) == (RunStatus.FAILED, "budget_exceeded", None), done


# =================================================================================================
# What a re-run reads beside the record
# =================================================================================================


@needs_db
async def test_a_descendant_below_a_child_is_charged_with_it_and_another_tenancy_reads_nothing():
    steps = {"task": [("delegate_task", "d", {"objective": "child: answer ok"})], "d": "done"}
    live = runner([], Plan(steps), workspace_provider=FakeProvider())
    async with live:
        result = await live.run(delegating(), "go", config(budget=BudgetPolicy(run_ceiling_usd=Decimal("1"))))
    [(child,)] = rows("SELECT run_id::text FROM runs WHERE parent_run_id = %s", result.run_id)
    below = str(uuid.uuid4())
    with psycopg.connect(DSN, autocommit=True) as conn:  # a run beneath the child, with one priced call
        conn.execute("CREATE TEMP TABLE r AS SELECT * FROM runs WHERE run_id = %s", (child,))
        conn.execute("UPDATE r SET run_id = %s, parent_run_id = %s", (below, child))
        conn.execute("INSERT INTO runs SELECT * FROM r")
        conn.execute("CREATE TEMP TABLE e AS SELECT * FROM run_events WHERE run_id = %s AND event_type ="
                     " 'ModelCalled'", (child,))
        conn.execute("UPDATE e SET event_id = gen_random_uuid(), run_id = %s", (below,))
        conn.execute("INSERT INTO run_events SELECT * FROM e")
    found = await asyncio.to_thread(_beside, DSN, result.run_id, TENANT, PROJECT)
    assert [c for c, _ in found["children"]] == [child], found["children"]
    [(_, spend)] = found["children"]
    assert [kind for kind, _ in spend].count("ModelCalled") == 2, spend
    theirs = await asyncio.to_thread(_beside, DSN, result.run_id, OTHER, PROJECT)
    assert theirs == {"children": [], "written": {}, "resumed_at": {}}, theirs
