"""FR-212, FR-213, NFR-66, NFR-67 (M64, M65): a recorded run re-run in memory -- its model side and
its tool side.

M65: each call goes through steps 1 to 5 as live and is compared with its stored stage, its call hash
and its recorded decision. Calls refused at steps 1 to 3 or by a hook, approvals approved and
rejected, a standing decision, a failed approval check and a run cancelled before a call needing
approval was prepared re-run with no divergence, never waiting for a decision; a changed permission
or hook diverges at the call's `stage`, a hook changing a call's arguments at its `call` hash, and a
tool that needs approval where the record has no decision, or no longer needs it, at its `approval`.

A run whose calls all ran is re-run with the run's own spec and config and ends as recorded, with no
divergence; each change -- the instructions, a tool's schema, the `before_model` and `after_model`
hooks, the budget lowered and raised -- diverges at the turn and subject it first reaches. Every model
answer and tool result is served from the record: no model, tool or workspace provider is called, no
store is asked for anything but the read, and every table's row count is unchanged. Refusals are made
before anything runs, and another tenancy's run is not found, its id named nowhere.

Runs are written in this file's own tenancies (`SYN-m64r`, `SYN-m64o`, used by nothing else), which the
fixture removes afterwards.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner
from agentsdk.budget import BudgetPolicy
from agentsdk.config import normalise_database_url
from agentsdk.errors import ModelError, RunNotFound, RunNotReplayable, WorkspaceUnavailable
from agentsdk.events import EventType
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook
from agentsdk.model import ModelResponse, StopReason
from agentsdk.permissions import AllowlistPermissionChecker
from agentsdk.postgres import PostgresRunStore
from agentsdk.primitives import Message, Role
from agentsdk.rerun import refusal
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec
from agentsdk.workspace import FakeProvider, WorkspaceSpec
from tests.test_crash_recovery import IMAGE, REGISTRY, SCHEMA, Script, plain

DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
TENANT, PROJECT, OTHER = "SYN-m64r", "p-m64r", "SYN-m64o"
needs_db = pytest.mark.skipif(not DSN, reason="needs Postgres")
CALL_USD = Decimal("0.0015")  # REGISTRY's price of one scripted call: 5 in, 1 out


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
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))
        for table in ("model_answers", "paused_turns", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


def config(tenant=TENANT, **fields):
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 6, **fields})


def spec(*profile, instructions="act", **fields):
    return AgentSpec(id="agent", instructions=instructions, preferred_model="m:scripted",
                     tool_profile=tuple(profile), **fields)


def runner(tools, model, **kwargs):
    return Runner({"m": model}, tools=tools, persistence=Persistence.postgres(DSN, create_schema=False),
                  model_registry=REGISTRY, **kwargs)


def table_counts():
    """Every table's row count (NFR-66)."""
    with psycopg.connect(DSN) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            " AND table_type = 'BASE TABLE' ORDER BY table_name")]
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


class Counting(Script):
    """A Script that counts its calls; `fail_at`, a call number, raises a ModelError there."""

    def __init__(self, *turns, fail_at=None, **kwargs):
        super().__init__(*turns, **kwargs)
        self.fail_at = fail_at

    async def send(self, request):
        if self.fail_at is not None and self.sent + 1 == self.fail_at:
            self.sent += 1
            raise ModelError("the provider is down")
        return await super().send(request)


async def recorded(tools, script, agent, cfg=None, **kwargs):
    """A run, driven live and stored; returns (runner, result)."""
    live = runner(tools, script, **kwargs)
    result = await live.run(agent, "go", cfg or config())
    return live, result


async def replayed(tools, script, agent, run_id, cfg=None, **kwargs):
    """The run re-run by a fresh Runner; the model's and tools' uses must not rise."""
    sent = script.sent
    again = runner(tools, script, **kwargs)
    provider = kwargs.get("workspace_provider")
    used = None if provider is None else provider.calls  # its Runner's own setup aside
    try:
        return await again.replay(run_id, agent, cfg or config())
    finally:
        assert script.sent == sent, "a re-run called the model"
        assert provider is None or provider.calls == used, "a re-run reached a workspace provider"
        await again.aclose()


# =================================================================================================
# No change: no divergence, the recorded end
# =================================================================================================


@needs_db
async def test_a_plain_run_re_runs_to_its_recorded_end_with_nothing_called():
    script = Counting(answer="hello")
    live, result = await recorded([], script, spec())
    await live.aclose()
    before = table_counts()
    again = await replayed([], script, spec(), result.run_id)
    assert table_counts() == before, "a re-run wrote a row"
    assert again.divergence is None
    assert (again.status, again.reason, again.output) == (RunStatus.COMPLETED, None, "hello")
    assert [e.event_type for e in again.events] == [EventType.MODEL_CALLED]


@needs_db
async def test_tool_turns_and_a_parallel_batch_are_served_their_stored_results_and_events():
    ran = []
    tools = [plain("a", ran, concurrency_safe=True), plain("b", ran, concurrency_safe=True), plain("c", ran)]
    agent = spec("a", "b", "c")
    script = Counting([("a", "c0", {"x": "1", "n": 2.50}), ("b", "c1")], [("c", "c2", {"x": "é "})])
    live, result = await recorded(tools, script, agent)
    await live.aclose()
    assert result.status is RunStatus.COMPLETED and sorted(ran) == ["a", "b", "c"]
    stored = [e.payload for e in result.events if e.event_type is EventType.TOOL_CALLED]
    before = table_counts()
    again = await replayed(tools, script, agent, result.run_id)
    assert table_counts() == before
    assert len(ran) == 3, "a re-run ran a tool"
    assert again.divergence is None and again.status is RunStatus.COMPLETED and again.output == "done"
    served = [e.payload for e in again.events if e.event_type is EventType.TOOL_CALLED]
    def by_call(found):
        return sorted(found, key=lambda p: p["tool_call_id"])
    assert by_call(served) == by_call(stored), "each ToolCalled is the recorded one"
    assert [e.event_type for e in again.events].count(EventType.MODEL_CALLED) == 3


@needs_db
async def test_a_run_stopped_by_its_model_calls_cost_stops_again_where_it_did():
    script = Counting([("a", "c0")], [("a", "c1")], [("a", "c2")])
    ran = []
    tools = [plain("a", ran)]
    cfg = config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD * 2 - Decimal("0.0001")))
    live, result = await recorded(tools, script, spec("a"), cfg)
    await live.aclose()
    assert (result.status, result.error, script.sent) == (RunStatus.FAILED, "budget_exceeded", 2)
    again = await replayed(tools, script, spec("a"), result.run_id, cfg)
    assert again.divergence is None and (again.status, again.reason) == (RunStatus.FAILED, "budget_exceeded")


@needs_db
async def test_a_run_ended_by_a_model_error_ends_as_recorded_where_the_record_ends():
    """Not decided by the loop: taken as recorded (FR-212), with no model call made."""
    script = Counting([("a", "c0")], fail_at=2)
    tools = [plain("a", [])]
    live, result = await recorded(tools, script, spec("a"))
    await live.aclose()
    assert result.status is RunStatus.FAILED and "provider is down" in result.error
    again = await replayed(tools, script, spec("a"), result.run_id)
    assert again.divergence is None and (again.status, again.reason) == (RunStatus.FAILED, result.error)


@needs_db
async def test_max_turns_is_re_derived_and_compared():
    script = Counting(*[[("a", f"c{i}")] for i in range(5)])
    tools = [plain("a", [])]
    live, result = await recorded(tools, script, spec("a"), config(max_turns=2))
    await live.aclose()
    assert result.status is RunStatus.MAX_TURNS_EXCEEDED
    same = await replayed(tools, script, spec("a"), result.run_id, config(max_turns=2))
    assert same.divergence is None and same.status is RunStatus.MAX_TURNS_EXCEEDED
    more = await replayed(tools, script, spec("a"), result.run_id, config(max_turns=3))
    assert (more.divergence.turn, more.divergence.subject) == (3, "model call")
    fewer = await replayed(tools, script, spec("a"), result.run_id, config(max_turns=1))
    assert (fewer.divergence.turn, fewer.divergence.subject) == (1, "end")
    assert (fewer.status, fewer.reason, fewer.output) == (RunStatus.FAILED, "diverged", None)


# =================================================================================================
# One change at a time: the divergence where it first reaches
# =================================================================================================


class Changed(RuntimeHook):
    """A hook changing one thing from turn `at` on."""

    def __init__(self, what, at=1):
        self.what, self.at, self.turn = what, at, 0

    def before_model(self, request):
        self.turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT) + 1
        if self.what == "before_model" and self.turn >= self.at:
            return HookOutcome(action=HookAction.MODIFY, replacement=dataclasses.replace(
                request, model_settings={**request.model_settings, "temperature": 0}))
        return HookOutcome()

    def after_model(self, response):
        if self.turn >= self.at and self.what == "after_model":
            return HookOutcome(action=HookAction.MODIFY, replacement=ModelResponse(
                message=dataclasses.replace(response.message, content="redacted"), stop_reason=response.stop_reason,
                usage=response.usage))
        if self.turn >= self.at and self.what == "halt":
            return HookOutcome(action=HookAction.HALT, reason="stop")
        return HookOutcome()


def _b(description="b"):
    return Tool(spec=ToolSpec(name="b", description=description, input_schema=SCHEMA), fn=lambda **_: "b ran")


@needs_db
@pytest.mark.parametrize("change, expected", [
    ("instructions", (1, "request")),
    ("schema", (1, "request")),
    ("before_model", (2, "request")),
    ("after_model", (2, "message")),
    ("halt", (3, "message")),
    ("lower", (3, "end")),
])
async def test_each_change_diverges_at_the_turn_and_subject_it_first_reaches(change, expected):
    ran = []
    tools = [plain("a", ran), _b()]
    agent = spec("a", "b")
    script = Counting([("a", "c0")], [("b", "c1")])
    live, result = await recorded(tools, script, agent)
    await live.aclose()
    assert result.status is RunStatus.COMPLETED and script.sent == 3
    kwargs, cfg = {}, config()
    if change == "instructions":
        agent = spec("a", "b", instructions="act carefully")
    elif change == "schema":
        tools = [plain("a", ran), _b("b, described anew")]
    elif change in ("before_model", "after_model"):
        kwargs["hook"] = Changed(change, at=2)
    elif change == "halt":
        kwargs["hook"] = Changed(change, at=3)
    elif change == "lower":
        cfg = config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD * 2))
    again = await replayed(tools, script, agent, result.run_id, cfg, **kwargs)
    assert ran == ["a"], "a re-run ran a tool"
    assert (again.divergence.turn, again.divergence.subject) == expected, again.divergence
    assert (again.status, again.reason, again.output) == (RunStatus.FAILED, "diverged", None)


@needs_db
async def test_a_raised_budget_asks_for_a_model_call_the_record_does_not_have():
    script = Counting([("a", "c0")], [("a", "c1")], [("a", "c2")])
    tools = [plain("a", [])]
    live, result = await recorded(tools, script, spec("a"), config(budget=BudgetPolicy(run_ceiling_usd=CALL_USD)))
    await live.aclose()
    assert result.error == "budget_exceeded" and script.sent == 1
    again = await replayed(tools, script, spec("a"), result.run_id, config(budget=BudgetPolicy(run_ceiling_usd=Decimal(1))))
    assert (again.divergence.turn, again.divergence.subject) == (2, "model call")


class Raising(RuntimeHook):
    def __init__(self, raises=True):
        self.raises = raises

    def after_model(self, response):
        if self.raises:
            raise RuntimeError("the hook broke")
        return HookOutcome()


@needs_db
async def test_an_after_model_hook_that_raised_is_loop_decided_and_compared():
    script = Counting()
    live, result = await recorded([], script, spec(), hook=Raising())
    await live.aclose()
    assert result.status is RunStatus.FAILED and "the hook broke" in result.error
    same = await replayed([], script, spec(), result.run_id, hook=Raising())
    assert same.divergence is None and (same.status, same.reason) == (RunStatus.FAILED, result.error)
    calm = await replayed([], script, spec(), result.run_id, hook=Raising(raises=False))
    assert (calm.divergence.turn, calm.divergence.subject) == (1, "message")


@needs_db
async def test_a_hook_that_raises_where_the_record_has_a_message_diverges_at_its_message():
    script = Counting()
    live, result = await recorded([], script, spec())
    await live.aclose()
    again = await replayed([], script, spec(), result.run_id, hook=Raising())
    assert (again.divergence.turn, again.divergence.subject) == (1, "message")


@needs_db
async def test_an_answer_of_another_purpose_diverges_at_its_purpose():
    script = Counting()
    live, result = await recorded([], script, spec())
    await live.aclose()
    _alter("UPDATE model_answers SET purpose = 'compaction' WHERE run_id = %s", result.run_id)
    again = await replayed([], script, spec(), result.run_id)
    assert (again.divergence.turn, again.divergence.subject) == (1, "purpose")


@needs_db
async def test_a_call_whose_tool_called_was_not_stored_is_given_one_from_its_result():
    ran = []
    script = Counting([("a", "c0")])
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    _alter("DELETE FROM run_events WHERE run_id = %s AND event_type = 'ToolCalled'", result.run_id)
    again = await replayed([plain("a", ran)], script, spec("a"), result.run_id)
    assert again.divergence is None
    [served] = [e.payload for e in again.events if e.event_type is EventType.TOOL_CALLED]
    assert served == {"tool_call_id": "c0", "name": "a", "is_error": False}


class Stop(RuntimeHook):
    """An `after_model` hook changing only the answer's stop reason."""

    def __init__(self, stop):
        self.stop = stop

    def after_model(self, response):
        return HookOutcome(action=HookAction.MODIFY, replacement=ModelResponse(
            message=response.message, stop_reason=self.stop, usage=response.usage))


@needs_db
@pytest.mark.parametrize("stop", [StopReason.MAX_TOKENS, StopReason.CONTENT_FILTER])
async def test_a_run_failed_by_its_stop_reason_is_loop_decided_and_compared(stop):
    script = Counting(answer="part", stop=stop)
    live, result = await recorded([], script, spec())
    await live.aclose()
    assert (result.status, result.error) == (RunStatus.FAILED, stop.value)
    same = await replayed([], script, spec(), result.run_id)
    assert same.divergence is None and (same.status, same.reason, same.output) == (
        RunStatus.FAILED, stop.value, result.output)
    ended = await replayed([], script, spec(), result.run_id, hook=Stop(StopReason.END_TURN))
    assert (ended.divergence.turn, ended.divergence.subject) == (1, "end")


@needs_db
async def test_an_output_contract_violation_is_re_derived_and_a_dropped_schema_diverges_at_the_request():
    schema = {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]}
    script = Counting(answer="not json")
    live, result = await recorded([], script, spec(), config(output_schema=schema))
    await live.aclose()
    assert (result.status, result.error) == (RunStatus.FAILED, "output_contract_violation") and script.sent == 2
    same = await replayed([], script, spec(), result.run_id, config(output_schema=schema))
    assert same.divergence is None and (same.status, same.reason) == (RunStatus.FAILED, "output_contract_violation")
    dropped = await replayed([], script, spec(), result.run_id)
    assert (dropped.divergence.turn, dropped.divergence.subject) == (1, "request")


class HaltBefore(RuntimeHook):
    """A `before_model` hook halting the run at turn `at`."""

    def __init__(self, at):
        self.at = at

    def before_model(self, request):
        if sum(1 for m in request.messages if m.role is Role.ASSISTANT) + 1 == self.at:
            return HookOutcome(action=HookAction.HALT, reason="halted")
        return HookOutcome()


@needs_db
async def test_a_before_model_halt_ends_as_recorded_and_an_earlier_one_diverges_at_the_end():
    script = Counting([("a", "c0")], [("a", "c1")])
    tools = [plain("a", [])]
    live, result = await recorded(tools, script, spec("a"), hook=HaltBefore(2))
    await live.aclose()
    assert result.status is RunStatus.FAILED and script.sent == 1
    same = await replayed(tools, script, spec("a"), result.run_id, hook=HaltBefore(2))
    assert same.divergence is None and (same.status, same.reason) == (RunStatus.FAILED, result.error)
    earlier = await replayed(tools, script, spec("a"), result.run_id, hook=HaltBefore(1))
    assert (earlier.divergence.turn, earlier.divergence.subject) == (1, "end")


@needs_db
async def test_a_cancelled_run_ends_as_recorded():
    script = Counting([("a", "c0")], hold_at=2)
    tools = [plain("a", [])]
    live = runner(tools, script)
    handle = await live.start(spec("a"), "go", config())
    await asyncio.to_thread(script.inside.wait, 30)
    handle.cancel("stop")
    result = await handle.result()
    await live.aclose()
    assert result.status is RunStatus.CANCELLED
    again = await replayed(tools, script, spec("a"), result.run_id)
    assert again.divergence is None and (again.status, again.reason) == (RunStatus.CANCELLED, result.error)


# =================================================================================================
# M65: the tool side -- each call's stage, its hash, and the decision it is served
# =================================================================================================


STRICT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def _stages(run_id):
    """Each stored result's (tool_call_id, stage), in order."""
    with psycopg.connect(DSN) as conn:
        rows = conn.execute("SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                            " ORDER BY sequence_no", (run_id,)).fetchall()
    return [(r["tool_call_id"], r.get("stage")) for (results,) in rows for r in results]


class ToolHook(RuntimeHook):
    """Counts each before_tool; `reject` names a tool it refuses, `modify` one whose arguments it changes."""

    def __init__(self, reject=None, modify=None):
        self.reject, self.modify, self.seen = reject, modify, []

    def before_tool(self, tool_call):
        self.seen.append(tool_call.id)
        if tool_call.name == self.reject:
            return HookOutcome(action=HookAction.REJECT, reason="not this one")
        if tool_call.name == self.modify:
            return HookOutcome(action=HookAction.MODIFY, replacement=dataclasses.replace(
                tool_call, arguments={**tool_call.arguments, "x": "changed"}))
        return HookOutcome()


def _refusing_tools(ran):
    return [plain("a", ran), plain("b", ran),
            Tool(spec=ToolSpec(name="s", description="s", input_schema=STRICT), fn=lambda **_: ran.append("s"))]


def _refusing_spec(allowed=("a", "s")):
    return spec("a", "b", "s", permission_policy=AllowlistPermissionChecker(set(allowed)))


@needs_db
async def test_calls_refused_at_steps_1_to_3_and_by_a_hook_re_run_with_their_stages():
    ran = []
    tools = _refusing_tools(ran)
    script = Counting([("nowhere", "c0")], [("s", "c1", {"n": "x"})], [("b", "c2")], [("a", "c3")], [("a", "c4")])
    live, result = await recorded(tools, script, _refusing_spec(), hook=ToolHook(reject="a"))
    await live.aclose()
    assert result.status is RunStatus.COMPLETED and ran == []
    assert [s for _, s in _stages(result.run_id)] == ["resolve", "validate", "permission", "hook", "hook"]
    before = table_counts()
    hook = ToolHook(reject="a")
    again = await replayed(tools, script, _refusing_spec(), result.run_id, hook=hook)
    assert table_counts() == before and ran == []
    assert again.divergence is None and (again.status, again.output) == (RunStatus.COMPLETED, "done")
    assert hook.seen == ["c3", "c4"], "steps 1 to 3 refused the first three before the hook"
    served = [e.payload["error_type"] for e in again.events if e.event_type is EventType.TOOL_CALLED]
    assert served == ["ToolNotFound", "ToolValidationError", "ToolPermissionDenied", "ToolPermissionDenied",
                      "ToolPermissionDenied"]


@needs_db
@pytest.mark.parametrize("change, expected", [
    ("permission allowed", (3, "stage")),
    ("permission denied", (4, "stage")),
    ("hook removed", (4, "stage")),
])
async def test_a_changed_permission_or_hook_diverges_at_the_calls_stage(change, expected):
    ran = []
    tools = _refusing_tools(ran)
    script = Counting([("nowhere", "c0")], [("s", "c1", {"n": "x"})], [("b", "c2")], [("a", "c3")])
    live, result = await recorded(tools, script, _refusing_spec(), hook=ToolHook(reject="a"))
    await live.aclose()
    agent, hook = _refusing_spec(), ToolHook(reject="a")
    if change == "permission allowed":
        agent = _refusing_spec(("a", "b", "s"))
    elif change == "permission denied":
        agent = _refusing_spec(("s",))
    else:
        hook = ToolHook()
    again = await replayed(tools, script, agent, result.run_id, hook=hook)
    assert ran == [], "a re-run ran a tool"
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (*expected[:1], 0,
                                                                                         expected[1])
    assert (again.status, again.reason) == (RunStatus.FAILED, "diverged")


@needs_db
async def test_a_before_tool_hook_changing_a_calls_arguments_diverges_at_its_hash():
    ran = []
    tools = [plain("a", ran), plain("b", ran, concurrency_safe=True), plain("c", ran, concurrency_safe=True)]
    script = Counting([("a", "c0")], [("b", "c1"), ("c", "c2")])
    live, result = await recorded(tools, script, spec("a", "b", "c"))
    await live.aclose()
    assert sorted(ran) == ["a", "b", "c"]
    again = await replayed(tools, script, spec("a", "b", "c"), result.run_id, hook=ToolHook(modify="c"))
    assert len(ran) == 3
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (2, 1, "call")


async def _decided(live, handle, *answers):
    """Decides the run's approvals as each is asked, in order: each answer `approve`, `sticky` or
    `reject`; then the run's result."""
    from tests.test_crash_recovery import APPROVER

    answers = list(answers)
    while answers:
        views = await live.interruptions(TENANT, PROJECT, run_id=handle.run_id)
        if not views:  # bounded by the caller's wait_for
            await asyncio.sleep(0.05)
            continue
        answer = answers.pop(0)
        item = views[0].interruption
        if answer == "reject":
            await handle.reject(item.interruption_id, principal=APPROVER, message="not now")
        else:
            await handle.approve(item.interruption_id, principal=APPROVER, sticky=answer == "sticky")
    return await handle.result()


def _asking(ran):
    return Tool(spec=ToolSpec(name="ask", description="ask", input_schema=SCHEMA,
                              approval_policy=ApprovalPolicy.REQUIRE_APPROVAL), fn=lambda **_: ran.append("ask"))


@needs_db
@pytest.mark.parametrize("answers, ran_live, stages", [
    (("approve", "reject"), ["ask"], ["ran", "approval"]),
    (("sticky",), ["ask", "ask"], ["ran", "ran"]),  # the second decided by the standing decision
])
async def test_approved_rejected_and_standing_decisions_are_served_never_waited_for(answers, ran_live, stages):
    ran = []
    tools = [_asking(ran)]
    script = Counting([("ask", "c0")], [("ask", "c1")])
    live = runner(tools, script)
    handle = await live.start(spec("ask"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, *answers), 60)
    await live.aclose()
    assert result.status is RunStatus.COMPLETED and ran == ran_live
    assert [s for _, s in _stages(result.run_id)] == stages
    before = table_counts()
    again = await asyncio.wait_for(replayed(tools, script, spec("ask"), result.run_id), 30)
    assert table_counts() == before and ran == ran_live
    assert again.divergence is None and again.status is RunStatus.COMPLETED
    assert not [e for e in again.events if e.event_type in (EventType.APPROVAL_REQUESTED, EventType.APPROVAL_DECIDED)]


@needs_db
@pytest.mark.parametrize("answers, expected", [
    (("approve", "reject"), (1, 0, "approval")),  # it ran approved, and no longer needs approval
    (("sticky",), (1, 0, "approval")),
])
async def test_a_tool_that_no_longer_needs_approval_diverges_at_its_approval(answers, expected):
    ran = []
    script = Counting([("ask", "c0")], [("ask", "c1")])
    live = runner([_asking(ran)], script)
    handle = await live.start(spec("ask"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, *answers), 60)
    await live.aclose()
    auto = [plain("ask", ran)]
    again = await replayed(auto, script, spec("ask"), result.run_id)
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == expected


@needs_db
async def test_a_call_that_now_needs_approval_with_no_recorded_decision_diverges_at_its_approval():
    ran = []
    script = Counting([("a", "c0")], [("a", "c1")])
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    asked = [dataclasses.replace(plain("a", ran), needs_approval=lambda arguments: True)]
    again = await asyncio.wait_for(replayed(asked, script, spec("a"), result.run_id), 30)
    assert ran == ["a", "a"]
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (1, 0, "approval")


@needs_db
async def test_a_rejected_call_whose_approval_check_now_raises_diverges_at_its_approval():
    """Stored `approval` with its interruption: the call must still need approval. A check that
    raises reaches the same stage, so only the decision's comparison finds it."""
    ran = []
    flagged = dataclasses.replace(plain("a", ran), needs_approval=lambda arguments: True)
    script = Counting([("a", "c0")])
    live = runner([flagged], script)
    handle = await live.start(spec("a"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, "reject"), 60)
    await live.aclose()
    assert _stages(result.run_id) == [("c0", "approval")] and ran == []
    same = await replayed([flagged], script, spec("a"), result.run_id)
    assert same.divergence is None and same.status is RunStatus.COMPLETED
    again = await replayed([_checked(ran, name="a")], script, spec("a"), result.run_id)
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (1, 0, "approval")


@needs_db
async def test_an_interrupted_call_whose_decision_was_never_recorded_diverges_at_its_approval():
    """A call that needs approval and has no recorded decision -- a run stopped while it waited,
    here its decision row removed -- is never waited for: it diverges."""
    ran = []
    flagged = dataclasses.replace(plain("a", ran), needs_approval=lambda arguments: True)
    script = Counting([("a", "c0")])
    live = runner([flagged], script)
    handle = await live.start(spec("a"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, "reject"), 60)
    await live.aclose()
    _alter("DELETE FROM interruption_decisions WHERE interruption_id IN"
           " (SELECT interruption_id FROM interruptions WHERE run_id = %s)", result.run_id)
    again = await asyncio.wait_for(replayed([flagged], script, spec("a"), result.run_id), 30)
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (1, 0, "approval")


@needs_db
@pytest.mark.parametrize("answer", ["raises", "not a bool"])
async def test_a_call_that_ran_whose_approval_check_now_fails_diverges_at_its_stage(answer):
    """M65 r1 F1: a stored `ran` call must pass steps 1 to 5; a check that now raises, or answers
    other than True or False, fails it at step 4."""
    ran = []
    script = Counting([("a", "c0")])
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    failing = (_checked(ran, name="a") if answer == "raises"
               else dataclasses.replace(plain("a", ran), needs_approval=lambda arguments: "yes"))
    again = await replayed([failing], script, spec("a"), result.run_id)
    assert ran == ["a"]
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (1, 0, "stage")


@needs_db
async def test_a_call_that_ran_with_a_decision_other_than_approve_diverges_at_its_approval():
    ran = []
    script = Counting([("ask", "c0")])
    live = runner([_asking(ran)], script)
    handle = await live.start(spec("ask"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, "approve"), 60)
    await live.aclose()
    same = await replayed([_asking(ran)], script, spec("ask"), result.run_id)
    assert same.divergence is None
    _alter("UPDATE interruption_decisions SET decision = 'reject' WHERE interruption_id IN"
           " (SELECT interruption_id FROM interruptions WHERE run_id = %s)", result.run_id)
    again = await replayed([_asking(ran)], script, spec("ask"), result.run_id)
    assert (again.divergence.turn, again.divergence.position, again.divergence.subject) == (1, 0, "approval")


class OneCall(RuntimeHook):
    """Changes the arguments of the calls whose ids it names."""

    def __init__(self, *ids):
        self.ids = ids

    def before_tool(self, tool_call):
        if tool_call.id in self.ids:
            return HookOutcome(action=HookAction.MODIFY, replacement=dataclasses.replace(
                tool_call, arguments={**tool_call.arguments, "x": "changed"}))
        return HookOutcome()


@needs_db
async def test_the_hash_of_an_approved_and_a_rejected_call_is_their_post_hook_approved_copys():
    """The approved call is hashed as the hook left it (the approval's copy), and a rejected call's
    stored `approval` hash is compared too. `describe` never runs at a re-run (P6-D35)."""
    ran, described = [], []

    async def describe(arguments):
        described.append(arguments)
        return {"summary": "a call"}

    flagged = dataclasses.replace(plain("a", ran), needs_approval=lambda arguments: True, describe=describe)
    script = Counting([("a", "c0")], [("a", "c1")])
    live = runner([flagged], script, hook=OneCall("c0", "c1"))
    handle = await live.start(spec("a"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, "approve", "reject"), 60)
    await live.aclose()
    assert [s for _, s in _stages(result.run_id)] == ["ran", "approval"] and len(described) == 2
    same = await replayed([flagged], script, spec("a"), result.run_id, hook=OneCall("c0", "c1"))
    assert same.divergence is None and len(described) == 2, "describe ran at a re-run"
    first = await replayed([flagged], script, spec("a"), result.run_id, hook=OneCall("c1"))
    assert (first.divergence.turn, first.divergence.position, first.divergence.subject) == (1, 0, "call")
    second = await replayed([flagged], script, spec("a"), result.run_id, hook=OneCall("c0"))
    assert (second.divergence.turn, second.divergence.position, second.divergence.subject) == (2, 0, "call")


def _unbindable(ran):
    """A tool whose signature refuses the call's arguments: it passes steps 1 to 5 and never begins
    (FR-211 `ready`)."""
    def fn(x):
        ran.append("u")
    return Tool(spec=ToolSpec(name="u", description="u", input_schema=SCHEMA), fn=fn)


@needs_db
@pytest.mark.parametrize("change, expected", [
    (None, None),
    ("hook", (1, 0, "call")),
    ("permission", (1, 0, "stage")),
])
async def test_a_call_stored_ready_is_judged_as_one_that_ran(change, expected):
    ran = []
    script = Counting([("u", "c0", {"y": "1"})])
    live, result = await recorded([_unbindable(ran)], script, spec("u"))
    await live.aclose()
    assert _stages(result.run_id) == [("c0", "ready")] and ran == []
    kwargs, agent = {}, spec("u")
    if change == "hook":
        kwargs["hook"] = OneCall("c0")
    elif change == "permission":
        agent = spec("u", permission_policy=AllowlistPermissionChecker(set()))
    again = await replayed([_unbindable(ran)], script, agent, result.run_id, **kwargs)
    found = None if again.divergence is None else (again.divergence.turn, again.divergence.position,
                                                   again.divergence.subject)
    assert found == expected and ran == []


@needs_db
async def test_a_call_stored_ready_after_its_approval_is_served_its_decision():
    """Approved, then refused by its tool's signature: stored `ready`, re-run awaiting its decision and
    served the recorded approve, as a stored `ran` is."""
    ran = []
    flagged = dataclasses.replace(_unbindable(ran), needs_approval=lambda arguments: True)
    script = Counting([("u", "c0", {"y": "1"})])
    live = runner([flagged], script)
    handle = await live.start(spec("u"), "go", config())
    result = await asyncio.wait_for(_decided(live, handle, "approve"), 60)
    await live.aclose()
    assert _stages(result.run_id) == [("c0", "ready")] and ran == []
    again = await replayed([flagged], script, spec("u"), result.run_id)
    assert again.divergence is None and again.status is RunStatus.COMPLETED


@needs_db
@pytest.mark.parametrize("stage", ["unknown", "lost"])
async def test_a_call_that_may_have_run_or_was_lost_is_not_judged(stage):
    """Its stored stage set as a recovery records it (M66 records such runs): no step runs for it,
    so a hook that would now refuse it changes nothing."""
    ran = []
    script = Counting([("a", "c0")])
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    _alter("UPDATE messages SET tool_results = jsonb_set(tool_results, '{0,stage}', to_jsonb(%s::text))"
           " WHERE run_id = %s AND role = 'tool'", stage, result.run_id)
    hook = ToolHook(reject="a")
    again = await replayed([plain("a", ran)], script, spec("a"), result.run_id, hook=hook)
    assert again.divergence is None and again.status is RunStatus.COMPLETED and hook.seen == []


class Keys(RuntimeHook):
    """Records each call's idempotency key as its before_tool sees it (FR-203)."""

    def __init__(self):
        self.keys = []

    def before_tool(self, tool_call):
        from agentsdk.executor import CALL_KEY

        self.keys.append(CALL_KEY.get())
        return HookOutcome()


@needs_db
async def test_steps_1_to_5_see_each_calls_idempotency_key_as_live():
    ran = []
    script = Counting([("a", "c0"), ("b", "c1")], [("a", "c2")])
    tools = [plain("a", ran), _b()]
    live_keys = Keys()
    live, result = await recorded(tools, script, spec("a", "b"), hook=live_keys)
    await live.aclose()
    again_keys = Keys()
    again = await replayed(tools, script, spec("a", "b"), result.run_id, hook=again_keys)
    assert again.divergence is None
    assert again_keys.keys == live_keys.keys and None not in live_keys.keys and len(set(live_keys.keys)) == 3


def test_a_calls_decision_is_its_last_tool_approval_interruption():
    """`_asked`: the last `tool_approval` interruption placed on the call; an input request is not one."""
    from agentsdk.rerun import _asked

    def entry(kind, decision):
        return {"interruption": {"kind": kind}, "decision": {"decision": decision}}

    first, last, asked = entry("tool_approval", "reject"), entry("tool_approval", "approve"), \
        entry("additional_user_input", "accept")
    assert _asked(SimpleNamespace(interruptions=[first, last])) is last
    assert _asked(SimpleNamespace(interruptions=[first, asked])) is first
    assert _asked(SimpleNamespace(interruptions=[asked])) is None
    assert _asked(SimpleNamespace(interruptions=[])) is None


def _checked(ran, raises=True, name="chk"):
    def needs(arguments):
        if raises:
            raise RuntimeError("the policy service is down")
        return False
    return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA), fn=lambda **_: ran.append(name),
                needs_approval=needs)


@needs_db
async def test_a_failed_approval_check_is_served_its_stored_result_and_a_check_that_passes_diverges():
    ran = []
    script = Counting([("chk", "c0")])
    live, result = await recorded([_checked(ran)], script, spec("chk"))
    await live.aclose()
    assert result.status is RunStatus.COMPLETED and ran == []
    assert _stages(result.run_id) == [("c0", "approval")]
    same = await replayed([_checked(ran)], script, spec("chk"), result.run_id)
    assert same.divergence is None and same.status is RunStatus.COMPLETED
    passing = await replayed([_checked(ran, raises=False)], script, spec("chk"), result.run_id)
    assert ran == []
    assert (passing.divergence.turn, passing.divergence.position, passing.divergence.subject) == (1, 0, "stage")


@needs_db
async def test_a_run_cancelled_before_a_later_call_needing_approval_was_prepared_ends_as_recorded():
    entered = asyncio.Event()

    async def hold(**_):
        entered.set()
        await asyncio.sleep(3600)

    ran = []
    tools = [Tool(spec=ToolSpec(name="hold", description="hold", input_schema=SCHEMA), fn=hold), _asking(ran)]
    script = Counting([("hold", "c0"), ("ask", "c1")])
    hook = ToolHook()
    live = runner(tools, script, hook=hook)
    handle = await live.start(spec("hold", "ask"), "go", config())
    await asyncio.wait_for(entered.wait(), 30)
    handle.cancel("stop")
    result = await handle.result()
    await live.aclose()
    assert result.status is RunStatus.CANCELLED and hook.seen == ["c0"], "the later call was never prepared"
    assert [s for _, s in _stages(result.run_id)][1] == "cancelled"
    seen = ToolHook()
    again = await asyncio.wait_for(replayed(tools, script, spec("hold", "ask"), result.run_id, hook=seen), 30)
    assert again.divergence is None and (again.status, again.reason) == (RunStatus.CANCELLED, result.error)
    assert "c1" not in seen.seen, "no step of a call that never began is run"
    assert ran == []


# =================================================================================================
# A workspace run, and a budget stop that depends on a workspace command's cost
# =================================================================================================


class CountingProvider(FakeProvider):
    """A FakeProvider that counts every call made of it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.calls = 0

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if callable(value) and not name.startswith("_"):
            object.__setattr__(self, "calls", object.__getattribute__(self, "calls") + 1)
        return value


def _burn(seconds):
    async def burn(cmd):
        cmd.cpu(seconds)
        cmd.out(f"burnt {seconds}\n")
        return 0
    return burn


@needs_db
@pytest.mark.parametrize("priced", [False, True])
async def test_a_workspace_run_and_a_stop_its_commands_cost_decides_re_run_with_no_provider_called(priced):
    agent = spec("run_command", workspace=WorkspaceSpec(image=IMAGE, run_command_approval=ApprovalPolicy.AUTO))
    script = Counting([("run_command", "w0", {"argv": ["burn3"]})], [("run_command", "w1", {"argv": ["burn3"]})])
    budget = BudgetPolicy(run_ceiling_usd=Decimal("1.00"), cpu_second_usd=Decimal("0.50")) if priced else None
    cfg = config(budget=budget)
    provider = CountingProvider(commands={"burn3": _burn(3.0)})
    live, result = await recorded([], script, agent, cfg, workspace_provider=provider)
    await live.aclose()
    if priced:
        assert (result.status, result.error, script.sent) == (RunStatus.FAILED, "budget_exceeded", 1)
    else:
        assert result.status is RunStatus.COMPLETED and script.sent == 3
    used, again_provider = provider.calls, CountingProvider(commands={"burn3": _burn(3.0)})
    before = table_counts()
    again = await replayed([], script, agent, result.run_id, cfg, workspace_provider=again_provider)
    assert table_counts() == before
    assert provider.calls == used
    assert again.divergence is None and again.status is result.status and again.reason == result.error
    if not priced:
        # A Runner given no workspaces cannot serve a run that reached the model: refused before it runs.
        with pytest.raises(WorkspaceUnavailable):
            await replayed([], script, agent, result.run_id, cfg)
    if priced:
        # Raised, the stop the command's cost decided is gone: the next model call is one the record lacks.
        raised = await replayed([], script, agent, result.run_id,
                                config(budget=dataclasses.replace(budget, run_ceiling_usd=Decimal(10))),
                                workspace_provider=again_provider)
        assert (raised.divergence.turn, raised.divergence.subject) == (2, "model call")


# =================================================================================================
# Refusals, before anything runs; tenancy
# =================================================================================================


@needs_db
async def test_another_tenancys_run_is_not_found_and_named_nowhere():
    script = Counting()
    live, result = await recorded([], script, spec())
    await live.aclose()
    for tenant in (OTHER, TENANT):
        run_id = result.run_id if tenant == OTHER else "00000000-0000-4000-8000-00000000abcd"
        with pytest.raises(RunNotFound) as caught:
            await replayed([], script, spec(), run_id, config(tenant=tenant))
        assert result.run_id not in str(caught.value) and run_id not in str(caught.value)


async def test_the_in_memory_store_is_refused():
    script = Counting()
    with pytest.raises(RunNotReplayable) as caught:
        await Runner({"m": script}, model_registry=REGISTRY).replay("x", spec(), config())
    assert caught.value.reason == "in-memory store" and script.sent == 0


def _alter(sql, *args):
    with psycopg.connect(DSN, autocommit=True) as conn:
        assert conn.execute(sql, args).rowcount >= 1, sql


@needs_db
@pytest.mark.parametrize("damage", ["answer", "request hash", "stage", "terminal event", "running", "mcp",
                                    "budget_lease", "manifest", "tool message"])
async def test_a_stored_run_that_cannot_be_re_run_is_refused_naming_why(damage):
    ran = []
    script = Counting([("a", "c0")])
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    run = result.run_id
    expected = {"running": "not ended", "mcp": "mcp", "budget_lease": "budget_lease"}.get(damage, "not recorded")
    if damage == "answer":
        _alter("DELETE FROM model_answers WHERE run_id = %s AND ordinal = 2", run)
    elif damage == "request hash":
        _alter("UPDATE model_answers SET request_hash = NULL WHERE run_id = %s AND ordinal = 1", run)
    elif damage == "stage":
        _alter("UPDATE messages SET tool_results = jsonb_build_array((tool_results->0) - 'stage'::text)"
               " WHERE run_id = %s AND role = 'tool'", run)
    elif damage == "terminal event":
        _alter("DELETE FROM run_events WHERE run_id = %s AND event_type = 'RunCompleted'", run)
    elif damage == "running":
        _alter("UPDATE runs SET status = 'running' WHERE run_id = %s", run)
    elif damage == "mcp":
        _alter("UPDATE execution_manifests SET tools_sent = tools_sent || '[{\"name\": \"srv__x\", \"mcp\": true}]'"
               " WHERE run_id = %s", run)
    elif damage == "budget_lease":
        _alter("UPDATE execution_manifests SET budget_reservations = '{\"node-a\": {}}' WHERE run_id = %s", run)
    elif damage == "manifest":  # its budget_lease and mcp refusals cannot be judged
        _alter("DELETE FROM execution_manifests WHERE run_id = %s", run)
    elif damage == "tool message":  # a turn followed by another, its call with no result
        _alter("DELETE FROM messages WHERE run_id = %s AND role = 'tool'", run)
    before = table_counts()
    with pytest.raises(RunNotReplayable) as caught:
        await replayed([plain("a", ran)], script, spec("a"), run)
    assert caught.value.reason == expected and run not in str(caught.value)
    assert table_counts() == before and ran == ["a"]


@needs_db
async def test_a_callers_lease_and_a_spec_naming_an_mcp_server_are_refused():
    from agentsdk.budget import BudgetGovernor

    script = Counting()
    live, result = await recorded([], script, spec())
    await live.aclose()
    lease = BudgetGovernor.for_single_run(BudgetPolicy(run_ceiling_usd=Decimal(1))).lease("run")
    with pytest.raises(RunNotReplayable) as caught:
        await replayed([], script, spec(), result.run_id, config(budget_lease=lease))
    assert caught.value.reason == "budget_lease"
    # A spec naming a server of the Runner's MCP clients. Only `servers` is read before the refusal.
    again = runner([], script)
    again._mcp = SimpleNamespace(servers={"srv": None})
    try:
        with pytest.raises(RunNotReplayable) as caught:
            await again.replay(result.run_id, spec("srv__x"), config())
        assert caught.value.reason == "mcp"
        # FR-212's order: a caller's lease comes before `not ended`, a caller's MCP server after it.
        _alter("UPDATE runs SET status = 'running' WHERE run_id = %s", result.run_id)
        with pytest.raises(RunNotReplayable) as caught:
            await again.replay(result.run_id, spec(), config(budget_lease=lease))
        assert caught.value.reason == "budget_lease"
        with pytest.raises(RunNotReplayable) as caught:
            await again.replay(result.run_id, spec("srv__x"), config())
        assert caught.value.reason == "not ended"
    finally:
        again._mcp = None
        await again.aclose()
    assert script.sent == 1


def test_refusals_come_in_their_order():
    """child, plan, budget_lease, not ended, mcp, not recorded (FR-212): each wins over every later one."""
    from agentsdk.replay import RunRecord

    base = RunRecord(run_id="r", tenant_id="t", project_id="p", status="completed", owner=None,
                     lease_expires_at=None, parent_run_id=None, usage={}, cost_usd=None,
                     manifest={"tools_sent": [], "budget_reservations": {"run": {}}}, task=None, children=[],
                     plans=[], nodes=[], paused_turn=None, turns=[], preamble=[], messages=[], events=[],
                     interruptions=[])
    steps = [("child", {"parent_run_id": "p"}), ("plan", {"plans": [{}]}),
             ("budget_lease", {"manifest": {"tools_sent": [{"name": "s__x", "mcp": True}],
                                            "budget_reservations": {"a": {}}}}),
             ("not ended", {"status": "running", "manifest": {"tools_sent": [{"name": "s__x", "mcp": True}]}}),
             ("mcp", {"manifest": {"tools_sent": [{"name": "s__x", "mcp": True}]}}),
             ("not recorded", {})]
    fields = {}
    for reason, change in reversed(steps):
        fields.update(change)
        assert refusal(dataclasses.replace(base, **fields)) == reason, reason
    ended = dataclasses.replace(base, events=[{"event_type": "RunCompleted", "payload": {"status": "completed"}}])
    assert refusal(ended) is None
    assert refusal(dataclasses.replace(ended, manifest=None)) == "not recorded"
    # A caller's lease and MCP server, each in its reason's place.
    running = dataclasses.replace(ended, status="running")
    assert refusal(running, caller_lease=True) == "budget_lease"
    assert refusal(running, caller_mcp=True) == "not ended"
    assert refusal(dataclasses.replace(base, events=[]), caller_mcp=True) == "mcp"
    assert refusal(dataclasses.replace(ended, parent_run_id="p"), caller_lease=True) == "child"


# =================================================================================================
# NFR-66: a store that refuses writes is asked for nothing but the read
# =================================================================================================


class Refusing(PostgresRunStore):
    """A run store that counts every call made of it, refusing each while `refusing`."""

    def __init__(self, dsn):
        super().__init__(dsn)
        self.refused, self.refusing = 0, True

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if name.startswith("_") or name in ("refused", "refusing") or not callable(value):
            return value
        if not object.__getattribute__(self, "refusing"):
            return value
        object.__setattr__(self, "refused", object.__getattribute__(self, "refused") + 1)

        def refuse(*args, **kwargs):
            raise PermissionError("a re-run's store refuses writes")
        return refuse


@needs_db
async def test_a_re_run_asks_its_store_for_nothing_but_the_read():
    script = Counting([("a", "c0")])
    ran = []
    live, result = await recorded([plain("a", ran)], script, spec("a"))
    await live.aclose()
    store = Refusing(DSN)
    real = Persistence.postgres(DSN, create_schema=False)
    persistence = Persistence(dsn=DSN, runs=store, _sessions=real._sessions)
    again = Runner({"m": script}, tools=[plain("a", ran)], persistence=persistence, model_registry=REGISTRY)
    sent = script.sent
    replayed_ = await again.replay(result.run_id, spec("a"), config())
    assert replayed_.divergence is None and store.refused == 0 and script.sent == sent and ran == ["a"]
    await again.aclose()


# =================================================================================================
# FR-213: example 52
# =================================================================================================

EXAMPLE = Path(__file__).resolve().parent.parent / "scripts" / "52_replay.py"
# 12 runs re-run unchanged, 11 changes, the control, 9 refusals, the counts, the row counts, the removal;
# M66's 21 compacted, recovered, abandoned and delegating runs re-run unchanged and its 3 changes.
EXAMPLE_CHECKS = 60


def _example(*args, env_extra=None, timeout=3600):
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, str(EXAMPLE), *args], cwd=EXAMPLE.parent.parent, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def test_example_52_offline_shows_the_in_memory_refusal_without_a_database():
    done = _example("--offline")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("[PASS]") == 1 and "[FAIL]" not in done.stdout, done.stdout


@needs_db
def test_example_52_on_postgres_and_fake_provider_holds_every_check():
    done = _example("--postgres", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]})
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "[FAIL]" not in done.stdout and done.stdout.count("[PASS]") == EXAMPLE_CHECKS, done.stdout


@pytest.mark.docker
def test_example_52_on_postgres_and_docker_holds_every_check():
    done = _example("--postgres", "--docker", env_extra={"DATABASE_URL": os.environ["DATABASE_URL"]}, timeout=3600)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "[FAIL]" not in done.stdout and done.stdout.count("[PASS]") == EXAMPLE_CHECKS, done.stdout
