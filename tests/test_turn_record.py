"""M59 gate: the turn record (FR-202, AC-117, NFR-60, NFR-61, NFR-64).

On Postgres a leased top-level run writes its task with its row; each tool turn writes its
assistant message, its `paused_turns` row (`paused` false) and its `ModelCalled` in one store call,
after the `after_model` hook; each batch not awaiting approval is recorded prepared before any of it
reaches step 6, each call started and finished; a pause records its batches and sets `paused`; the
TOOL message removes the row. The witness is the store's own rows, read here directly.

Needs DATABASE_URL and fails rather than skips without it; every row written is removed.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

import psycopg
import pytest

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner
from agentsdk.config import normalise_database_url
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.postgres import PostgresRunStore, PostgresWorkspaceStore
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT = "SYN-m59t", "p-m59t"
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
LEASE = 5


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if DSN:
        with psycopg.connect(DSN, autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = %s", (TENANT,))]
            conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                         " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
            conn.execute("DELETE FROM interruptions WHERE run_id = ANY(%s)", (ids,))
            for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (ids,))


def rows(sql, *args):
    with psycopg.connect(DSN) as conn:
        return conn.execute(sql, args).fetchall()


def respond(content="", calls=(), stop=None):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=stop or (StopReason.TOOL_CALLS if calls else StopReason.END_TURN),
                         usage=Usage(5, 1, 6))


class Script:
    """Turn i makes the calls `turns[i]`, each (tool, call id); then answers."""

    def __init__(self, *turns, stop=None):
        self.turns, self.stop = list(turns), stop

    async def send(self, request):
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn < len(self.turns):
            return respond(calls=[ToolCall(id=cid, name=name, arguments={}) for name, cid in self.turns[turn]],
                           stop=self.stop)
        return respond("done")


class Gate:
    """A tool that waits until released, so a test reads the store mid-call."""

    def __init__(self, name="hold", concurrency_safe=False):
        self.entered, self.release, self.ran = threading.Event(), threading.Event(), 0

        async def fn(**arguments):
            self.ran += 1
            self.entered.set()
            deadline = time.monotonic() + 60
            while not self.release.is_set():
                assert time.monotonic() < deadline, "the test never released the tool"
                await asyncio.sleep(0.02)
            return f"{name} ran"

        self.tool = Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA,
                                       concurrency_safe=concurrency_safe), fn=fn)


def plain(name, ran, policy=ApprovalPolicy.AUTO, concurrency_safe=False):
    def fn(**arguments):
        ran.append(name)
        return f"{name} ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy,
                              concurrency_safe=concurrency_safe), fn=fn)


def agent(*profile):
    return AgentSpec(id="agent", instructions="act", preferred_model="m:x", tool_profile=tuple(profile))


def runner_for(tools, model, **kwargs):
    kwargs.setdefault("lease_seconds", LEASE)
    return Runner({"m": model}, tools=tools, persistence=Persistence.postgres(DSN, create_schema=False), **kwargs)


CONFIG = RunConfig(tenant_id=TENANT, project_id=PROJECT)


async def until(predicate, what, timeout=30):
    deadline = time.monotonic() + timeout
    while not await asyncio.to_thread(predicate):
        assert time.monotonic() < deadline, f"{what} never came"
        await asyncio.sleep(0.05)


def test_the_migration_adds_paused_defaulting_false():
    [(default, nullable)] = rows("SELECT column_default, is_nullable FROM information_schema.columns"
                                 " WHERE table_name = 'paused_turns' AND column_name = 'paused'")
    assert default == "false" and nullable == "NO", (default, nullable)


async def test_the_task_is_written_with_the_runs_row_and_only_once():
    runner = runner_for([], Script())
    async with runner:
        result = await runner.run(agent(), "the task", CONFIG)
    assert result.status is RunStatus.COMPLETED
    users = rows("SELECT sequence_no, content FROM messages WHERE run_id = %s AND role = 'user'", result.run_id)
    assert users == [(1, "the task")], users


async def test_a_run_whose_manifest_cannot_be_written_leaves_neither_row_nor_task(monkeypatch):
    def refuse(conn, scope, manifest):
        raise RuntimeError("no manifest")
    monkeypatch.setattr(PostgresRunStore, "_insert_manifest", staticmethod(refuse))
    runner = runner_for([], Script())
    async with runner:
        try:
            result = await runner.run(agent(), "the task", CONFIG)
        except Exception:  # noqa: BLE001 - however the start's failure surfaces, nothing is kept
            result = None
    assert result is None or result.status is RunStatus.FAILED, result
    assert rows("SELECT count(*) FROM runs WHERE tenant_id = %s", TENANT) == [(0,)]
    assert rows("SELECT count(*) FROM messages WHERE tenant_id = %s", TENANT) == [(0,)]


async def test_a_running_turn_is_recorded_with_its_message_and_model_called_then_removed():
    gate = Gate()
    runner = runner_for([gate.tool], Script([("hold", "h")]))
    async with runner:
        handle = await runner.start(agent("hold"), "go", CONFIG)
        await asyncio.to_thread(gate.entered.wait, 30)
        [(paused, prepared, started, finished, number)] = rows(
            "SELECT paused, prepared, started, finished, sequence_no FROM paused_turns WHERE run_id = %s", handle.run_id)
        [(assistant,)] = rows("SELECT sequence_no FROM messages WHERE run_id = %s AND role = 'assistant'", handle.run_id)
        called = rows("SELECT payload->>'turn' FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'",
                      handle.run_id)
        gate.release.set()
        result = await handle.result()
    assert paused is False and number == assistant and called == [("1",)], (paused, number, called)
    assert prepared == {"0": {"call": {"id": "h", "name": "hold", "arguments": {}}, "interruption_id": None}}, prepared
    assert started == [0] and finished == {}, (started, finished)
    assert result.status is RunStatus.COMPLETED
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", result.run_id) == [(0,)]


async def test_a_finished_call_moves_to_finished_while_its_turn_runs():
    ran, gate = [], Gate(concurrency_safe=True)
    tools = [plain("free", ran, concurrency_safe=True), gate.tool]
    runner = runner_for(tools, Script([("free", "f"), ("hold", "h")]))
    async with runner:
        handle = await runner.start(agent("free", "hold"), "go", CONFIG)
        await asyncio.to_thread(gate.entered.wait, 30)
        await until(lambda: rows("SELECT finished ? '0' FROM paused_turns WHERE run_id = %s", handle.run_id)
                    == [(True,)], "the free call's finished mark")
        [(started, finished)] = rows("SELECT started, finished FROM paused_turns WHERE run_id = %s", handle.run_id)
        gate.release.set()
        await handle.result()
    assert started == [1] and finished["0"]["content"] == "free ran", (started, finished)


class Watch(RuntimeHook):
    """after_model sees whether ModelCalled is stored yet, and may halt."""

    def __init__(self, halt=False):
        self.halt, self.seen = halt, []

    def after_model(self, response):
        self.seen.append(rows("SELECT count(*) FROM run_events r JOIN runs u USING (run_id)"
                              " WHERE u.tenant_id = %s AND r.event_type = 'ModelCalled'", TENANT)[0][0])
        return HookOutcome(action=HookAction.HALT, reason="stop") if self.halt else HookOutcome()


async def test_model_called_is_written_after_the_after_model_hook_with_the_message():
    hook = Watch()
    runner = runner_for([plain("free", [])], Script([("free", "f")]), hook=hook)
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    assert hook.seen == [0, 1], hook.seen  # nothing stored at the first hook; the first turn's at the second
    assert result.status is RunStatus.COMPLETED


async def test_a_halting_after_model_hook_writes_model_called_alone():
    hook = Watch(halt=True)
    runner = runner_for([plain("free", [])], Script([("free", "f")]), hook=hook)
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    assert result.status is RunStatus.FAILED and result.error == "stop", (result.status, result.error)
    assert rows("SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'", result.run_id) == [(1,)]
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", result.run_id) == [(0,)]
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", result.run_id) == [(0,)]


async def test_a_response_with_an_unfinished_stop_reason_writes_no_turn_record(monkeypatch):
    from agentsdk import postgres

    calls, inserted = [], []
    real = PostgresRunStore.turn_prepared
    monkeypatch.setattr(PostgresRunStore, "turn_prepared", lambda *a, **k: calls.append(a) or real(*a, **k))
    insert = postgres._insert_paused_turn
    # M59 review N6: the row is judged where it would be written; the terminal write removes any row
    # (F4), so a row count after the run cannot see one written here.
    monkeypatch.setattr(postgres, "_insert_paused_turn", lambda *a, **k: inserted.append(a) or insert(*a, **k))
    ran = []
    runner = runner_for([plain("free", ran)], Script([("free", "f")], stop=StopReason.MAX_TOKENS))
    async with runner:
        handle = await runner.start(agent("free"), "go", CONFIG)
        result = await handle.result()
    assert result.status is RunStatus.FAILED and result.error == "max_tokens", result.error
    assert ran == [] and calls == [] and inserted == [], (ran, calls, inserted)
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", result.run_id) == [(1,)]
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", result.run_id) == [(0,)]


async def test_a_failed_prepare_write_fails_its_batch_and_runs_none_of_it(monkeypatch):
    hits = []

    def refuse(self, *args, **kwargs):
        hits.append(args)
        raise RuntimeError("prepare write refused")
    monkeypatch.setattr(PostgresRunStore, "turn_prepared", refuse)
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True)]
    runner = runner_for(tools, Script([("a", "x"), ("b", "y")]))
    async with runner:
        result = await runner.run(agent("a", "b"), "go", CONFIG)
    assert len(hits) == 1, hits  # the patch fired, once, for the one batch
    assert ran == [], ran
    called = [e.payload for e in result.events if e.event_type.value == "ToolCalled"]
    assert sorted(p["tool_call_id"] for p in called) == ["x", "y"] and all(p["is_error"] for p in called), called


async def test_a_batch_awaiting_approval_is_recorded_only_by_the_pause_write(monkeypatch):
    prepared_writes = []
    real = PostgresRunStore.turn_prepared
    monkeypatch.setattr(PostgresRunStore, "turn_prepared",
                        lambda self, run_id, prepared, finished, **k: prepared_writes.append(sorted(prepared))
                        or real(self, run_id, prepared, finished, **k))
    ran = []
    tools = [plain("free", ran), plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL), plain("after", ran)]
    runner = runner_for(tools, Script([("free", "f"), ("ask", "q"), ("after", "z")]))
    async with runner:
        handle = await runner.start(agent("free", "ask", "after"), "go", CONFIG)
        await until(lambda: rows("SELECT paused FROM paused_turns WHERE run_id = %s", handle.run_id) == [(True,)],
                    "the pause")
        [(prepared, finished)] = rows("SELECT prepared, finished FROM paused_turns WHERE run_id = %s", handle.run_id)
        [view] = await runner.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)
        from agentsdk.identity import PrincipalContext

        await runner.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True,
                            principal=PrincipalContext(agent_principal="ui", user_principal="alice"))
        await handle.result()
    # Batch 0 (free) was recorded by its own prepare write and ran; batches 1 and 2 only by the pause.
    assert prepared_writes == [[0]], prepared_writes
    # At the pause `prepared` holds the calls still to run (FR-196), the finished one in `finished` only.
    assert sorted(prepared) == ["1", "2"] and prepared["1"]["interruption_id"] is not None, prepared
    assert prepared["2"]["interruption_id"] is None and "0" in finished, (prepared, finished)
    assert ran == ["free", "ask", "after"], ran


async def test_a_failed_pause_write_runs_none_of_the_calls_it_would_have_recorded(monkeypatch):
    from agentsdk.postgres import PostgresInterruptionStore

    hits = []

    def refuse(self, *args, **kwargs):
        hits.append(1)
        raise RuntimeError("pause write refused")
    monkeypatch.setattr(PostgresInterruptionStore, "append_pause", refuse)
    ran = []
    tools = [plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL, concurrency_safe=True),
             plain("free", ran, concurrency_safe=True), plain("after", ran)]
    runner = runner_for(tools, Script([("ask", "q"), ("free", "f"), ("after", "z")]))
    async with runner:
        result = await runner.run(agent("ask", "free", "after"), "go", CONFIG)
    assert hits == [1], hits
    assert ran == [], ran  # the ungated free call of the mixed batch, and the later batch, ran neither
    called = {e.payload["tool_call_id"]: e.payload["is_error"] for e in result.events
              if e.event_type.value == "ToolCalled"}
    assert called == {"q": True, "f": True, "z": True}, called


async def test_aclose_does_not_detach_a_run_whose_turn_record_is_not_paused():
    """FR-193 as amended: aclose() detaches a run only while its row is paused. A running turn's row is
    not, so the run is neither detached nor stopped by it (FR-151: aclose ends no run)."""
    gate = Gate()
    runner = runner_for([gate.tool], Script([("hold", "h")]))
    handle = await runner.start(agent("hold"), "go", CONFIG)
    await asyncio.to_thread(gate.entered.wait, 30)
    assert rows("SELECT paused FROM paused_turns WHERE run_id = %s", handle.run_id) == [(False,)]
    closing = asyncio.ensure_future(runner.aclose())
    await asyncio.sleep(0.5)
    gate.release.set()
    result = await asyncio.wait_for(handle.result(), 30)  # no RunDetached
    await closing
    assert result.status is RunStatus.COMPLETED and gate.ran == 1, (result.status, result.error)


async def test_a_running_turns_unpaused_row_is_recovered_and_spares_its_workspace():
    """M59 pinned `not paused` here; M60 (FR-204, P6-D28) recovers the run and spares its workspace
    whatever its owner's state, its started call OutcomeUnknown and its cost unknown."""
    gate = Gate()
    first = runner_for([gate.tool], Script([("hold", "h")]))
    handle = await first.start(agent("hold"), "go", CONFIG)
    try:
        await asyncio.to_thread(gate.entered.wait, 30)
        with psycopg.connect(DSN, autocommit=True) as conn:  # its lease lapsed, as a killed owner's
            conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second', owner = 'gone:1:1'"
                         " WHERE run_id = %s", (handle.run_id,))
        spared = await asyncio.to_thread(PostgresWorkspaceStore(DSN).resumable_runs, [handle.run_id])
        assert spared == {handle.run_id}, spared
        second = runner_for([gate.tool], Script([("hold", "h")]))
        async with second:
            resumed = await second.resume(handle.run_id, agent("hold"), CONFIG)
            result = await resumed.result()
        assert result.status is RunStatus.COMPLETED and result.output == "done", (result.status, result.error)
        assert result.cost_usd is None and gate.ran == 1, (result.cost_usd, gate.ran)
        assert rows("SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ToolOutcomeUnknown'",
                    handle.run_id) == [(1,)]
    finally:
        gate.release.set()
        await first.aclose()


async def test_a_failed_combined_write_fails_the_run_with_its_usage_and_stores_no_model_called(monkeypatch):
    from agentsdk.postgres import PostgresSessionStore

    hits = []

    def refuse(self, *args, **kwargs):
        hits.append(1)
        raise RuntimeError("the combined write failed")
    monkeypatch.setattr(PostgresSessionStore, "append_turn", refuse)
    ran = []
    runner = runner_for([plain("free", ran)], Script([("free", "f")]))
    async with runner:
        try:
            result = await runner.run(agent("free"), "go", CONFIG)
        except Exception:  # noqa: BLE001 - a store failure may surface either way; the rows decide
            result = None
    assert hits == [1] and ran == [], (hits, ran)
    [(run_id, status)] = rows("SELECT run_id::text, status FROM runs WHERE tenant_id = %s", TENANT)
    assert status == "failed", status
    if result is not None:
        assert result.status is RunStatus.FAILED and result.usage.total_tokens == 6, result
    assert rows("SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'", run_id) == [(0,)]
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", run_id) == [(0,)]


class Raising(RuntimeHook):
    def after_model(self, response):
        raise RuntimeError("the hook broke")


async def test_an_after_model_hook_that_raises_still_writes_model_called():
    runner = runner_for([plain("free", [])], Script([("free", "f")]), hook=Raising())
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    [(run_id, status)] = rows("SELECT run_id::text, status FROM runs WHERE tenant_id = %s", TENANT)
    assert status == "failed", status
    assert "the hook broke" in (result.error or ""), result.error
    assert rows("SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'", run_id) == [(1,)]
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", run_id) == [(0,)]


async def test_a_failed_started_mark_leaves_its_call_unrun(monkeypatch):
    hits = []

    def refuse(self, *args, **kwargs):
        hits.append(1)
        raise RuntimeError("the started mark failed")
    monkeypatch.setattr(PostgresRunStore, "paused_call_started", refuse)
    ran = []
    runner = runner_for([plain("free", ran)], Script([("free", "f")]))
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    assert hits == [1] and ran == [], (hits, ran)
    [called] = [e.payload for e in result.events if e.event_type.value == "ToolCalled"]
    assert called["is_error"], called


async def test_a_failed_finished_mark_leaves_its_call_started(monkeypatch):
    hits = []

    def refuse(self, *args, **kwargs):
        hits.append(1)
        raise RuntimeError("the finished mark failed")
    monkeypatch.setattr(PostgresRunStore, "paused_call_finished", refuse)
    ran, gate = [], Gate(concurrency_safe=True)
    runner = runner_for([plain("free", ran, concurrency_safe=True), gate.tool], Script([("free", "f"), ("hold", "h")]))
    async with runner:
        handle = await runner.start(agent("free", "hold"), "go", CONFIG)
        await asyncio.to_thread(gate.entered.wait, 30)
        await until(lambda: ran == ["free"] and hits, "the free call and its refused finished mark")
        [(started, finished)] = rows("SELECT started, finished FROM paused_turns WHERE run_id = %s", handle.run_id)
        gate.release.set()
        await handle.result()
    assert sorted(started) == [0, 1] and finished == {}, (started, finished)


async def test_a_run_cancelled_between_its_message_and_its_calls_keeps_no_turn_record():
    """The cancel lands in the after_model hook, so the assistant message and its row are written and
    the checkpoint before the calls stops the run with no TOOL message: the terminal write removes the
    row (FR-202), so no ended run keeps one."""
    holder = {}

    class CancelAfterModel(RuntimeHook):
        def after_model(self, response):
            holder["handle"].cancel("stop")
            return HookOutcome()

    ran = []
    runner = runner_for([plain("free", ran)], Script([("free", "f")]), hook=CancelAfterModel())
    async with runner:
        holder["handle"] = handle = await runner.start(agent("free"), "go", CONFIG)
        result = await handle.result()
    assert result.status is RunStatus.CANCELLED and ran == [], (result.status, ran)
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", result.run_id) == [(1,)]
    assert rows("SELECT count(*) FROM paused_turns WHERE run_id = %s", result.run_id) == [(0,)]


def refusing_model_called(monkeypatch, hits):
    """PostgresEventStore.write refuses ModelCalled, inside whichever transaction it is given."""
    from agentsdk.events import EventType
    from agentsdk.postgres import PostgresEventStore

    real = PostgresEventStore.write

    def write(self, conn, event_type, *args, **kwargs):
        if event_type is EventType.MODEL_CALLED:
            hits.append(1)
            raise RuntimeError("ModelCalled could not be written")
        return real(self, conn, event_type, *args, **kwargs)
    monkeypatch.setattr(PostgresEventStore, "write", write)


async def test_a_raising_hooks_error_ends_the_run_even_when_model_called_cannot_be_written(monkeypatch):
    """M59 review N3 (pre-review F3): the hook raises and its ModelCalled write fails too; the run's error
    is the hook's, not the event's."""
    hits = []
    refusing_model_called(monkeypatch, hits)
    runner = runner_for([plain("free", [])], Script([("free", "f")]), hook=Raising())
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    assert hits, "the ModelCalled write was never reached"
    assert result.status is RunStatus.FAILED and "the hook broke" in (result.error or ""), result.error
    assert "ModelCalled could not be written" not in (result.error or ""), result.error


async def test_model_called_is_in_the_combined_writes_transaction(monkeypatch):
    """M59 review N6: the event refused inside append_turn's transaction takes the message and the turn
    row with it; written after it, the message would be stored."""
    hits = []
    refusing_model_called(monkeypatch, hits)
    ran = []
    runner = runner_for([plain("free", ran)], Script([("free", "f")]))
    async with runner:
        result = await runner.run(agent("free"), "go", CONFIG)
    assert hits and ran == [], (hits, ran)
    assert result.status is RunStatus.FAILED, result.status
    assert rows("SELECT count(*) FROM messages WHERE run_id = %s AND role = 'assistant'", result.run_id) == [(0,)]
    assert rows("SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'",
                result.run_id) == [(0,)]


async def test_the_prepare_write_is_owned():
    """M59 review N6: another owner's prepare write is refused RunLeaseLost and changes nothing."""
    from agentsdk.errors import RunLeaseLost

    gate = Gate()
    runner = runner_for([gate.tool], Script([("hold", "h")]))
    async with runner:
        handle = await runner.start(agent("hold"), "go", CONFIG)
        await asyncio.to_thread(gate.entered.wait, 30)
        try:
            before = rows("SELECT prepared, finished FROM paused_turns WHERE run_id = %s", handle.run_id)
            with pytest.raises(RunLeaseLost):
                await asyncio.to_thread(PostgresRunStore(DSN).turn_prepared, handle.run_id,
                                        {5: ToolCall(id="x", name="hold", arguments={})}, {}, owner="someone-else")
            assert rows("SELECT prepared, finished FROM paused_turns WHERE run_id = %s", handle.run_id) == before
        finally:
            gate.release.set()
        await handle.result()


async def test_a_run_that_writes_no_turn_record_also_calls_its_hook_before_model_called(monkeypatch):
    """M59 review N4 (pre-review F5): hook-first is every Postgres run's order (FR-202, NFR-60), not only a
    recorded one's. A child run (parent_run_id set) writes no turn record (FR-202's Whose)."""
    from agentsdk import postgres

    inserted = []
    insert = postgres._insert_paused_turn
    monkeypatch.setattr(postgres, "_insert_paused_turn", lambda *a, **k: inserted.append(a) or insert(*a, **k))
    parent = runner_for([], Script())
    async with parent:
        first = await parent.run(agent(), "the parent", CONFIG)

    class ChildWatch(RuntimeHook):
        def __init__(self):
            self.seen = []

        def after_model(self, response):
            self.seen.append(rows("SELECT count(*) FROM run_events r JOIN runs u USING (run_id)"
                                  " WHERE u.parent_run_id = %s AND r.event_type = 'ModelCalled'", first.run_id)[0][0])
            return HookOutcome()

    hook = ChildWatch()
    ran = []
    child = runner_for([plain("free", ran)], Script([("free", "f")]), hook=hook)
    async with child:
        result = await child.run(agent("free"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT,
                                                                 parent_run_id=first.run_id))
    assert result.status is RunStatus.COMPLETED and ran == ["free"], (result.status, result.error)
    assert inserted == [], inserted
    assert hook.seen == [0, 1], hook.seen
