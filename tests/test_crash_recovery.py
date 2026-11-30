"""M60 gate: crash recovery, listing and abandoning (FR-204, FR-205, AC-118, NFR-62, NFR-63).

A top-level run killed while running -- its process stops with nothing written, as FR-191's silent
stop, its lease then lapsed -- is listed recoverable and resumed by another Runner from its last
stored step: a turn record continues its turn, a stored last message is decided again, otherwise the
next model call is made. No finished call runs again, no `before_tool` hook once its batch's prepare
record was written, an idempotent started call runs again with its key and any other is
`OutcomeUnknown`; the cost is unknown after a crash and known after a clean pause. `abandon` ends a
lapsed or unleased run `cancelled` in one transaction. Reaping spares a recoverable run's workspace and
releases a dead owner's containers. Example 49 kills real processes at each crash point.

Needs DATABASE_URL and fails rather than skips without it; every row written is removed.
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
from agentsdk.errors import RunLeaseLost, RunNotResumable
from agentsdk.hooks import HookOutcome, RuntimeHook
from agentsdk.identity import PrincipalContext
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.postgres import PostgresRunStore, PostgresWorkspaceStore
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, ModelRegistry
from agentsdk.scheduler import SchedulerLimits
from agentsdk.scope import ToolScope
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER = "SYN-m60c", "p-m60c", "SYN-m60o"
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
LEASE = 5
APPROVER = PrincipalContext(agent_principal="approval-ui", user_principal="alice")
IMAGE = "fake/workspace@sha256:" + "0" * 64
REGISTRY = ModelRegistry([ModelEntry(provider="t", model_id="scripted", model_version="1", adapter_version="t/1",
                                     capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=ModelPricing(
                                         input=Decimal("0.0001"), output=Decimal("0.001"))))])


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if DSN:
        with psycopg.connect(DSN, autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", ([TENANT, OTHER],))]
            conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                         " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
            conn.execute("DELETE FROM interruptions WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM standing_decisions WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM workspace_commands WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM workspace_snapshots WHERE tenant_id = ANY(%s)", ([TENANT, OTHER],))
            conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
            for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                               "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
                pass


def rows(sql, *args):
    with psycopg.connect(DSN) as conn:
        return conn.execute(sql, args).fetchall()


def events(run_id, event_type):
    return [r[0] for r in rows("SELECT payload FROM run_events WHERE run_id = %s AND event_type = %s"
                               " ORDER BY sequence_no", run_id, event_type)]


def respond(content="", calls=(), stop=None):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=stop or (StopReason.TOOL_CALLS if calls else StopReason.END_TURN),
                         usage=Usage(5, 1, 6))


class Script:
    """Turn i makes the calls `turns[i]`, each (tool, call id[, arguments]); then answers `answer`. `hold_at`, a turn
    number, blocks that turn's model call until cancelled -- a kill during a model call."""

    def __init__(self, *turns, answer="done", stop=None, hold_at=None):
        self.turns, self.answer, self.stop, self.hold_at = list(turns), answer, stop, hold_at
        self.sent, self.inside = 0, threading.Event()

    async def send(self, request):
        self.sent += 1
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if self.hold_at is not None and turn + 1 == self.hold_at:
            self.inside.set()
            await asyncio.sleep(3600)
        if turn < len(self.turns):
            return respond(calls=[ToolCall(id=c[1], name=c[0], arguments=c[2] if len(c) > 2 else {})
                                  for c in self.turns[turn]], stop=self.stop)
        return respond(self.answer, stop=self.stop)


class Gate:
    """A tool whose first call waits until the run is killed; later calls return at once. Each call's
    key is recorded."""

    def __init__(self, name="hold", idempotent=False, concurrency_safe=False):
        self.entered, self.keys = threading.Event(), []

        async def fn(*, scope: ToolScope):
            self.keys.append(scope.idempotency_key)
            if len(self.keys) == 1:
                self.entered.set()
                await asyncio.sleep(3600)
            return f"{name} ran"

        self.tool = Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, idempotent=idempotent,
                                       concurrency_safe=concurrency_safe), fn=fn)

    @property
    def ran(self):
        return len(self.keys)


def plain(name, ran, policy=ApprovalPolicy.AUTO, concurrency_safe=False):
    def fn(**arguments):
        ran.append(name)
        return f"{name} ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy,
                              concurrency_safe=concurrency_safe), fn=fn)


class Hooks(RuntimeHook):
    """Counts each tool's before_tool calls."""

    def __init__(self):
        self.before = []

    def before_tool(self, tool_call):
        self.before.append(tool_call.name)
        return HookOutcome()


def agent(*profile, workspace=False):
    fields = {}
    if workspace:
        from agentsdk.workspace import WorkspaceSpec

        fields["workspace"] = WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO)
        profile = ("run_command", *profile)
    return AgentSpec(id="agent", instructions="act", preferred_model="m:scripted", tool_profile=tuple(profile),
                     **fields)


def runner_for(tools, model, **kwargs):
    kwargs.setdefault("lease_seconds", LEASE)
    return Runner({"m": model}, tools=tools, persistence=Persistence.postgres(DSN, create_schema=False),
                  model_registry=REGISTRY, **kwargs)


def config(tenant=TENANT, **fields):
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 6, **fields})


async def kill(runner, handle):
    """The process driving the run stops with nothing written (FR-191's silent stop); its lease lapses."""
    runner._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    lapse(handle.run_id)


def lapse(run_id, owner=None):
    with psycopg.connect(DSN, autocommit=True) as conn:  # a dead process renews nothing
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second',"
                     " owner = COALESCE(%s, owner) WHERE run_id = %s", (owner, run_id))


def died_before_its_end(run_id):
    """A process that stopped after its last message, before its terminal event (review A1 makes a stored
    terminal event a path of its own): the event the run wrote is removed, and its lease lapses."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        gone = conn.execute("DELETE FROM run_events WHERE run_id = %s AND event_type IN"
                            " ('RunCompleted', 'RunFailed', 'RunCancelled')", (run_id,)).rowcount
    assert gone == 1, gone
    lapse(run_id)


async def killed_mid_call(tools, script, gate, cfg=None, **kwargs):
    """A run on Runner A, killed while `gate`'s first call runs; returns (A, handle)."""
    first = runner_for(tools, script, **kwargs)
    handle = await first.start(agent(*[t.spec.name for t in tools]), "go", cfg or config())
    assert await asyncio.to_thread(gate.entered.wait, 30), "the held call never began"
    await kill(first, handle)
    return first, handle


def written(run_id):
    """Everything a refusal must leave as it was."""
    return (rows("SELECT owner, lease_expires_at, status FROM runs WHERE run_id = %s", run_id),
            rows("SELECT count(*) FROM run_events WHERE run_id = %s", run_id),
            rows("SELECT count(*) FROM messages WHERE run_id = %s", run_id),
            rows("SELECT sequence_no, finished, prepared, started, paused FROM paused_turns WHERE run_id = %s", run_id))


# --- Recovering a running run (FR-204) -----------------------------------------------------------------


async def test_a_killed_running_run_is_listed_and_recovered_from_its_turn_record():
    """Killed while its second call runs: the first, finished, is kept; the second, started and not
    idempotent, is OutcomeUnknown; the third, not yet prepared, is prepared now, its hook run once."""
    ran, gate = [], Gate()
    tools = [plain("free", ran), gate.tool, plain("later", ran)]
    first, handle = await killed_mid_call(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]), gate)
    [(prepared, started)] = rows("SELECT prepared, started FROM paused_turns WHERE run_id = %s", handle.run_id)
    assert set(prepared) == {"0", "1"} and started == [1], (prepared, started)
    hooks = Hooks()
    second = runner_for(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]), hook=hooks)
    async with second:
        [listed] = await second.recoverable(TENANT, PROJECT)
        assert (listed.run_id, listed.paused, listed.refusal) == (handle.run_id, False, None), listed
        assert listed.owner and listed.lapsed_at is not None, listed
        result = await (await second.resume(handle.run_id, agent("free", "hold", "later"), config())).result()
    assert result.status is RunStatus.COMPLETED and result.output == "done", (result.status, result.error)
    assert ran == ["free", "later"] and gate.ran == 1, (ran, gate.ran)
    assert hooks.before == ["later"], hooks.before
    [tool_message] = rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'", handle.run_id)
    contents = [r["content"] for r in tool_message[0]]
    assert contents[0] == "free ran" and "may or may not have happened" in contents[1] and contents[2] == "later ran"
    assert len(events(handle.run_id, "ToolOutcomeUnknown")) == 1
    [resumed] = events(handle.run_id, "RunResumed")
    assert resumed["recovered"] is True, resumed
    assert result.cost_usd is None, result.cost_usd  # P6-D26: unknown after a crash
    assert rows("SELECT cost_usd FROM runs WHERE run_id = %s", handle.run_id) == [(None,)]
    await first.aclose()


async def test_an_idempotent_started_call_runs_again_with_its_key():
    gate = Gate(idempotent=True)
    first, handle = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
    second = runner_for([gate.tool], Script([("hold", "h")]))
    async with second:
        result = await (await second.resume(handle.run_id, agent("hold"), config())).result()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert len(gate.keys) == 2 and gate.keys[0] == gate.keys[1] is not None, gate.keys
    assert events(handle.run_id, "ToolOutcomeUnknown") == []
    called = events(handle.run_id, "ToolCalled")
    assert [c["idempotency_key"] for c in called] == [gate.keys[0]], called
    await first.aclose()


async def test_a_prepared_call_not_yet_started_runs_without_its_before_tool_hook():
    """A parallel batch, one slot: the held call started, the other prepared and waiting for its slot."""
    ran, gate = [], Gate(concurrency_safe=True)
    tools = [gate.tool, plain("wait", ran, concurrency_safe=True)]
    cfg = config(scheduler_limits=SchedulerLimits(max_concurrent_tools=1))
    first, handle = await killed_mid_call(tools, Script([("hold", "h"), ("wait", "w")]), gate, cfg)
    [(prepared, started)] = rows("SELECT prepared, started FROM paused_turns WHERE run_id = %s", handle.run_id)
    assert set(prepared) == {"0", "1"} and started == [0], (prepared, started)
    hooks = Hooks()
    second = runner_for(tools, Script([("hold", "h"), ("wait", "w")]), hook=hooks)
    async with second:
        result = await (await second.resume(handle.run_id, agent("hold", "wait"), cfg)).result()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert ran == ["wait"] and gate.ran == 1 and hooks.before == [], (ran, gate.ran, hooks.before)
    await first.aclose()


async def test_a_call_prepared_on_recovery_that_needs_approval_pauses_the_turn_until_decided():
    ran, gate = [], Gate()
    tools = [gate.tool, plain("ask", ran, ApprovalPolicy.REQUIRE_APPROVAL)]
    first, handle = await killed_mid_call(tools, Script([("hold", "h"), ("ask", "a")]), gate)
    second = runner_for(tools, Script([("hold", "h"), ("ask", "a")]))
    async with second:
        resumed = await second.resume(handle.run_id, agent("hold", "ask"), config())
        deadline = time.monotonic() + 30
        while not (views := await second.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)):
            assert time.monotonic() < deadline, "the recovered turn never asked its approval"
            await asyncio.sleep(0.05)
        assert ran == [] and rows("SELECT paused FROM paused_turns WHERE run_id = %s", handle.run_id) == [(True,)]
        await second.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and ran == ["ask"], (result.status, ran)
    await first.aclose()


@pytest.mark.parametrize("stop, calls, status, output, error", [
    (StopReason.END_TURN, (), RunStatus.COMPLETED, "done", None),
    (StopReason.MAX_TOKENS, (), RunStatus.FAILED, "done", "max_tokens"),
    (StopReason.MAX_TOKENS, (("free", "f"),), RunStatus.FAILED, "", "max_tokens"),
])
async def test_a_stored_last_message_is_decided_again_without_a_model_call(monkeypatch, stop, calls, status,
                                                                         output, error):
    """Killed after the model's last message, before the terminal write: the run ends as the loop's
    decision on that message makes it end, making no model call."""
    real, held = PostgresRunStore.finish_run, []

    def dies(self, scope, *args, **kwargs):
        held.append(scope.run_id)  # its process dies here: nothing written

    monkeypatch.setattr(PostgresRunStore, "finish_run", dies)
    ran = []
    script = Script(*([calls] if calls else []), stop=stop)
    first = runner_for([plain("free", ran)], script)
    async with first:
        await first.run(agent("free"), "go", config())
    [run_id] = held
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    died_before_its_end(run_id)  # review A1: a stored terminal event would be finished from, not decided again
    if calls:  # an unfinished stop reason writes no turn record, and is not refused for it
        assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", run_id) == [(0,)]
    again = Script(stop=stop)
    second = runner_for([plain("free", ran)], again)
    async with second:
        result = await (await second.resume(run_id, agent("free"), config())).result()
    assert (result.status, result.error) == (status, error), (result.status, result.error)
    assert again.sent == 0 and ran == [], (again.sent, ran)
    assert rows("SELECT status FROM runs WHERE run_id = %s", run_id) == [(status.value,)]
    assert len(events(run_id, "RunResumed")) == 1, "not decided again by the loop"
    if status is RunStatus.COMPLETED:
        assert result.output == output


async def test_a_run_killed_during_a_model_call_makes_it_again_and_counts_its_turns_on():
    ran = []
    script = Script([("free", "f")], hold_at=2)
    first = runner_for([plain("free", ran)], script)
    handle = await first.start(agent("free"), "go", config())
    assert await asyncio.to_thread(script.inside.wait, 30)
    await kill(first, handle)
    again = Script([("free", "f")])
    second = runner_for([plain("free", ran)], again)
    async with second:
        result = await (await second.resume(handle.run_id, agent("free"), config())).result()
    assert result.status is RunStatus.COMPLETED and again.sent == 1 and ran == ["free"], (result.status, again.sent)
    assert [e["turn"] for e in events(handle.run_id, "ModelCalled")] == [1, 2]
    assert result.cost_usd is None
    await first.aclose()


async def test_a_clean_pause_resumed_keeps_its_cost_known():
    ran = []
    tools = [plain("ask", ran, ApprovalPolicy.REQUIRE_APPROVAL)]
    first = runner_for(tools, Script([("ask", "a")]))
    handle = await first.start(agent("ask"), "go", config())
    deadline = time.monotonic() + 30
    while not (views := await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    await kill(first, handle)
    second = runner_for(tools, Script([("ask", "a")]))
    async with second:
        resumed = await second.resume(handle.run_id, agent("ask"), config())
        await second.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and result.cost_usd is not None, (result.status, result.cost_usd)
    [resumed_event] = events(handle.run_id, "RunResumed")
    assert resumed_event["recovered"] is False, resumed_event
    await first.aclose()


async def test_a_paused_row_with_a_started_call_without_a_result_makes_the_cost_unknown():
    """Review A4 (P6-D26, NFR-60): a pause is clean only with no started call without a result; one
    such call makes a resumed paused run's cost unknown, and it is OutcomeUnknown, never run again."""
    ran = []
    tools = [plain("free", ran), plain("ask", ran, ApprovalPolicy.REQUIRE_APPROVAL)]
    first = runner_for(tools, Script([("free", "f"), ("ask", "a")]))
    handle = await first.start(agent("free", "ask"), "go", config())
    deadline = time.monotonic() + 30
    while not (views := await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    await kill(first, handle)
    assert ran == ["free"], ran
    with psycopg.connect(DSN, autocommit=True) as conn:  # free started, its result never written: a kill mid-call
        conn.execute("UPDATE paused_turns SET finished = finished - '0', started = '[0]'::jsonb WHERE run_id = %s",
                     (handle.run_id,))
    assert rows("SELECT started, paused FROM paused_turns WHERE run_id = %s", handle.run_id) == [([0], True)]
    second = runner_for(tools, Script([("free", "f"), ("ask", "a")]))
    async with second:
        resumed = await second.resume(handle.run_id, agent("free", "ask"), config())
        await second.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and result.cost_usd is None, (result.status, result.cost_usd)
    assert ran == ["free", "ask"], ran
    [resumed_event] = events(handle.run_id, "RunResumed")
    assert resumed_event["recovered"] is True, resumed_event
    assert [e["tool"] for e in events(handle.run_id, "ToolOutcomeUnknown")] == ["free"]
    await first.aclose()


async def test_aclose_does_not_detach_a_recovered_running_run():
    """FR-202 (planned stops): only a paused row's run is detached; a recovered running run is not
    paused (RunControl.paused follows the row's flag), so it runs on to its end."""
    gate = Gate()
    entered, release = threading.Event(), threading.Event()

    async def slow():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.02)
        return "later ran"

    later = Tool(spec=ToolSpec(name="later", description="later", input_schema=SCHEMA), fn=slow)
    first, handle = await killed_mid_call([gate.tool, later], Script([("hold", "h"), ("later", "l")]), gate)
    second = runner_for([gate.tool, later], Script([("hold", "h"), ("later", "l")]))
    resumed = await second.resume(handle.run_id, agent("hold", "later"), config())
    # At once, before its task has begun: what resume() set is all aclose() can read (pre-review F3).
    assert second._live[handle.run_id][1].paused is False
    closing = asyncio.ensure_future(second.aclose())
    assert await asyncio.to_thread(entered.wait, 30)
    release.set()
    result = await asyncio.wait_for(resumed.result(), 30)
    await asyncio.wait_for(closing, 30)
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    await first.aclose()


# --- Refusals and listing (FR-204, FR-205, NFR-63) ---------------------------------------------------------


async def test_refusals_raise_before_anything_is_written_and_are_listed():
    gate = Gate()
    first, unleased = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
    gate2 = Gate()
    _, unrecorded = await killed_mid_call([gate2.tool], Script([("hold", "h")]), gate2)
    gate3 = Gate()
    _, both = await killed_mid_call([gate3.tool], Script([("hold", "h")]), gate3)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = NULL WHERE run_id = ANY(%s)",
                     ([unleased.run_id, both.run_id],))
        conn.execute("DELETE FROM paused_turns WHERE run_id = ANY(%s)",  # as before M59
                     ([unrecorded.run_id, both.run_id],))
    # Review A5: the store's own claim takes no unleased run (only abandon's does).
    before = written(unleased.run_id)
    assert await asyncio.to_thread(PostgresRunStore(DSN).claim, unleased.run_id, TENANT, PROJECT,
                                   "someone:1:1:r:t", LEASE) is None
    assert written(unleased.run_id) == before
    # The killed runs' own tools, so a resume that is not refused would compare equal and go on.
    second = runner_for([gate.tool], Script([("hold", "h")]))
    async with second:
        listed = {r.run_id: r for r in await second.recoverable(TENANT, PROJECT)}
        assert listed[unleased.run_id].refusal == "no lease" and listed[unleased.run_id].lapsed_at is None
        assert listed[unrecorded.run_id].refusal == "no turn record"
        assert listed[both.run_id].refusal == "no lease", listed[both.run_id]  # review A5: `no lease` first
        assert set(list(listed)[-2:]) == {unleased.run_id, both.run_id}, list(listed)  # null leases last
        assert await second.recoverable(OTHER, PROJECT) == []  # NFR-63: no other tenancy's run
        for run_id, reason, cfg in ((unleased.run_id, "no lease", config()),
                                    (both.run_id, "no lease", config()),
                                    (unrecorded.run_id, "no turn record", config()),
                                    (unrecorded.run_id, "unknown", config(tenant=OTHER))):
            before = written(run_id)
            with pytest.raises(RunNotResumable) as refused:
                await second.resume(run_id, agent("hold"), cfg)
            assert refused.value.reason == reason and run_id not in str(refused.value), refused.value
            assert written(run_id) == before, reason
        for limit in (0, 1001, True, 1.0):
            with pytest.raises(ValueError):
                await second.recoverable(TENANT, PROJECT, limit=limit)
    memory = Runner({"m": Script()}, tools=[])
    with pytest.raises(RunNotResumable) as refused:
        await memory.recoverable(TENANT, PROJECT)
    assert refused.value.reason == "in-memory store"
    with pytest.raises(RunNotResumable):
        await memory.abandon(unleased.run_id, TENANT, PROJECT)
    await first.aclose()


async def test_the_listing_is_newest_lapse_first_and_limited():
    gates = [Gate(), Gate()]
    killed = []
    for gate in gates:
        _, handle = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
        killed.append(handle.run_id)
    older, newer = sorted(killed)  # the newer lapse the larger run_id: neither order is the other
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 hour' WHERE run_id = %s", (older,))
    runner = runner_for([], Script())
    async with runner:
        assert [r.run_id for r in await runner.recoverable(TENANT, PROJECT)] == [newer, older]
        assert [r.run_id for r in await runner.recoverable(TENANT, PROJECT, limit=1)] == [newer]
        with psycopg.connect(DSN, autocommit=True) as conn:  # review A5: a tie is ordered by run_id
            conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 hour' WHERE run_id = ANY(%s)",
                         ([older, newer],))
        assert [r.run_id for r in await runner.recoverable(TENANT, PROJECT)] == [older, newer]


# --- Abandoning (FR-205) ----------------------------------------------------------------------------------


async def test_abandon_ends_a_lapsed_run_cancelled_in_one_transaction_with_a_complete_record():
    ran, gate = [], Gate()
    tools = [plain("free", ran), gate.tool, plain("later", ran)]
    first, handle = await killed_mid_call(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]), gate)
    child_gate = Gate()
    child_runner = runner_for([child_gate.tool], Script([("hold", "c")]))
    child = await child_runner.start(agent("hold"), "the child", config(parent_run_id=handle.run_id))
    assert await asyncio.to_thread(child_gate.entered.wait, 30)
    await kill(child_runner, child)
    second = runner_for([], Script())
    async with second:
        with pytest.raises(RunNotResumable) as refused:
            await second.abandon(child.run_id, TENANT, PROJECT)
        assert refused.value.reason == "child"
        result = await second.abandon(handle.run_id, TENANT, PROJECT, reason="nobody will recover it")
        assert result.status is RunStatus.CANCELLED and result.cost_usd is None, result
        with pytest.raises(RunNotResumable) as refused:
            await second.abandon(handle.run_id, TENANT, PROJECT)
        assert refused.value.reason == "ended"
    assert rows("SELECT status, cost_usd, lease_expires_at FROM runs WHERE run_id = %s", handle.run_id) == [
        ("cancelled", None, None)]
    assert rows("SELECT status FROM runs WHERE run_id = %s", child.run_id) == [("cancelled",)]
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", handle.run_id) == [(0,)]
    [tool_message] = rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'", handle.run_id)
    contents = [r["content"] for r in tool_message[0]]
    assert contents[0] == "free ran" and "may or may not have happened" in contents[1], contents
    assert "abandoned" in contents[2], contents
    called = events(handle.run_id, "ToolCalled")
    assert [c["error_type"] for c in called[-2:]] == ["OutcomeUnknown", "ToolCancelled"], called
    # Review A2 (FR-203): each carries its call's key, the started one the key its live call had.
    keys = [c.get("idempotency_key") for c in called[-2:]]
    assert keys[0] == gate.keys[0] and keys[1] not in (None, keys[0]), (keys, gate.keys)
    [cancelled] = events(handle.run_id, "RunCancelled")
    assert cancelled["reason"] == "nobody will recover it", cancelled
    assert ran == ["free"] and gate.ran == 1
    await first.aclose()
    await child_runner.aclose()


async def test_abandon_takes_an_unleased_run_and_refuses_a_live_lease():
    gate = Gate()
    first, handle = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = NULL WHERE run_id = %s", (handle.run_id,))
    live_gate = Gate()
    live = runner_for([live_gate.tool], Script([("hold", "h")]))
    live_handle = await live.start(agent("hold"), "go", config())
    assert await asyncio.to_thread(live_gate.entered.wait, 30)
    second = runner_for([], Script())
    async with second:
        result = await second.abandon(handle.run_id, TENANT, PROJECT)
        assert result.status is RunStatus.CANCELLED and result.error == "abandoned"
        before = written(live_handle.run_id)
        with pytest.raises(RunNotResumable) as refused:
            await second.abandon(live_handle.run_id, TENANT, PROJECT)
        assert refused.value.reason == "live lease" and written(live_handle.run_id) == before
        with pytest.raises(RunNotResumable) as refused:
            await second.abandon(handle.run_id, OTHER, PROJECT)
        assert refused.value.reason == "unknown"
    [cancelled] = events(handle.run_id, "RunCancelled")
    assert cancelled["reason"] == "abandoned"
    live_handle.cancel("the test is done")
    assert (await asyncio.wait_for(live_handle.result(), 15)).status is RunStatus.CANCELLED
    await live.aclose()
    await first.aclose()


async def test_abandon_killed_before_its_commit_leaves_the_run_as_it_was(monkeypatch):
    from agentsdk.events import EventType
    from agentsdk.postgres import PostgresEventStore

    gate = Gate()
    first, handle = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
    before = written(handle.run_id)
    real, hits = PostgresEventStore.write, []

    def write(self, conn, event_type, *args, **kwargs):
        if event_type is EventType.RUN_CANCELLED:
            hits.append(1)
            raise RuntimeError("the process died here")
        return real(self, conn, event_type, *args, **kwargs)

    monkeypatch.setattr(PostgresEventStore, "write", write)
    second = runner_for([], Script())
    async with second:
        with pytest.raises(RuntimeError):
            await second.abandon(handle.run_id, TENANT, PROJECT)
    assert hits == [1]
    assert written(handle.run_id) == before, "an abandon that did not commit changed the run, its claim included"
    await first.aclose()


# --- Workspaces (FR-204, FR-205) ---------------------------------------------------------------------------


async def _put(cmd):
    cmd.files.write("notes.txt", "kept")
    return 0


async def test_reaping_spares_a_recoverable_runs_workspace_and_releases_a_dead_owners_containers(monkeypatch):
    from agentsdk.workspace import FakeProvider
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    gone = f"{host}:{pid}:{int(start) + 1}"
    assert workspace_owner.is_dead(gone), "the witness: the gone label reads as alive"
    provider = FakeProvider(commands={"put": _put})
    gate = Gate()
    first = runner_for([gate.tool], Script([("run_command", "w", {"argv": ["put"]})], [("hold", "h")]), workspace_provider=provider)
    handle = await first.start(agent("hold", workspace=True), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    [(workspace_id,)] = rows("SELECT workspace_id::text FROM workspaces WHERE run_id = %s", handle.run_id)
    first._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    first._workspaces.spaces.clear()  # the killed process's Runner forgot its spaces
    lapse(handle.run_id)  # review A3: lapsed, but its row's owner is this process, which may be alive
    spared = await asyncio.to_thread(PostgresWorkspaceStore(DSN).resumable_runs, [handle.run_id])
    assert spared == {handle.run_id} and spared.released == set(), (spared, spared.released)
    lapse(handle.run_id, owner=f"{gone}:runner:token")
    spared = await asyncio.to_thread(PostgresWorkspaceStore(DSN).resumable_runs, [handle.run_id])
    assert spared == {handle.run_id} and spared.released == {handle.run_id}, (spared, spared.released)
    from agentsdk.workspace import manager

    monkeypatch.setattr(manager, "is_dead", lambda owner: True)  # every label's owner gone
    third = runner_for([], Script([("run_command", "s", {"argv": ["put"]})]), workspace_provider=provider)
    async with third:
        done = await third.run(agent(workspace=True), "go", config())  # its first workspace reaps first
    assert done.status is RunStatus.COMPLETED, done.error
    assert workspace_id in provider._spaces, "a recoverable run's workspace was reaped"
    assert workspace_id in provider.released, "a dead owner's containers were not released"
    await first.aclose()


async def test_a_run_claimed_after_reaping_chose_to_release_it_keeps_its_command(monkeypatch):
    """FR-204 (M61 amendment, P6-D28): a reaping reads a dead owner's lapsed run as one to release; before it
    releases, another Runner claims the run, reattaches its workspace and starts a command. The release,
    made holding the run's row and reading both conditions again, finds the run claimed: nothing of it is
    released, and the command ends as it would have."""
    from agentsdk.workspace import FakeProvider
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    started, finish = threading.Event(), threading.Event()

    async def waiting(cmd):
        started.set()
        while not finish.is_set():
            await asyncio.sleep(0.05)
        return 0

    provider = FakeProvider(commands={"put": _put, "wait": waiting})
    gate = Gate()
    turns = ([("run_command", "w", {"argv": ["put"]})], [("hold", "h")], [("run_command", "c", {"argv": ["wait"]})])
    first = runner_for([gate.tool], Script(*turns), workspace_provider=provider)
    handle = await first.start(agent("hold", workspace=True), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    [(workspace_id,)] = rows("SELECT workspace_id::text FROM workspaces WHERE run_id = %s", handle.run_id)
    first._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    first._workspaces.spaces.clear()  # the killed process's Runner forgot its spaces
    lapse(handle.run_id, owner=f"{host}:{pid}:{int(start) + 1}:runner:token")  # its owner provably dead
    # The reaping's query, then held there until the claim has been made and the command started.
    decided, go, calls = threading.Event(), threading.Event(), []
    real = PostgresWorkspaceStore.resumable_runs

    def held(self, run_ids):
        found = real(self, run_ids)
        calls.append(sorted(found.released))
        if len(calls) == 1:
            decided.set()
            assert go.wait(60)
        return found

    monkeypatch.setattr(PostgresWorkspaceStore, "resumable_runs", held)
    reaper = runner_for([], Script([("run_command", "s", {"argv": ["put"]})]), workspace_provider=provider)
    note = asyncio.ensure_future(reaper.run(agent(workspace=True), "go", config()))  # its first workspace reaps
    assert await asyncio.to_thread(decided.wait, 30)
    assert calls[0] == [handle.run_id], f"the witness: the reaping did not choose the run ({calls})"
    resumer = runner_for([gate.tool], Script(*turns), workspace_provider=provider)
    resumed = await resumer.resume(handle.run_id, agent("hold", workspace=True), config())
    assert await asyncio.to_thread(started.wait, 30), "the recovered run's command never started"
    go.set()
    done = await asyncio.wait_for(note, 60)
    assert done.status is RunStatus.COMPLETED, done.error
    finish.set()
    result = await asyncio.wait_for(resumed.result(), 60)
    assert result.status is RunStatus.COMPLETED, result.error
    assert workspace_id not in provider.released, "a run claimed since the reaping's query was released"
    [command] = [r for (results,) in rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'",
                                          handle.run_id) for r in results if r["tool_call_id"] == "c"]
    assert command["is_error"] is False, command
    for closing in (first, reaper, resumer):
        await closing.aclose()


async def test_a_claim_made_while_a_release_hold_is_open_waits_for_it_to_close():
    """FR-204 (M61 amendment; review F1): a claim made while a release holds the run's row waits until
    the hold ends, so no claim commits under a release; once it ends, the claim takes the run."""
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    gate = Gate()
    first = runner_for([gate.tool], Script([("hold", "h")]))
    handle = await first.start(agent("hold"), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    first._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    lapse(handle.run_id, owner=f"{host}:{pid}:{int(start) + 1}:runner:token")  # its owner provably dead
    hold = await asyncio.to_thread(PostgresWorkspaceStore(DSN).release_hold, handle.run_id)
    assert hold is not None, "the witness: the run was not one to release"
    try:
        claim = asyncio.ensure_future(asyncio.to_thread(PostgresRunStore(DSN).claim, handle.run_id, TENANT, PROJECT,
                                                        "m61-claimer:runner:token", 30.0))
        await asyncio.sleep(1.5)
        assert not claim.done(), "a claim committed while the release held the run's row"
    finally:
        await asyncio.to_thread(hold.close)
    taken = await asyncio.wait_for(claim, 15)
    assert taken is not None, "once the hold ended, the claim did not take the run"
    await first.aclose()


async def test_a_lost_workspace_is_recorded_once_with_its_notice():
    from agentsdk.workspace import FakeProvider

    gate = Gate()
    first = runner_for([gate.tool], Script([("run_command", "w", {"argv": ["put"]})], [("hold", "h")]),
                       workspace_provider=FakeProvider(commands={"put": _put}))
    handle = await first.start(agent("hold", workspace=True), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    await kill(first, handle)
    second = runner_for([gate.tool], Script([("run_command", "w", {"argv": ["put"]})], [("hold", "h")]),
                        workspace_provider=FakeProvider(commands={"put": _put}))  # it holds none of them
    async with second:
        result = await (await second.resume(handle.run_id, agent("hold", workspace=True), config())).result()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert ("lost",) in rows("SELECT removed_reason FROM workspaces WHERE run_id = %s", handle.run_id)
    roles = [r[0] for r in rows("SELECT role FROM messages WHERE run_id = %s ORDER BY sequence_no", handle.run_id)]
    notices = rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content LIKE %s",
                   handle.run_id, "%workspace%")
    assert notices == [(1,)], (notices, roles)
    assert roles[roles.index("tool", 3) + 1] == "user", roles  # the notice right after the turn's TOOL message
    await first.aclose()


async def test_a_second_recovery_finds_the_loss_recorded_and_writes_no_second_notice():
    """Review A6 (FR-204): with no turn record the loss is recorded on its own before the next model call;
    a recovery killed in that call, recovered again, writes no second notice."""
    from agentsdk.workspace import FakeProvider

    def notices(run_id):
        return rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content LIKE %s",
                    run_id, "%workspace was lost%")

    held = Script([("run_command", "w", {"argv": ["put"]})], hold_at=2)
    first = runner_for([], held, workspace_provider=FakeProvider(commands={"put": _put}))
    handle = await first.start(agent(workspace=True), "go", config())
    assert await asyncio.to_thread(held.inside.wait, 30), "turn 2's model call never began"
    await kill(first, handle)
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", handle.run_id) == [(0,)]  # no turn record
    held_again = Script([("run_command", "w", {"argv": ["put"]})], hold_at=2)
    second = runner_for([], held_again, workspace_provider=FakeProvider(commands={"put": _put}))  # holds none
    resumed = await second.resume(handle.run_id, agent(workspace=True), config())
    assert await asyncio.to_thread(held_again.inside.wait, 30), "the recovery's model call never began"
    assert notices(handle.run_id) == [(1,)]
    await kill(second, resumed)
    third = runner_for([], Script([("run_command", "w", {"argv": ["put"]})]),
                       workspace_provider=FakeProvider(commands={"put": _put}))
    async with third:
        result = await (await third.resume(handle.run_id, agent(workspace=True), config())).result()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert notices(handle.run_id) == [(1,)], "a second recovery wrote a second notice"
    assert rows("SELECT removed_reason FROM workspaces WHERE run_id = %s", handle.run_id) == [("lost",)]
    await first.aclose()
    await second.aclose()


async def test_a_started_position_with_no_prepared_entry_is_outcome_unknown_and_never_prepared_again():
    gate, hooks = Gate(), Hooks()
    first, handle = await killed_mid_call([gate.tool], Script([("hold", "h")]), gate)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE paused_turns SET prepared = prepared - '0' WHERE run_id = %s", (handle.run_id,))
    second = runner_for([gate.tool], Script([("hold", "h")]), hook=hooks)
    async with second:
        result = await (await second.resume(handle.run_id, agent("hold"), config())).result()
    assert result.status is RunStatus.COMPLETED and gate.ran == 1 and hooks.before == [], (gate.ran, hooks.before)
    assert [e["tool"] for e in events(handle.run_id, "ToolOutcomeUnknown")] == ["hold"]
    await first.aclose()


async def test_a_lost_workspaces_unprepared_workspace_call_fails_workspace_lost():
    from agentsdk.workspace import FakeProvider

    put = []

    async def putting(cmd):
        put.append(1)
        return 0

    gate = Gate()
    turns = [("run_command", "w", {"argv": ["put"]})], [("hold", "h"), ("run_command", "c", {"argv": ["put"]})]
    first = runner_for([gate.tool], Script(*turns), workspace_provider=FakeProvider(commands={"put": putting}))
    handle = await first.start(agent("hold", workspace=True), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    await kill(first, handle)
    second = runner_for([gate.tool], Script(*turns), workspace_provider=FakeProvider(commands={"put": putting}))
    async with second:
        result = await (await second.resume(handle.run_id, agent("hold", workspace=True), config())).result()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert put == [1], put  # the first turn's, before the stop; the recovered one's never ran
    called = {c["tool_call_id"]: c for c in events(handle.run_id, "ToolCalled")}
    assert called["c"]["error_type"] == "WorkspaceLost", called["c"]
    await first.aclose()


async def test_a_cost_unknown_after_a_crash_stays_unknown_after_a_later_clean_pause():
    """Pre-review F1: P6-D26's "unknown from then on" survives a second recovery, from a clean pause."""
    ran, gate = [], Gate()
    tools = [gate.tool, plain("ask", ran, ApprovalPolicy.REQUIRE_APPROVAL)]
    first, handle = await killed_mid_call(tools, Script([("hold", "h")], [("ask", "a")]), gate)
    second = runner_for(tools, Script([("hold", "h")], [("ask", "a")]))
    resumed = await second.resume(handle.run_id, agent("hold", "ask"), config())
    deadline = time.monotonic() + 30
    while not (views := await second.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)):
        assert time.monotonic() < deadline, "the recovered run never paused"
        await asyncio.sleep(0.05)
    await kill(second, resumed)  # a clean pause: its row paused, no started call
    third = runner_for(tools, Script([("hold", "h")], [("ask", "a")]))
    async with third:
        again = await third.resume(handle.run_id, agent("hold", "ask"), config())
        await third.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        result = await asyncio.wait_for(again.result(), 30)
    assert result.status is RunStatus.COMPLETED and result.cost_usd is None, (result.status, result.cost_usd)
    assert [e["recovered"] for e in events(handle.run_id, "RunResumed")] == [True, True]
    await first.aclose()
    await second.aclose()


async def test_a_stored_final_answer_ends_the_run_though_its_workspace_was_lost(monkeypatch):
    """Pre-review F2: the stored message decides first; a lost workspace adds no notice and no model call.
    Review A8: the loss is still recorded, its workspaces row removed `lost`. The owner died before its
    workspace was finished and before its terminal event (review A1: a stored terminal event is another path)."""
    from agentsdk.workspace import FakeProvider

    from agentsdk.workspace import manager

    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    finish = manager.WorkspaceManager.finish
    monkeypatch.setattr(manager.WorkspaceManager, "finish", lambda *a, **k: asyncio.sleep(0))  # died before it
    first = runner_for([], Script([("run_command", "w", {"argv": ["put"]})]),
                       workspace_provider=FakeProvider(commands={"put": _put}))
    await first.run(agent(workspace=True), "go", config())  # its aclose() comes last: a dead process's never does
    [run_id] = held
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    monkeypatch.setattr(manager.WorkspaceManager, "finish", finish)
    died_before_its_end(run_id)
    assert rows("SELECT removed_reason FROM workspaces WHERE run_id = %s", run_id) == [(None,)]
    again = Script([("run_command", "w", {"argv": ["put"]})])
    second = runner_for([], again, workspace_provider=FakeProvider(commands={"put": _put}))  # holds none of it
    async with second:
        result = await (await second.resume(run_id, agent(workspace=True), config())).result()
    assert (result.status, result.output, again.sent) == (RunStatus.COMPLETED, "done", 0), (result.status, again.sent)
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user'", run_id) == [(1,)]
    assert rows("SELECT removed_reason FROM workspaces WHERE run_id = %s", run_id) == [("lost",)]
    [resumed] = events(run_id, "RunResumed")
    assert resumed["recovered"] is True and len(events(run_id, "RunCompleted")) == 1
    await first.aclose()


# --- A stored terminal event (FR-204, FR-205; review A1) ---------------------------------------------------


@pytest.mark.parametrize("stop, status", [(None, RunStatus.COMPLETED), (StopReason.MAX_TOKENS, RunStatus.FAILED)])
async def test_a_run_killed_after_its_terminal_event_is_finished_from_it_by_resume(monkeypatch, stop, status):
    """Review A1: its terminal event stored and its row not, `resume` writes the row from the event --
    before comparing the spec, with no event, RunResumed included, and no model call (FR-50)."""
    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    first = runner_for([], Script(stop=stop))
    await first.run(agent(), "go", config())  # its terminal event written, its row never
    [run_id] = held
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    lapse(run_id)
    ended_before = rows("SELECT event_type FROM run_events WHERE run_id = %s ORDER BY sequence_no", run_id)
    again = Script()
    second = runner_for([], again)
    async with second:
        [listed] = [r for r in await second.recoverable(TENANT, PROJECT) if r.run_id == run_id]
        assert listed.refusal is None, listed
        other_spec = AgentSpec(id="other", instructions="different", preferred_model="m:scripted", tool_profile=())
        handle = await second.resume(run_id, other_spec, config(max_turns=2))  # the spec is not compared
        result = await asyncio.wait_for(handle.result(), 15)
        streamed = [e async for e in handle.events()]
    assert (result.status, result.output, result.cost_usd, again.sent) == (status, "done", None, 0), result
    assert result.usage.total_tokens == 6 and streamed == [], (result.usage, streamed)
    assert rows("SELECT event_type FROM run_events WHERE run_id = %s ORDER BY sequence_no", run_id) == ended_before
    assert rows("SELECT status, cost_usd, lease_expires_at, total_tokens FROM runs WHERE run_id = %s", run_id) == [
        (status.value, None, None, 6)]
    await first.aclose()


async def test_abandon_finishes_a_run_whose_terminal_event_was_stored_from_it(monkeypatch):
    """Review A1: a run cancelled by its caller whose row write failed (FR-50's write is swallowed) is
    finished from its RunCancelled by `abandon`, with its reason, writing no second RunCancelled."""
    real, held = PostgresRunStore.finish_run, []

    def failed(self, scope, *args, **kwargs):
        held.append(scope.run_id)
        raise RuntimeError("the terminal row write failed")

    monkeypatch.setattr(PostgresRunStore, "finish_run", failed)
    gate = Gate()
    first = runner_for([gate.tool], Script([("hold", "h")]))
    handle = await first.start(agent("hold"), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30)
    handle.cancel("the caller stopped it")
    assert (await asyncio.wait_for(handle.result(), 15)).status is RunStatus.CANCELLED
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    assert held == [handle.run_id] and rows("SELECT status FROM runs WHERE run_id = %s", handle.run_id) == [("running",)]
    lapse(handle.run_id)
    second = runner_for([], Script())
    async with second:
        result = await second.abandon(handle.run_id, TENANT, PROJECT, reason="nobody will recover it")
    assert (result.status, result.error, result.output, result.events) == (
        RunStatus.CANCELLED, "the caller stopped it", None, ()), result
    [cancelled] = events(handle.run_id, "RunCancelled")
    assert cancelled["reason"] == "the caller stopped it", cancelled
    assert rows("SELECT status, cost_usd, lease_expires_at FROM runs WHERE run_id = %s", handle.run_id) == [
        ("cancelled", None, None)]
    assert rows("SELECT count(*) FROM interruption_decisions d JOIN interruptions i USING (interruption_id)"
                " WHERE i.run_id = %s", handle.run_id) == [(0,)]
    await first.aclose()


async def test_a_recovery_cancelled_before_a_started_call_is_settled_reports_it_unknown(monkeypatch):
    """Pre-review F3: a started call the dead process may have run is OutcomeUnknown, not ToolCancelled,
    when the recovery is cancelled before it was settled."""
    from agentsdk.executor import ToolExecutor

    gate, later = Gate(), Gate("later")
    first, handle = await killed_mid_call([gate.tool, later.tool], Script([("hold", "h"), ("later", "l")]), gate)
    with psycopg.connect(DSN, autocommit=True) as conn:  # the later call too was prepared before the stop
        conn.execute("UPDATE paused_turns SET prepared = prepared || jsonb_build_object('1', jsonb_build_object("
                     "'call', jsonb_build_object('id', 'l', 'name', 'later', 'arguments', '{}'::jsonb),"
                     " 'interruption_id', NULL)) WHERE run_id = %s", (handle.run_id,))
    entered = threading.Event()

    async def stuck(self, *args, **kwargs):
        entered.set()
        await asyncio.sleep(3600)
    monkeypatch.setattr(ToolExecutor, "resumed", stuck)
    second = runner_for([gate.tool, later.tool], Script([("hold", "h"), ("later", "l")]))
    async with second:
        resumed = await second.resume(handle.run_id, agent("hold", "later"), config())
        assert await asyncio.to_thread(entered.wait, 30)
        resumed.cancel("the test cancels the recovery")
        await asyncio.wait_for(resumed.result(), 30)
    [tool_message] = rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'", handle.run_id)
    contents = [r["content"] for r in tool_message[0]]
    assert "may or may not have happened" in contents[0], contents
    assert "ToolCancelled" in contents[1], contents
    await first.aclose()


async def test_abandon_writes_no_results_for_the_calls_of_an_unfinished_stop(monkeypatch):
    """Pre-review F4: an unfinished stop reason's calls never ran and the live path writes no TOOL message;
    abandon writes none either."""
    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    first = runner_for([plain("free", [])], Script([("free", "f")], stop=StopReason.MAX_TOKENS))
    async with first:
        await first.run(agent("free"), "go", config())
    [run_id] = held
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    died_before_its_end(run_id)
    second = runner_for([], Script())
    async with second:
        result = await second.abandon(run_id, TENANT, PROJECT)
    assert result.status is RunStatus.CANCELLED
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'tool'", run_id) == [(0,)]
    assert events(run_id, "ToolCalled") == []


# --- FR-206: example 49 --------------------------------------------------------------------------------

EXAMPLE = Path(__file__).resolve().parent.parent / "scripts" / "49_crash_recovery.py"
# Each crash point's recovery, the refusals, abandon, NFR-61's count, the distinct keys.
EXAMPLE_CHECKS = 22  # 18 crash points, the refusals, abandon, NFR-61, the keys


def _example(*args, env_extra=None, timeout=1800):
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(EXAMPLE), *args], cwd=EXAMPLE.parent.parent, env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_example_49_offline_proves_the_in_memory_refusals_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("PASS") == 2 and "FAIL" not in done.stdout, done.stdout


def test_example_49_on_postgres_and_fake_provider_holds_every_check():
    done = _example("--postgres", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]})
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "FAIL" not in done.stdout and done.stdout.count("PASS") == EXAMPLE_CHECKS, done.stdout


@pytest.mark.docker
def test_example_49_on_postgres_and_docker_holds_every_check():
    done = _example("--postgres", "--docker", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]}, timeout=3600)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "FAIL" not in done.stdout and done.stdout.count("PASS") == EXAMPLE_CHECKS + 2, done.stdout
