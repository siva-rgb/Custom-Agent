"""FR-211, AC-121, NFR-65, NFR-68 (M63): what a run records for a re-run.

On Postgres every model call has its `model_answers` row, written with its ModelCalled on each write
path; every stored result carries its stage and call hash, kept across a pause, a recovery and an
abandon; every interruption names its message and position. In memory nothing is recorded. The
recording is shown sufficient: each request rebuilt from the stored history and the run's own spec
hashes to its stored hash, and each call hash is the recorded call's. Stripped of what M63 adds, a run
still rebuilds and checks as before M63.

Runs are written in this file's own tenancies (`SYN-m63a`, `SYN-m63o`, used by nothing else), which the
fixture removes afterwards; the executor tests touch no database.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import os
import statistics
import time
from decimal import Decimal

import psycopg
import pytest

from agentsdk import Persistence, RunConfig, RunStatus, Runner
from agentsdk.config import normalise_database_url
from agentsdk.context import ContextAssembler
from agentsdk.budget import BudgetPolicy
from agentsdk.errors import ModelError, OutcomeUnknown, ToolBlocked, ToolCancelled, ToolExecutionError, WorkspaceLost
from agentsdk.events import EventType
from agentsdk.executor import ToolExecutor, _CallState
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook
from agentsdk.loop import AgentLoop
from agentsdk.model import ModelRequest, ModelResponse, StopReason, Usage
from agentsdk.outcomes import ApprovalRequired, Completed, Failed
from agentsdk.permissions import AllowlistPermissionChecker
from agentsdk import postgres
from agentsdk.postgres import PostgresEventStore, PostgresSessionStore, RunScope
from agentsdk.primitives import ContentProvenance, Message, Role, ToolCall, ToolResult
from agentsdk.recording import STAGES, CallStage, ModelAnswer, call_hash, canonical, request_hash
from agentsdk.tools import ApprovalPolicy, Tool, ToolRegistry, ToolSpec
from tests.test_crash_recovery import APPROVER, REGISTRY, SCHEMA, Gate, Script, kill, plain, respond, runner_for

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER = "SYN-m63a", "p-m63a", "SYN-m63o"
needs_db = pytest.mark.skipif(not DSN, reason="needs Postgres")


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
        conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))  # a compaction's replaced turns
        for table in ("model_answers", "paused_turns", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


def rows(sql, *args):
    with psycopg.connect(DSN) as conn:
        return conn.execute(sql, args).fetchall()


def config(tenant=TENANT, **fields):
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 6, **fields})


def spec(*profile, instructions="act"):
    from agentsdk import AgentSpec

    return AgentSpec(id="agent", instructions=instructions, preferred_model="m:scripted", tool_profile=tuple(profile))


def answers(run_id):
    return [r[0] for r in rows("SELECT to_jsonb(a) FROM model_answers a WHERE run_id = %s ORDER BY ordinal", run_id)]


def model_called(run_id):
    return rows("SELECT sequence_no, payload FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'"
                " ORDER BY sequence_no", run_id)


def stored_messages(run_id):
    return rows("SELECT sequence_no, role, content, tool_calls, tool_results FROM messages WHERE run_id = %s"
                " ORDER BY sequence_no", run_id)


def results(run_id):
    return [r for (found,) in rows("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                   " ORDER BY sequence_no", run_id) for r in found]


def hashed(call=None, request=None):
    """A hash taken as the store takes it: arguments normalised through jsonb."""
    with psycopg.connect(DSN) as conn:
        normalise = postgres._normaliser(conn)
        return call_hash(call, normalise) if request is None else request_hash(request, normalise)


class Recording(Script):
    """A Script that keeps every request it was sent."""

    def __init__(self, *turns, **kwargs):
        super().__init__(*turns, **kwargs)
        self.requests = []

    async def send(self, request):
        self.requests.append(request)
        return await super().send(request)


def every_call_answered(run_id):
    """Each ModelCalled has its answer, joined by event_seq; ordinals run 1..n."""
    found, called = answers(run_id), model_called(run_id)
    assert [a["ordinal"] for a in found] == list(range(1, len(found) + 1)), found
    assert sorted(a["event_seq"] for a in found) == [seq for seq, _ in called], (found, called)
    by_seq = {a["event_seq"]: a for a in found}
    for seq, payload in called:
        answer = by_seq[seq]
        assert answer["usage"] == payload["usage"] and answer["stop_reason"] == payload["stop_reason"], answer
        assert (answer["cost_usd"] is None) == (payload["cost_usd"] is None)
        if payload["cost_usd"] is not None:
            assert Decimal(str(answer["cost_usd"])) == Decimal(payload["cost_usd"])
        assert answer["turn"] == payload["turn"] and answer["request_hash"], answer
        assert answer["purpose"] == ("compaction" if payload.get("purpose") == "compaction" else "turn")
    return found


# =================================================================================================
# The answer, on each write path
# =================================================================================================


@needs_db
async def test_every_model_call_has_its_answer_written_with_its_model_called():
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True), plain("c", ran)]
    script = Recording([("a", "c0", {"x": "1"}), ("b", "c1")], [("c", "c2")])
    async with runner_for(tools, script) as r:
        result = await r.run(spec("a", "b", "c"), "go", config())
    assert result.status is RunStatus.COMPLETED, result.error
    found = every_call_answered(result.run_id)
    assistants = [m for m in stored_messages(result.run_id) if m[1] == "assistant"]
    assert [a["message_seq"] for a in found] == [m[0] for m in assistants]
    for answer, message in zip(found, assistants):
        assert answer["message"]["content"] == message[2] and answer["message"]["tool_calls"] == message[3]
    # Its request hash is the hash of the request the client received.
    assert [a["request_hash"] for a in found] == [hashed(request=q) for q in script.requests]


class Rewrites(RuntimeHook):
    def __init__(self, action):
        self.action = action

    def after_model(self, response):
        if self.action == "raise":
            raise RuntimeError("the hook broke")
        if self.action == "halt":
            return HookOutcome(action=HookAction.HALT, reason="stopped by the hook")
        return HookOutcome(action=HookAction.MODIFY, replacement=ModelResponse(
            message=Message(role=Role.ASSISTANT, content="[redacted]"), stop_reason=response.stop_reason,
            usage=response.usage))


@needs_db
async def test_the_answer_is_the_models_before_the_after_model_hook():
    async with runner_for([], Recording(answer="the secret")) as r:
        r._hook = Rewrites("modify")
        result = await r.run(spec(), "go", config())
    [answer] = every_call_answered(result.run_id)
    [message] = [m for m in stored_messages(result.run_id) if m[1] == "assistant"]
    assert message[2] == "[redacted]" and answer["message"]["content"] == "the secret", (message, answer)


@pytest.mark.parametrize("action", ["halt", "raise"])
@needs_db
async def test_a_model_called_written_alone_has_its_answer_in_one_store_call(monkeypatch, action):
    """An after_model HALT or raise writes its ModelCalled alone: one append_answer call, with its answer."""
    calls = []
    real = PostgresSessionStore.append_answer

    def counted(self, *args, **kwargs):
        calls.append(args[2]["turn"])
        return real(self, *args, **kwargs)

    monkeypatch.setattr(PostgresSessionStore, "append_answer", counted)
    async with runner_for([], Recording(answer="hello")) as r:
        r._hook = Rewrites(action)
        result = await r.run(spec(), "go", config())
    assert result.status is RunStatus.FAILED, result.status
    assert calls == [1], calls
    [answer] = every_call_answered(result.run_id)
    assert answer["message_seq"] is None and answer["message"]["content"] == "hello", answer


@needs_db
async def test_a_compaction_call_has_its_answer():
    from tests.test_compaction_record import CLEAN, POLICY, READ, READER, Model
    from tests.test_compaction_record import config as compaction_config

    runner = Runner({"m": Model(["read"] * 6)}, tools=[READ, CLEAN],
                    persistence=Persistence.postgres(DSN, create_schema=False))
    import dataclasses

    result = await runner.run(READER, "go", dataclasses.replace(compaction_config(context_policy=POLICY),
                                                                tenant_id=TENANT, project_id=PROJECT))
    found = every_call_answered(result.run_id)
    compactions = [a for a in found if a["purpose"] == "compaction"]
    assert compactions and all(a["message_seq"] is None for a in compactions), found
    assert all(a["message_seq"] is not None for a in found if a["purpose"] == "turn"), found


@needs_db
async def test_a_failed_answer_write_fails_the_run_with_nothing_of_its_turn_stored(monkeypatch):
    def refuses(conn, run_id, answer, event_seq, message_seq):
        raise RuntimeError("the answer could not be written")

    monkeypatch.setattr(postgres, "_insert_answer", refuses)
    async with runner_for([], Recording(answer="hello")) as r:
        result = await r.run(spec(), "go", config())
    assert result.status is RunStatus.FAILED and "the answer could not be written" in result.error, result.error
    # Its transaction held the message and the ModelCalled: neither is stored.
    assert [m for m in stored_messages(result.run_id) if m[1] == "assistant"] == []
    assert model_called(result.run_id) == [] and answers(result.run_id) == []


class Loose:
    """A sink that names no scope, so it cannot join a store's transaction."""

    def __init__(self, inner):
        self.inner, self.emitted = inner, []

    def emit(self, event_type, payload=None, **identifiers):
        self.emitted.append(event_type)
        return self.inner.emit(event_type, payload, **identifiers)


@needs_db
async def test_under_a_sink_that_cannot_join_the_answer_follows_with_no_event_seq():
    async with runner_for([], Recording()) as r:
        result = await r.run(spec(), "go", config())
    scope = RunScope(run_id=result.run_id, tenant_id=TENANT, project_id=PROJECT)
    store = PostgresSessionStore(DSN, scope)
    sink = Loose(PostgresEventStore(DSN, TENANT, PROJECT, result.run_id))
    request = ModelRequest(messages=(Message(role=Role.USER, content="again"),))
    answer = ModelAnswer(request=request, purpose="turn", turn=9, stop_reason="end_turn", usage={"prompt_tokens": 1},
                         cost_usd="0.5", message=Message(role=Role.ASSISTANT, content="late"))
    sequence_no = await asyncio.to_thread(lambda: store.append_turn(
        result.run_id, Message(role=Role.ASSISTANT, content="late"), False, sink, EventType.MODEL_CALLED,
        {"turn": 9}, answer=answer))
    await asyncio.to_thread(store.append_answer, result.run_id, sink, {"turn": 10}, answer)
    late = [a for a in answers(result.run_id) if a["turn"] == 9]
    assert sink.emitted == [EventType.MODEL_CALLED] * 2
    assert [(a["event_seq"], a["message_seq"]) for a in late] == [(None, sequence_no), (None, None)], late
    assert late[0]["request_hash"] == hashed(request=request)


# =================================================================================================
# Each call's stage and hash
# =================================================================================================


def executor(*tools, allowed=None, hook=None):
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    names = {t.spec.name for t in tools} if allowed is None else allowed
    return ToolExecutor(registry, AllowlistPermissionChecker(set(names)), hook)


def tool(name="t", fn=None, needs=None, **fields):
    async def run(**arguments):
        return "ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, **fields), fn=fn or run,
                needs_approval=needs)


class RejectsBefore(RuntimeHook):
    def __init__(self, action=HookAction.REJECT, replacement=None):
        self.action, self.replacement = action, replacement

    def before_tool(self, tool_call):
        return HookOutcome(action=self.action, replacement=self.replacement)


CALL = ToolCall(id="k", name="t", arguments={"x": "1"})


async def test_each_step_a_call_stops_at_is_its_stage():
    """FR-211: the stage of the step entered last, and the post-hook call once step 5 produced one."""
    assert (await executor().execute(CALL)).stage == "resolve"
    assert (await executor(tool()).execute(ToolCall(id="k", name="t", arguments={"x": 1}))).stage == "validate"
    assert (await executor(tool(), allowed=set()).execute(CALL)).stage == "permission"
    refused = await executor(tool(), hook=RejectsBefore()).execute(CALL)
    assert (refused.stage, refused.call) == ("hook", None)
    for outcome in (refused, await executor().execute(CALL)):
        assert outcome.call is None  # step 5 produced no call: its hash is null

    def broken(arguments):
        raise ValueError("cannot tell")
    failed = await executor(tool(needs=broken)).execute(CALL)
    assert (failed.stage, failed.call) == ("approval", CALL), failed

    replaced = ToolCall(id="k", name="t", arguments={"x": "2"})
    done = await executor(tool(), hook=RejectsBefore(HookAction.MODIFY, replaced)).execute(CALL)
    assert isinstance(done, Completed) and (done.stage, done.call) == ("ran", replaced), done

    async def raises(**arguments):
        raise RuntimeError("the tool broke")
    assert (await executor(tool(fn=raises)).execute(CALL)).stage == "ran"


async def test_a_call_past_step_5_that_never_began_is_ready_and_the_settled_ones_their_own():
    run = executor(tool())
    prepared = await run.prepare(CALL)

    class NoSlot:
        async def __aenter__(self):
            raise RuntimeError("no slot")

        async def __aexit__(self, *exc):
            return False

    assert (await run.run_prepared(prepared, lambda name: NoSlot())).stage == "ready"

    async def blocked(**arguments):
        raise ToolBlocked("changed")
    assert (await executor(tool(fn=blocked)).execute(CALL)).stage == "ready"  # ToolBlocked at step 6
    prepared = await run.prepare(CALL)
    assert (await run.check_failed(prepared, "no store")).stage == "ready"  # a call that needed no approval
    assert (await run.cancelled(prepared)).stage == "cancelled"
    assert (await run.cancelled(CALL)).call is None
    assert (await run.outcome_unknown(prepared)).stage == "unknown"
    assert (await run.workspace_lost(prepared)).stage == "lost"
    assert (await run.outcome_unknown_call(CALL)).call is None
    assert (await run.outcome_unknown_call(CALL, recorded=True)).call == CALL
    asked = await executor(tool(approval_policy=ApprovalPolicy.REQUIRE_APPROVAL)).prepare(CALL)
    assert isinstance(asked, ApprovalRequired)
    assert (await run.check_failed(asked.prepared, "no store")).stage == "approval"
    rejected = await run.rejected(asked.prepared, "no", "urn:agentsdk:decision:x")
    assert (rejected.stage, rejected.call) == ("approval", asked.prepared.tool_call)


@needs_db
async def test_every_stored_result_has_its_stage_and_hash_numbers_as_the_store_returns_them(monkeypatch):
    """Arguments whose numbers JSONB normalises: the stored hash is the hash of the call as stored, and
    the next request rebuilt from the stored history hashes to its stored request_hash."""
    prepared = []
    real = postgres.PostgresRunStore.turn_prepared

    def kept(self, run_id, ready, finished, **kwargs):
        prepared.append(dict(ready))
        return real(self, run_id, ready, finished, **kwargs)

    monkeypatch.setattr(postgres.PostgresRunStore, "turn_prepared", kept)
    edges = {"x": "s", "big": 2 ** 70, "e": 1e300, "f": 1.0, "neg": -0.0, "small": 1.5e-7, "nested": [1.10, {"z": 3}]}
    ran = []
    tools = [plain("a", ran), plain("b", ran)]
    script = Recording([("a", "c0", edges), ("missing", "c1"), ("b", "c2", {"x": 5})])
    async with runner_for(tools, script) as r:
        result = await r.run(spec("a", "b"), "go", config())
    assert result.status is RunStatus.COMPLETED, result.error
    found = results(result.run_id)
    assert [(x["stage"], x["call_hash"] is None) for x in found] == [("ran", False), ("resolve", True),
                                                                      ("validate", True)], found
    [(calls,)] = rows("SELECT tool_calls FROM messages WHERE run_id = %s AND role = 'assistant'"
                      " AND tool_calls IS NOT NULL", result.run_id)
    as_stored = ToolCall(id="c0", name="a", arguments=calls[0]["arguments"])
    assert found[0]["call_hash"] == call_hash(as_stored) == hashed(ToolCall(id="c0", name="a", arguments=edges))
    assert found[0]["call_hash"] == hashed(prepared[0][0]), "the hash of the call in the turn record"
    assert every_call_answered(result.run_id)[1]["request_hash"] == hashed(request=script.requests[1])


@needs_db
async def test_each_request_rebuilt_from_the_stored_history_and_spec_hashes_to_its_recorded_hash():
    """FR-211's sufficiency: an uncompacted, unrecovered run's requests, rebuilt through the loop's
    assembler from the stored messages and the run's own spec, hash to the stored hashes."""
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True), plain("c", ran)]
    agent = spec("a", "b", "c", instructions="be brief")
    script = Recording([("a", "c0", {"x": "1", "n": 2.50}), ("b", "c1")], [("c", "c2", {"x": "é "})])
    async with runner_for(tools, script) as r:
        result = await r.run(agent, "go", config())
    registry = ToolRegistry()
    for item in tools:
        registry.register(item)
    history = [postgres._message_from_row(m[1:]) for m in stored_messages(result.run_id)]
    seqs = [m[0] for m in stored_messages(result.run_id)]
    for answer in answers(result.run_id):
        before = [m for m, seq in zip(history, seqs) if seq < answer["message_seq"]]
        rebuilt = ContextAssembler().build(before, registry.schemas(), instructions=agent.instructions,
                                           model_settings={"model": "scripted"})
        assert hashed(request=rebuilt) == answer["request_hash"], answer["ordinal"]
    assert len(answers(result.run_id)) == 3


# =================================================================================================
# Kept across a pause, a recovery and an abandon; interruptions placed
# =================================================================================================


async def wait_pending(r, run_id):
    for _ in range(300):
        views = await r.interruptions(TENANT, PROJECT, run_id=run_id, pending_only=True)
        if views and all(v.waiting for v in views):
            return views
        await asyncio.sleep(0.05)
    raise AssertionError("never paused")


@needs_db
async def test_a_paused_turns_results_keep_their_stages_and_its_interruptions_their_place():
    ran = []
    tools = [plain("free", ran), plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL),
             plain("deny", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    async with runner_for(tools, Script([("free", "f"), ("ask", "q", {"x": "yes"}), ("deny", "d")])) as r:
        handle = await r.start(spec("free", "ask", "deny"), "go", config())
        views = await wait_pending(r, handle.run_id)
        [(finished,)] = rows("SELECT finished FROM paused_turns WHERE run_id = %s", handle.run_id)
        assert finished["0"]["stage"] == "ran" and finished["0"]["call_hash"], finished
        by_call = {v.interruption.tool_call_id: v.interruption for v in views}
        await r.decide(TENANT, PROJECT, by_call["q"].interruption_id, approve=True, principal=APPROVER)
        await r.decide(TENANT, PROJECT, by_call["d"].interruption_id, approve=False, principal=APPROVER)
        result = await handle.result()
    assert result.status is RunStatus.COMPLETED, result.error
    [(seq,)] = rows("SELECT sequence_no FROM messages WHERE run_id = %s AND role = 'assistant'"
                    " AND tool_calls IS NOT NULL", handle.run_id)
    placed = rows("SELECT tool_call_id, message_seq, position, request FROM interruptions WHERE run_id = %s"
                  " ORDER BY position", handle.run_id)
    assert [(p[0], p[1], p[2]) for p in placed] == [("q", seq, 1), ("d", seq, 2)], placed
    found = results(handle.run_id)
    assert [x["stage"] for x in found] == ["ran", "ran", "approval"], found
    # Each hash is the call the interruption recorded, rebuilt from its request and its post-hook id.
    for (call_id, _, _, request), stored in zip(placed, found[1:]):
        assert stored["call_hash"] == hashed(ToolCall(id=call_id, name=request["tool"],
                                                      arguments=request["arguments"])), stored
    async with runner_for([], Script()) as reader:
        record = await reader.reconstruct(handle.run_id, TENANT, PROJECT)
    assert [len(c.interruptions) for t in record.turns for c in t.calls] == [0, 1, 1]
    report = record.check()
    assert report.discrepancies == [] and report.examined.get("approvals") == 2, report


@needs_db
async def test_a_recovered_turn_keeps_its_finished_stage_and_settles_the_rest():
    ran, gate = [], Gate()
    tools = [plain("free", ran), gate.tool, plain("later", ran)]
    first = runner_for(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]))
    handle = await first.start(spec("free", "hold", "later"), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30), "the held call never began"
    await kill(first, handle)
    second = runner_for(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]))
    async with second:
        result = await (await second.resume(handle.run_id, spec("free", "hold", "later"), config())).result()
    assert result.status is RunStatus.COMPLETED, result.error
    found = results(handle.run_id)
    assert [x["stage"] for x in found] == ["ran", "unknown", "ran"], found
    assert all(x["call_hash"] for x in found), found
    every_call_answered(handle.run_id)


@needs_db
async def test_an_abandoned_turn_gives_unknown_and_cancelled_with_the_finished_kept():
    ran, gate = [], Gate()
    tools = [plain("free", ran), gate.tool, plain("later", ran)]
    first = runner_for(tools, Script([("free", "f"), ("hold", "h"), ("later", "l")]))
    handle = await first.start(spec("free", "hold", "later"), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30), "the held call never began"
    await kill(first, handle)
    [(prepared,)] = rows("SELECT prepared FROM paused_turns WHERE run_id = %s", handle.run_id)
    second = runner_for(tools, Script())
    async with second:
        await second.abandon(handle.run_id, TENANT, PROJECT)
    found = results(handle.run_id)
    assert [x["stage"] for x in found] == ["ran", "unknown", "cancelled"], found
    held = prepared["1"]["call"]
    assert found[1]["call_hash"] == hashed(ToolCall(id=held["id"], name=held["name"], arguments=held["arguments"]))
    assert found[2]["call_hash"] is None, "a call never prepared has no hash"


# =================================================================================================
# In memory nothing is recorded
# =================================================================================================


async def test_in_memory_nothing_is_recorded(monkeypatch):
    """M63 r1 N4: the run's own session store is the bound wrapper, so that is what is watched; every
    TOOL message reaches it with no stages."""
    from agentsdk.session import _BoundInMemorySessions

    seen = []
    real = _BoundInMemorySessions.append

    def watched(self, run_id, message, **kwargs):
        seen.append((message.role, kwargs))
        return real(self, run_id, message)

    monkeypatch.setattr(_BoundInMemorySessions, "append", watched)
    ran = []
    tools = [plain("a", ran), plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    runner = Runner({"m": Script([("a", "c0"), ("ask", "c1")])}, tools=tools, model_registry=REGISTRY)
    handle = await runner.start(spec("a", "ask"), "go", config())
    for _ in range(300):
        views = await runner.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)
        if views:
            break
        await asyncio.sleep(0.05)
    assert (views[0].interruption.message_seq, views[0].interruption.position) == (None, None)
    await runner.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
    result = await handle.result()
    assert result.status is RunStatus.COMPLETED, result.error
    tool_writes = [kwargs for role, kwargs in seen if role is Role.TOOL]
    assert len(tool_writes) == 1 and tool_writes[0] == {}, seen  # one turn, both calls


# =================================================================================================
# Stripped of what M63 adds, a run rebuilds and checks as before
# =================================================================================================


@needs_db
async def test_a_run_stripped_of_its_recording_rebuilds_and_checks_as_before_m63():
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True),
             plain("ask", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    async with runner_for(tools, Script([("a", "c0"), ("b", "c1")], [("ask", "c2")])) as r:
        handle = await r.start(spec("a", "b", "ask"), "go", config())
        views = await wait_pending(r, handle.run_id)
        await r.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
        await handle.result()
        recorded = (await r.reconstruct(handle.run_id, TENANT, PROJECT))
        before = recorded.check()
        assert all(t.answer is not None for t in recorded.turns), "every turn joined to its answer"
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute("DELETE FROM model_answers WHERE run_id = %s", (handle.run_id,))
            conn.execute("UPDATE messages SET tool_results = (SELECT jsonb_agg(r - 'stage' - 'call_hash')"
                         " FROM jsonb_array_elements(tool_results) r) WHERE run_id = %s AND role = 'tool'",
                         (handle.run_id,))
            conn.execute("UPDATE interruptions SET message_seq = NULL, position = NULL WHERE run_id = %s",
                         (handle.run_id,))
        stripped = await r.reconstruct(handle.run_id, TENANT, PROJECT)
    after = stripped.check()
    assert results(handle.run_id) and all("stage" not in x for x in results(handle.run_id))
    assert before.discrepancies == [] and after.discrepancies == [], (before, after)
    assert after.examined == before.examined and after.exempted == before.exempted, (before, after)
    assert [[c.call["id"] for c in t.calls] for t in stripped.turns] == \
        [[c.call["id"] for c in t.calls] for t in recorded.turns]
    assert [len(c.interruptions) for t in stripped.turns for c in t.calls] == [0, 0, 1]
    assert all(t.answer is None for t in stripped.turns)


# =================================================================================================
# NFR-65: the added time of the writes
# =================================================================================================


@needs_db
async def test_nfr65_the_added_time_of_each_recording_write_is_under_10_ms_median():
    """Measured over 200 calls of each write, with and without what M63 adds, the hashes included:
    append_turn and its answer, a TOOL message's append and its stages, turn_prepared and a refused
    call's stage, paused_call_finished and its stage (M63 r1 F6). Each write's median added time is
    reported and gated under 10 ms on its own."""
    async with runner_for([], Recording()) as r:
        result = await r.run(spec(), "go", config())
    run_id = result.run_id
    store = PostgresSessionStore(DSN, RunScope(run_id=run_id, tenant_id=TENANT, project_id=PROJECT))
    sink = PostgresEventStore(DSN, TENANT, PROJECT, run_id)
    history = tuple(Message(role=Role.USER, content="word " * 200) for _ in range(20))
    call = ToolCall(id="c", name="a", arguments={"x": "1", "n": [1.5, 2, {"deep": "y" * 100}]})
    request = ModelRequest(messages=(*history, Message(role=Role.ASSISTANT, tool_calls=(call,))),
                           tools=({"type": "function", "function": {"name": "a", "parameters": SCHEMA}},),
                           instructions="act", model_settings={"model": "scripted"})
    message = Message(role=Role.ASSISTANT, content="", tool_calls=(call,))
    answer = ModelAnswer(request=request, purpose="turn", turn=1, stop_reason="tool_calls", usage={"prompt_tokens": 5},
                         cost_usd="0.01", message=message)
    tool_message = Message(role=Role.TOOL, tool_results=(ToolResult(
        tool_call_id="c", content="x" * 500, provenance=ContentProvenance.executor_error("X"), is_error=True),))
    stages = [CallStage("ran", call)]

    def timed(fn, *args, **kwargs):
        started = time.perf_counter()
        fn(*args, **kwargs)
        return (time.perf_counter() - started) * 1000

    runs = postgres.PostgresRunStore(DSN)
    [result_of] = tool_message.tool_results

    def measure():
        added = {"append_turn": [], "append": [], "turn_prepared": [], "paused_call_finished": []}
        # The turn record's writes first: a TOOL message's append removes the record.
        store.append_turn(run_id, message, True, sink, EventType.MODEL_CALLED, {"turn": 1})
        for _ in range(200):
            plain = timed(runs.turn_prepared, run_id, {}, {1: result_of}, owner=None)
            staged = timed(runs.turn_prepared, run_id, {}, {1: result_of}, owner=None,
                           stages={1: CallStage("permission")})
            added["turn_prepared"].append(staged - plain)
            plain = timed(runs.paused_call_finished, run_id, 0, result_of, owner=None)
            staged = timed(runs.paused_call_finished, run_id, 0, result_of, owner=None, stages=stages[0])
            added["paused_call_finished"].append(staged - plain)
        [(added["finished"],)] = rows("SELECT finished FROM paused_turns WHERE run_id = %s", run_id)
        for _ in range(200):
            plain = timed(store.append_turn, run_id, message, False, sink, EventType.MODEL_CALLED, {"turn": 1})
            staged = timed(store.append_turn, run_id, message, False, sink, EventType.MODEL_CALLED,
                           {"turn": 1}, answer=answer)
            added["append_turn"].append(staged - plain)
            plain = timed(store.append, run_id, tool_message)
            staged = timed(store.append, run_id, tool_message, stages=stages)
            added["append"].append(staged - plain)
        return added

    added = await asyncio.to_thread(measure)  # a store's calls run on a worker thread (FR-20)
    finished = added.pop("finished")
    # The staged writes stored their stages: the last write of each position was a staged one.
    assert (finished["0"]["stage"], finished["1"]["stage"]) == ("ran", "permission"), finished
    assert finished["0"]["call_hash"] == hashed(call) and finished["1"]["call_hash"] is None, finished
    medians = {write: statistics.median(times) for write, times in added.items()}
    for write, median in medians.items():
        print(f"NFR-65: {write} median added time {median:.2f} ms over {len(added[write])} calls")
    assert all(len(times) == 200 for times in added.values()), added
    assert all(median < 10.0 for median in medians.values()), medians


# =================================================================================================
# The hashes themselves
# =================================================================================================


def test_canonical_json_sorts_keys_takes_enums_as_values_and_refuses_what_it_cannot_hold():
    assert canonical({"b": 1, "a": Role.TOOL}) == '{"a":"tool","b":1}'
    assert canonical({"x": float("nan")}) is None and canonical({"x": object()}) is None
    request = ModelRequest(messages=(Message(role=Role.USER, content="hi"),), metadata={"a": 1},
                           provider_state={"b": 2})
    same = ModelRequest(messages=(Message(role=Role.USER, content="hi"),))
    assert request_hash(request) == request_hash(same), "provider_state and metadata are excluded"
    assert request_hash(ModelRequest(messages=same.messages, strict_output=True)) != request_hash(same)
    assert request_hash(ModelRequest(messages=same.messages, model_settings={"x": float("nan")})) is None
    with_result = ModelRequest(messages=(Message(role=Role.TOOL, tool_results=(ToolResult(
        tool_call_id="c", content="r", provenance=ContentProvenance.executor_error("A")),)),))
    relabelled = ModelRequest(messages=(Message(role=Role.TOOL, tool_results=(ToolResult(
        tool_call_id="c", content="r", provenance=ContentProvenance.executor_error("B")),)),))
    assert request_hash(with_result) == request_hash(relabelled), "provenance is excluded"
    assert call_hash(None) is None
    assert call_hash(CALL) != call_hash(ToolCall(id="k", name="t", arguments={"x": "1"}, arguments_error="bad"))


def test_a_stage_read_back_keeps_its_hash():
    assert CallStage("ran", None, "abc").hashed() == "abc"
    assert CallStage("ran", CALL).hashed() == call_hash(CALL)
    assert _CallState().stage == "resolve"
    assert {OutcomeUnknown, ToolCancelled, WorkspaceLost} <= set(
        __import__("agentsdk.executor", fromlist=["_STAGE_OF_ERROR"])._STAGE_OF_ERROR)
    assert isinstance(Failed, type)


def test_a_value_that_refers_to_itself_or_nests_too_deep_has_no_hash():
    """M63 r1 N2: a RecursionError is no hash, never a failed call or write."""
    looped = {}
    looped["self"] = looped
    deep = []
    for _ in range(100_000):
        deep = [deep]
    for value in (looped, deep):
        assert canonical(value) is None
        # A ToolCall cannot hold such arguments (they become its arguments_error), so the value
        # reaches call_hash the one way it can: as the normalised form of the arguments.
        assert call_hash(CALL, lambda arguments, v=value: [{"v": v}]) is None
        assert request_hash(ModelRequest(messages=(Message(role=Role.USER, content="hi"),),
                                         model_settings={"v": value})) is None


# =================================================================================================
# Review round 1: what is recorded is what was there before anything changed it
# =================================================================================================


ORIGINAL = {"x": "1", "items": [3, 1, 2], "opts": {}}


def sorter(**arguments):
    """A tool that changes its nested arguments in place."""
    arguments["items"].sort()
    arguments["opts"]["seen"] = True
    return "sorted"


async def test_the_call_hashed_is_the_call_before_its_tool_changed_it_in_place():
    """M63 r1 F1: on a plain call, an approved one and a resumed one."""
    expected = call_hash(ToolCall(id="k", name="t", arguments=copy.deepcopy(ORIGINAL)))
    call = ToolCall(id="k", name="t", arguments=copy.deepcopy(ORIGINAL))
    done = await executor(tool(fn=sorter)).execute(call)
    assert isinstance(done, Completed) and call.arguments["items"] == [1, 2, 3], "the tool changed it"
    assert done.call.arguments == ORIGINAL and call_hash(done.call) == expected, done.call

    run = executor(tool(fn=sorter, approval_policy=ApprovalPolicy.REQUIRE_APPROVAL))
    asked = await run.prepare(ToolCall(id="k", name="t", arguments=copy.deepcopy(ORIGINAL)))
    assert isinstance(asked, ApprovalRequired)
    done = await run.run_prepared(asked.prepared)
    assert asked.prepared.tool_call.arguments["items"] == [1, 2, 3], "the tool changed the approved copy"
    assert isinstance(done, Completed) and call_hash(done.call) == expected, done.call

    resumed = await run.resumed(ToolCall(id="k", name="t", arguments=copy.deepcopy(ORIGINAL)))
    done = await run.run_prepared(resumed)
    assert resumed.tool_call.arguments["items"] == [1, 2, 3], "the tool changed the resumed call"
    assert isinstance(done, Completed) and call_hash(done.call) == expected, done.call


async def test_arguments_the_tools_signature_cannot_take_never_enter_it_and_are_ready():
    """M63 r1 N1: the tool's code was never entered, so its result is `ready`, not `ran`. A wrapper is
    judged by its own signature, so a call Python would accept still runs."""
    entered = []

    def only_y(y):
        entered.append("only_y")
        return "ran"

    failed = await executor(tool(fn=only_y)).execute(CALL)
    assert isinstance(failed, Failed) and isinstance(failed.error, ToolExecutionError), failed
    assert (failed.stage, entered) == ("ready", []), (failed.stage, entered)
    assert failed.result.is_error and call_hash(failed.call) == call_hash(CALL)

    @functools.wraps(only_y)
    def wrapper(**kwargs):
        entered.append("wrapper")
        return "wrapped"

    done = await executor(tool(fn=wrapper)).execute(CALL)
    assert isinstance(done, Completed) and (done.stage, entered) == ("ran", ["wrapper"]), (done, entered)


def answered(response):
    return AgentLoop._answer(ModelRequest(messages=(Message(role=Role.USER, content="go"),)), response,
                             {"stop_reason": "tool_calls", "usage": {"prompt_tokens": 1}, "cost_usd": None}, "turn", 1)


def test_the_answer_is_a_copy_an_after_model_hook_cannot_change_in_place():
    """M63 r1 F2."""
    call = ToolCall(id="c", name="t", arguments={"items": [3, 1]})
    response = ModelResponse(message=Message(role=Role.ASSISTANT, tool_calls=(call,)),
                             stop_reason=StopReason.TOOL_CALLS, structured_output={"a": [1]})
    answer = answered(response)
    call.arguments["items"].sort()
    response.structured_output["a"].append(2)
    assert answer.message.tool_calls[0].arguments == {"items": [3, 1]}, answer.message
    assert answer.structured_output == {"a": [1]}, answer.structured_output


@pytest.mark.parametrize("output", [{"x": float("nan")}, {"x": "a" + chr(0)}, {"x": object()}])
def test_a_structured_output_with_no_storable_form_is_recorded_as_null(output):
    """M63 r1 F3: recorded as null, never a failed write."""
    response = ModelResponse(message=Message(role=Role.ASSISTANT, content="ok"), stop_reason=StopReason.END_TURN,
                             structured_output=output)
    assert answered(response).structured_output is None
    kept = ModelResponse(message=Message(role=Role.ASSISTANT, content="ok"), stop_reason=StopReason.END_TURN,
                         structured_output={"x": 1})
    assert answered(kept).structured_output == {"x": 1}


@needs_db
async def test_an_unstorable_structured_output_is_written_as_null():
    """M63 r1 F3, on Postgres: the answer's row is written, its structured output null."""
    async with runner_for([], Recording()) as r:
        result = await r.run(spec(), "go", config())
    store = PostgresSessionStore(DSN, RunScope(run_id=result.run_id, tenant_id=TENANT, project_id=PROJECT))
    sink = PostgresEventStore(DSN, TENANT, PROJECT, result.run_id)
    for turn, output in ((7, {"x": "a" + chr(0)}), (8, {"x": [1, 2]})):
        response = ModelResponse(message=Message(role=Role.ASSISTANT, content="ok"), stop_reason=StopReason.END_TURN,
                                 structured_output=output)
        await asyncio.to_thread(store.append_answer, result.run_id, sink, {"turn": turn}, answered(response))
    late = {a["turn"]: a for a in answers(result.run_id) if a["event_seq"] is not None and a["turn"] == 1}
    stored = [a["structured_output"] for a in answers(result.run_id)][-2:]
    assert stored == [None, {"x": [1, 2]}], stored
    assert late, "the run's own answer is there"


# =================================================================================================
# Review round 1 F5: every kind of run records its answers and stages on Postgres
# =================================================================================================


def recorded_fully(run_id):
    """Each ModelCalled answered; every stored result carries a stage FR-211 names."""
    every_call_answered(run_id)
    found = results(run_id)
    assert all(x.get("stage") in STAGES for x in found), found
    return found


class RefusesNamed(RuntimeHook):
    def __init__(self, name):
        self.name = name

    def before_tool(self, tool_call):
        if tool_call.name == self.name:
            return HookOutcome(action=HookAction.REJECT, reason="not this one")
        return HookOutcome()


@needs_db
async def test_calls_refused_at_the_permission_check_and_by_a_hook_and_one_whose_check_failed():
    ran = []

    def broken(arguments):
        raise ValueError("cannot tell")

    checked = Tool(spec=ToolSpec(name="d", description="d", input_schema=SCHEMA), fn=lambda **a: "d ran",
                   needs_approval=broken)
    tools = [plain("a", ran), plain("b", ran), plain("c", ran), checked]
    script = Script([("a", "c0"), ("b", "c1"), ("c", "c2"), ("d", "c3", {"x": "4"})])
    async with runner_for(tools, script, hook=RefusesNamed("c")) as r:
        result = await r.run(spec("a", "c", "d"), "go", config())  # b is not in the profile
    assert result.status is RunStatus.COMPLETED, result.error
    found = recorded_fully(result.run_id)
    assert [x["stage"] for x in found] == ["ran", "permission", "hook", "approval"], found
    assert [x["call_hash"] is None for x in found] == [False, True, True, False], found
    assert found[3]["call_hash"] == hashed(ToolCall(id="c3", name="d", arguments={"x": "4"}))


@needs_db
async def test_a_call_refused_by_a_standing_decision():
    ran = []
    tools = [plain("a", ran, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    async with runner_for(tools, Script([("a", "c1", {"x": "1"}), ("a", "c2", {"x": "2"})])) as r:
        handle = await r.start(spec("a"), "go", config())
        views = await wait_pending(r, handle.run_id)
        first = next(v for v in views if v.interruption.tool_call_id == "c1")
        await handle.reject(first.interruption.interruption_id, principal=APPROVER, sticky=True)
        result = await handle.result()
        every = {v.interruption.tool_call_id: v for v in await r.interruptions(
            TENANT, PROJECT, run_id=handle.run_id, pending_only=False)}
    assert result.status is RunStatus.COMPLETED, result.error
    assert every["c2"].decision.source == "standing", "the sibling was decided by the standing decision"
    found = recorded_fully(handle.run_id)
    assert [x["stage"] for x in found] == ["approval", "approval"] and ran == [], (found, ran)
    assert found[1]["call_hash"] == hashed(ToolCall(id="c2", name="a", arguments={"x": "2"}))


@needs_db
async def test_a_cancelled_run():
    ran, gate = [], Gate()
    async with runner_for([plain("free", ran), gate.tool], Script([("free", "f"), ("hold", "h")])) as r:
        handle = await r.start(spec("free", "hold"), "go", config())
        assert await asyncio.to_thread(gate.entered.wait, 30), "the held call never began"
        handle.cancel("stopped by the test")
        result = await handle.result()
    assert result.status is RunStatus.CANCELLED, result.status
    assert [x["stage"] for x in recorded_fully(handle.run_id)] == ["ran", "cancelled"]


class FailsSecond(Script):
    async def send(self, request):
        if self.sent == 1:
            self.sent += 1
            raise ModelError("the provider is down")
        return await super().send(request)


@needs_db
async def test_a_model_error_and_a_budget_stop():
    ran = []
    async with runner_for([plain("a", ran)], FailsSecond([("a", "c0")])) as r:
        failed = await r.run(spec("a"), "go", config())
    assert failed.status is RunStatus.FAILED, failed.status
    assert len(recorded_fully(failed.run_id)) == 1 and len(answers(failed.run_id)) == 1

    turns = [[("a", f"c{i}")] for i in range(5)]
    async with runner_for([plain("a", ran)], Script(*turns)) as r:
        stopped = await r.run(spec("a"), "go", config(budget=BudgetPolicy(run_ceiling_usd=Decimal("0.002"))))
    assert stopped.status is RunStatus.FAILED and stopped.error == "budget_exceeded", stopped.error
    assert answers(stopped.run_id) and recorded_fully(stopped.run_id)


@needs_db
async def test_a_delegating_run_and_its_child(monkeypatch):
    from tests import test_delegation

    monkeypatch.setattr(test_delegation, "tenancy", lambda: TENANT)  # removed by this file's fixture
    child_turns = [[["run_command", {"argv": ["cat", "data/a.txt"]}]]]
    result, got, _, _, _ = await test_delegation.run_parent(
        "postgres", [[test_delegation.delegate(child_turns, ["data/a.txt"])]])
    assert result.status is RunStatus.COMPLETED, result.error
    child = json.loads(got["t0-0"].content)["run_id"]
    for run_id in (result.run_id, child):
        assert [x["stage"] for x in recorded_fully(run_id)] == ["ran"], run_id


@needs_db
async def test_a_lost_workspaces_turn_is_written_with_its_stages():
    from agentsdk.workspace import FakeProvider
    from tests.test_crash_recovery import _put
    from tests.test_crash_recovery import agent as crash_agent

    gate = Gate()
    turns = [("run_command", "w", {"argv": ["put"]})], [("hold", "h")]
    first = runner_for([gate.tool], Script(*turns), workspace_provider=FakeProvider(commands={"put": _put}))
    handle = await first.start(crash_agent("hold", workspace=True), "go", config())
    assert await asyncio.to_thread(gate.entered.wait, 30), "the held call never began"
    await kill(first, handle)
    second = runner_for([gate.tool], Script(*turns), workspace_provider=FakeProvider(commands={"put": _put}))
    async with second:
        result = await (await second.resume(handle.run_id, crash_agent("hold", workspace=True), config())).result()
    await first.aclose()
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert ("lost",) in rows("SELECT removed_reason FROM workspaces WHERE run_id = %s", handle.run_id)
    assert [x["stage"] for x in recorded_fully(handle.run_id)] == ["ran", "unknown"]


@needs_db
async def test_an_answer_naming_no_model_called_is_counted_as_a_skip():
    """M63 r1 N3: an answer whose event_seq names another kind of event is skipped, and counted."""
    async with runner_for([], Recording()) as r:
        result = await r.run(spec(), "go", config())
        before = (await r.reconstruct(result.run_id, TENANT, PROJECT)).check()
        [(other,)] = rows("SELECT min(sequence_no) FROM run_events WHERE run_id = %s AND event_type <> 'ModelCalled'",
                          result.run_id)
        columns = ("run_id, tenant_id, project_id, ordinal, event_seq, message_seq, turn, purpose, request_hash,"
                   " stop_reason, usage, cost_usd, message, structured_output")
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute(f"INSERT INTO model_answers ({columns}) SELECT run_id, tenant_id, project_id, ordinal + 1,"
                         " %s, NULL, turn, purpose, request_hash, stop_reason, usage, cost_usd, message,"
                         " structured_output FROM model_answers WHERE run_id = %s AND ordinal = 1",
                         (other, result.run_id))
        after = (await r.reconstruct(result.run_id, TENANT, PROJECT)).check()
    assert "skip:answer with no event" not in before.exempted, before
    assert after.exempted.get("skip:answer with no event") == 1, after
