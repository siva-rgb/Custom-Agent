"""M59 gate: idempotency keys (FR-203, AC-117, NFR-60).

Every tool call a run's loop drives has a key, a `str`, made from the run's id, its assistant
message's number (its sequence_no on Postgres, its 1-based place in the history in memory) and the
call's position, under a fixed namespace. It reaches the tool's `ToolScope`, the call's `ToolCalled`
and an MCP server's request metadata; a resume re-supplying a tool whose `idempotent` changed is
refused. The witness for each key is the formula recomputed here from the stored rows, never the
SDK's own report of it.

The persisted half needs DATABASE_URL and fails rather than skips without it; every row written is
removed.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

from agentsdk import AgentSpec, Persistence, RunConfig, Runner
from agentsdk.config import normalise_database_url
from agentsdk.errors import RunNotResumable
from agentsdk.events import EventType
from agentsdk.executor import ToolExecutor, idempotency_key
from agentsdk.mcp import StdioServer
from agentsdk.permissions import AllowlistPermissionChecker
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.postgres import RunScope
from agentsdk.scope import ToolScope
from agentsdk.tools import ApprovalPolicy, Tool, ToolRegistry, ToolSpec

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT = "SYN-m59k", "p-m59k"
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
FIXTURE = REPO / "tests" / "fixtures" / "mcp_servers.py"
PYTHON = sys._base_executable
PACKAGES = {"FIXTURE_SITE": [p for p in __import__("site").getsitepackages() if p.endswith("site-packages")][0]}
# FR-203's namespace, written out here rather than imported, so a changed one fails this file.
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "agentsdk:idempotency-key:v1")


def expected(run_id, number, position):
    return str(uuid.uuid5(NAMESPACE, f"{run_id}/{number}/{position}"))


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if DSN:
        with psycopg.connect(DSN, autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = %s", (TENANT,))]
            conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                         " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
            conn.execute("DELETE FROM interruptions WHERE run_id = ANY(%s)", (ids,))
            for table in ("mcp_tool_acceptances", "mcp_tool_versions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (TENANT,))
            for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (ids,))


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


class Script:
    """Turn i makes the calls `turns[i]`, each (tool, call id); then answers."""

    def __init__(self, *turns):
        self.turns = list(turns)

    async def send(self, request):
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn < len(self.turns):
            return respond(calls=[ToolCall(id=cid, name=name, arguments={}) for name, cid in self.turns[turn]])
        return respond("done")


def seeing(name, seen, policy=ApprovalPolicy.AUTO, idempotent=False):
    """A tool that records the call id and key its scope carries."""
    async def fn(*, scope: ToolScope) -> str:
        seen.append((scope.tool_call_id, scope.idempotency_key))
        return f"{name} ran"
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, approval_policy=policy,
                              concurrency_safe=True, idempotent=idempotent), fn=fn)


def agent(*profile):
    return AgentSpec(id="agent", instructions="act", preferred_model="m:x", tool_profile=tuple(profile))


def runner_for(store, tools, model, **kwargs):
    return Runner({"m": model}, tools=tools, **kwargs,
                  persistence=Persistence.postgres(DSN, create_schema=False) if store == "postgres" else None)


def numbers(run_id):
    """Each assistant message with calls, by its sequence_no, from the store itself."""
    with psycopg.connect(DSN) as conn:
        return [r[0] for r in conn.execute("SELECT sequence_no FROM messages WHERE run_id = %s AND role = 'assistant'"
                                           " AND tool_calls IS NOT NULL ORDER BY sequence_no", (run_id,))]


@pytest.mark.parametrize("store", ["memory", "postgres"])
async def test_every_call_has_the_key_its_formula_gives_in_its_scope_and_its_tool_called(store):
    seen = []
    model = Script([("see", "a"), ("see", "b")], [("see", "c")])
    runner = runner_for(store, [seeing("see", seen)], model)
    async with runner:
        result = await runner.run(agent("see"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    # The numbers: on Postgres each assistant message's sequence_no as stored; in memory its 1-based
    # place in the history -- task 1, first answer 2, its results 3, second answer 4.
    first, second = numbers(result.run_id) if store == "postgres" else (2, 4)
    want = {"a": expected(result.run_id, first, 0), "b": expected(result.run_id, first, 1),
            "c": expected(result.run_id, second, 0)}
    assert dict(seen) == want, seen
    assert len(set(want.values())) == 3 and all(isinstance(k, str) for k in want.values())
    called = {e.payload["tool_call_id"]: e.payload.get("idempotency_key") for e in result.events
              if e.event_type is EventType.TOOL_CALLED}
    assert called == want, called
    # The SDK's own function agrees with the formula written out above.
    assert idempotency_key(result.run_id, first, 1) == want["b"]


async def test_a_call_that_fails_before_step_6_still_carries_its_key():
    """Refused at step 1 (no such tool), its ToolCalled carries the key its position gives."""
    model = Script([("missing", "m")])
    runner = runner_for("memory", [], model)
    async with runner:
        result = await runner.run(agent("missing"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    [called] = [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED]
    assert called["is_error"] and called["idempotency_key"] == expected(result.run_id, 2, 0), called


async def test_a_tool_executor_driven_without_the_loop_carries_no_key():
    seen, emitted = [], []
    registry = ToolRegistry()
    registry.register(seeing("see", seen))
    scope = ToolScope(run_id=str(uuid.uuid4()), tenant_id=TENANT, project_id=PROJECT)
    executor = ToolExecutor(registry, AllowlistPermissionChecker({"see"}),
                            emit=lambda kind, payload: emitted.append(payload), scope=scope)
    await executor.execute(ToolCall(id="x", name="see", arguments={}))
    assert seen == [("x", None)], seen
    assert emitted and "idempotency_key" not in emitted[0], emitted


class NoPositions:
    """A custom SessionStore whose append returns nothing: its calls carry no key (FR-203)."""

    def __init__(self):
        self.messages = {}

    def append(self, run_id, message):
        self.messages.setdefault(run_id, []).append(message)

    def history(self, run_id):
        return list(self.messages.get(run_id, []))


async def test_under_a_session_store_that_returns_no_position_a_call_carries_no_key():
    seen = []
    runner = runner_for("memory", [seeing("see", seen)], Script([("see", "a")]), session_store=NoPositions())
    async with runner:
        result = await runner.run(agent("see"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    assert seen == [("a", None)], seen
    called = [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED]
    assert called and "idempotency_key" not in called[0], called


async def test_a_resumed_turn_keeps_its_calls_keys():
    """A run paused on an approval and resumed by another Runner: the approved call's key is the one
    its position and its paused assistant message's stored sequence_no give, before and after."""
    seen = []
    tools = [seeing("free", seen), seeing("ask", seen, policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    model = Script([("free", "f"), ("ask", "q")])
    first = runner_for("postgres", tools, model, lease_seconds=5)
    handle = await first.start(agent("free", "ask"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    deadline = asyncio.get_running_loop().time() + 60
    while not await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True):
        assert asyncio.get_running_loop().time() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    await first.aclose()  # FR-193: detached, its lease lapses
    with pytest.raises(Exception):
        await handle.result()
    second = runner_for("postgres", tools, model, lease_seconds=5)
    async with second:
        while True:
            try:
                resumed = await second.resume(handle.run_id, agent("free", "ask"),
                                              RunConfig(tenant_id=TENANT, project_id=PROJECT))
                break
            except RunNotResumable as exc:
                assert exc.reason == "live lease" and asyncio.get_running_loop().time() < deadline, exc.reason
                await asyncio.sleep(0.25)
        [view] = await second.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)
        from agentsdk.identity import PrincipalContext

        await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True,
                            principal=PrincipalContext(agent_principal="ui", user_principal="alice"))
        await resumed.result()
    [number] = numbers(handle.run_id)
    assert dict(seen) == {"f": expected(handle.run_id, number, 0), "q": expected(handle.run_id, number, 1)}, seen


@pytest.mark.parametrize("free", ["free", "my__free"])
async def test_a_resume_with_a_tool_whose_idempotent_changed_is_refused(free):
    """M59 review N2: a registered tool whose name holds `__` is compared too -- it is told from an MCP
    tool by its recorded `mcp`, not by its name."""
    tools = [seeing(free, []), seeing("ask", [], policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    model = Script([("ask", "q")])
    first = runner_for("postgres", tools, model, lease_seconds=5)
    handle = await first.start(agent(free, "ask"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    deadline = asyncio.get_running_loop().time() + 60
    while not await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True):
        assert asyncio.get_running_loop().time() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    await first.aclose()
    with pytest.raises(Exception):
        await handle.result()
    changed = [seeing(free, [], idempotent=True), seeing("ask", [], policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    second = runner_for("postgres", changed, model, lease_seconds=5)
    async with second:
        while True:  # its lease lapses first: "live lease" is checked before the comparison
            with pytest.raises(RunNotResumable) as refused:
                await second.resume(handle.run_id, agent(free, "ask"), RunConfig(tenant_id=TENANT, project_id=PROJECT))
            if refused.value.reason != "live lease":
                break
            assert asyncio.get_running_loop().time() < deadline, "the lease never lapsed"
            await asyncio.sleep(0.25)
    assert refused.value.reason == "mismatch: tools_sent", refused.value.reason
    with psycopg.connect(DSN) as conn:
        [entries] = conn.execute("SELECT tools_sent FROM execution_manifests WHERE run_id = %s",
                                 (handle.run_id,)).fetchone()
    assert {e["name"]: (e["idempotent"], e["mcp"]) for e in entries} == {free: (False, False), "ask": (False, False)}, entries


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_an_mcp_server_receives_the_calls_key_in_its_request_metadata(monkeypatch):
    # FR-127: no MCP tool is usable until accepted; as test_mcp_client does, every listed version
    # reads as accepted here, through the one function every catalog read goes through.
    import agentsdk.mcp as mcp

    monkeypatch.setattr(mcp, "_read_catalog", lambda store, tenant_id, project_id, alias, versions, pending, accept:
                        (set(pending.values()), {}))
    server = StdioServer(alias="meta", command=PYTHON, args=(str(FIXTURE), "meta"), approval="never",
                         connect_timeout=120, env=PACKAGES)
    model = Script([("meta__key", "k")])
    runner = Runner({"m": model}, mcp_servers=[server])
    async with runner:
        result = await runner.run(agent("meta__*"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    sessions = runner._sessions_for(RunScope(run_id=result.run_id, tenant_id=TENANT, project_id=PROJECT))
    [tool] = [m for m in await asyncio.to_thread(sessions.history, result.run_id) if m.role is Role.TOOL]
    # The server's own answer is the witness: the key it found in the request it received.
    want = expected(result.run_id, 2, 0)
    assert want in tool.tool_results[0].content and not tool.tool_results[0].is_error, tool.tool_results


# --- a paused turn whose MCP call was started (FR-203's resume rules) ---------------------------------


def accept_every_mcp_tool(monkeypatch):
    import agentsdk.mcp as mcp

    monkeypatch.setattr(mcp, "_read_catalog", lambda store, tenant_id, project_id, alias, versions, pending, accept:
                        (set(pending.values()), {}))


def meta_server(trusted=False, site=None, resources_as_tool=False):
    env = dict(PACKAGES) if site is None else {"FIXTURE_SITE": site}
    return StdioServer(alias="meta", command=PYTHON, args=(str(FIXTURE), "meta"), approval="never",
                       connect_timeout=120, env=env, trusted=trusted, resources_as_tool=resources_as_tool)


async def paused_with_a_started_mcp_call(server, recorded_idempotent=None):
    """A run's turn calls meta__key (runs, finishes) then ask (pauses); the store is then made to
    say meta__key was started and never finished, as a process killed mid-call leaves it, and the
    run is detached. With `recorded_idempotent`, its manifest records that for meta__key."""
    tools = [seeing("ask", [], policy=ApprovalPolicy.REQUIRE_APPROVAL)]
    model = Script([("meta__key", "k"), ("ask", "q")])
    first = Runner({"m": model}, tools=tools, mcp_servers=[server], lease_seconds=5,
                   persistence=Persistence.postgres(DSN, create_schema=False))
    handle = await first.start(agent("ask", "meta__*"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    deadline = asyncio.get_running_loop().time() + 90
    while not await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True):
        assert asyncio.get_running_loop().time() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    await first.aclose()
    with pytest.raises(Exception):
        await handle.result()
    with psycopg.connect(DSN, autocommit=True) as conn:
        [(finished,)] = conn.execute("SELECT finished FROM paused_turns WHERE run_id = %s", (handle.run_id,)).fetchall()
        assert "0" in finished, finished  # meta__key ran and finished before the pause
        conn.execute("UPDATE paused_turns SET started = '[0]'::jsonb, finished = finished - '0',"
                     " prepared = prepared || jsonb_build_object('0', jsonb_build_object('call',"
                     " jsonb_build_object('id', 'k', 'name', 'meta__key', 'arguments', '{}'::jsonb),"
                     " 'interruption_id', NULL)) WHERE run_id = %s", (handle.run_id,))
        if recorded_idempotent is not None:
            conn.execute("UPDATE execution_manifests SET tools_sent = (SELECT jsonb_agg(CASE WHEN e->>'name' ="
                         " 'meta__key' THEN jsonb_set(e, '{idempotent}', to_jsonb(%s::boolean)) ELSE e END)"
                         " FROM jsonb_array_elements(tools_sent) e) WHERE run_id = %s",
                         (recorded_idempotent, handle.run_id))
    return handle.run_id, tools, model


async def resumed_result(run_id, tools, model, server):
    from agentsdk.identity import PrincipalContext

    second = Runner({"m": model}, tools=tools, mcp_servers=[server], lease_seconds=5,
                    persistence=Persistence.postgres(DSN, create_schema=False))
    deadline = asyncio.get_running_loop().time() + 90
    async with second:
        while True:
            try:
                resumed = await second.resume(run_id, agent("ask", "meta__*"),
                                              RunConfig(tenant_id=TENANT, project_id=PROJECT))
                break
            except RunNotResumable as exc:
                assert exc.reason == "live lease" and asyncio.get_running_loop().time() < deadline, exc.reason
                await asyncio.sleep(0.25)
        for view in await second.interruptions(TENANT, PROJECT, run_id=run_id, pending_only=True):
            await second.decide(TENANT, PROJECT, view.interruption.interruption_id, approve=True,
                                principal=PrincipalContext(agent_principal="ui", user_principal="alice"))
        return await resumed.result()


def calls_of(result, call_id):
    return [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED
            and e.payload["tool_call_id"] == call_id]


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_a_started_mcp_call_whose_server_is_gone_on_resume_is_outcome_unknown_once(monkeypatch):
    accept_every_mcp_tool(monkeypatch)
    run_id, tools, model = await paused_with_a_started_mcp_call(meta_server())
    # The same server config, its one env value a directory with no mcp in it: it never comes up, so
    # its tool is not connected. Names, not values, are recorded, so the resume is not refused for it.
    result = await resumed_result(run_id, tools, model, meta_server(site=str(REPO / "tests")))
    called = calls_of(result, "k")
    assert len(called) == 1 and called[0]["error_type"] == "OutcomeUnknown", called
    assert called[0]["idempotency_key"] == expected(run_id, numbers(run_id)[0], 0), called
    unknown = [e.payload["tool_call_id"] for e in result.events if e.event_type is EventType.TOOL_OUTCOME_UNKNOWN]
    assert unknown == ["k"], unknown


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_a_started_mcp_call_whose_idempotent_changed_is_not_run_again(monkeypatch):
    """The connected tool is idempotent (a trusted server reads its annotation) and would run again;
    its manifest recorded it not idempotent, so the started call is OutcomeUnknown instead."""
    accept_every_mcp_tool(monkeypatch)
    run_id, tools, model = await paused_with_a_started_mcp_call(meta_server(trusted=True), recorded_idempotent=False)
    result = await resumed_result(run_id, tools, model, meta_server(trusted=True))
    called = calls_of(result, "k")
    assert len(called) == 1 and called[0]["error_type"] == "OutcomeUnknown", called


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_a_started_idempotent_mcp_call_recorded_so_runs_again_with_its_key(monkeypatch):
    """The control: recorded idempotent as the connected tool is, the started call runs again, and the
    server receives the key it had."""
    accept_every_mcp_tool(monkeypatch)
    run_id, tools, model = await paused_with_a_started_mcp_call(meta_server(trusted=True), recorded_idempotent=True)
    result = await resumed_result(run_id, tools, model, meta_server(trusted=True))
    called = calls_of(result, "k")
    assert len(called) == 1 and not called[0]["is_error"], called
    with psycopg.connect(DSN) as conn:
        [(results,)] = conn.execute("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'",
                                    (run_id,)).fetchall()
    assert expected(run_id, numbers(run_id)[0], 0) in results[0]["content"], results


async def test_a_manifest_written_before_m59_is_compared_as_before():
    """Its tools_sent entries have no idempotent and no mcp: the resume compares names and hashes only,
    its MCP tools told by their names on both sides (M59 review N1: a registered `my__tool` was kept on
    the fresh side, by its `mcp`, and dropped on the stored side, by its name, so the resume was refused)."""
    tools = [seeing("ask", [], policy=ApprovalPolicy.REQUIRE_APPROVAL), seeing("my__tool", [])]
    model = Script([("ask", "q")])
    first = runner_for("postgres", tools, model, lease_seconds=5)
    handle = await first.start(agent("ask", "my__tool"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    deadline = asyncio.get_running_loop().time() + 60
    while not await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True):
        assert asyncio.get_running_loop().time() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    await first.aclose()
    with pytest.raises(Exception):
        await handle.result()
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE execution_manifests SET tools_sent = (SELECT jsonb_agg(e - 'idempotent' - 'mcp')"
                     " FROM jsonb_array_elements(tools_sent) e) WHERE run_id = %s", (handle.run_id,))
        [(entries,)] = conn.execute("SELECT tools_sent FROM execution_manifests WHERE run_id = %s",
                                    (handle.run_id,)).fetchall()
    assert entries and all("idempotent" not in e and "mcp" not in e for e in entries), entries
    second = runner_for("postgres", tools, model, lease_seconds=5)
    async with second:
        while True:
            try:
                resumed = await second.resume(handle.run_id, agent("ask", "my__tool"),
                                              RunConfig(tenant_id=TENANT, project_id=PROJECT))
                break
            except RunNotResumable as exc:
                assert exc.reason == "live lease" and asyncio.get_running_loop().time() < deadline, exc.reason
                await asyncio.sleep(0.25)
        resumed.cancel("done")
        await resumed.result()


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_an_mcp_resource_read_sends_the_calls_key_in_its_request_metadata(monkeypatch):
    """M59 review N4: the read tool's read_resource request carries the key too; the server's resource
    answers with what its request held."""
    accept_every_mcp_tool(monkeypatch)

    class Read:
        async def send(self, request):
            if any(m.role is Role.TOOL for m in request.messages):
                return respond("done")
            return respond(calls=[ToolCall(id="r", name="meta__read_resource", arguments={"uri": "meta://key/x"})])

    runner = Runner({"m": Read()}, mcp_servers=[meta_server(resources_as_tool=True)])
    async with runner:
        result = await runner.run(agent("meta__*"), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    sessions = runner._sessions_for(RunScope(run_id=result.run_id, tenant_id=TENANT, project_id=PROJECT))
    [tool] = [m for m in await asyncio.to_thread(sessions.history, result.run_id) if m.role is Role.TOOL]
    assert not tool.tool_results[0].is_error, tool.tool_results
    assert expected(result.run_id, 2, 0) in tool.tool_results[0].content, tool.tool_results


@pytest.mark.skipif(sys.platform != "win32", reason="NFR-39 is measured on Windows (D11)")
async def test_a_started_mcp_call_blocked_on_resume_is_outcome_unknown_once(monkeypatch):
    """M59 review N5: F1's other branch -- the tool is connected but the catalog blocks it (changed
    since it was offered): one OutcomeUnknown, not ToolBlocked and then OutcomeUnknown."""
    from agentsdk.mcp import RunTools

    accept_every_mcp_tool(monkeypatch)
    run_id, tools, model = await paused_with_a_started_mcp_call(meta_server())
    asked = []

    async def blocked(self, name):
        asked.append(name)
        return f"{name} changed since it was offered" if name == "meta__key" else None
    monkeypatch.setattr(RunTools, "blocked", blocked)
    result = await resumed_result(run_id, tools, model, meta_server())
    assert "meta__key" in asked, asked  # the patch fired for the started call
    called = calls_of(result, "k")
    assert len(called) == 1 and called[0]["error_type"] == "OutcomeUnknown", called
    unknown = [e.payload["tool_call_id"] for e in result.events if e.event_type is EventType.TOOL_OUTCOME_UNKNOWN]
    assert unknown == ["k"], unknown
