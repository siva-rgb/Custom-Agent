"""M68 gate: structured output (FR-216, FR-217, AC-125, NFR-69).

Offline with scripted model clients and httpx.MockTransport; the resume paths on Postgres, and the
live half on the gateway's models. Tests on Postgres or the gateway fail rather than skip without
them (M5's lesson). Every row a test writes is removed afterwards, by the tenancy it alone uses.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import psycopg
import pytest
from dotenv import load_dotenv

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner
from agentsdk.config import normalise_database_url
from agentsdk.identity import PrincipalContext
from agentsdk.loop import schema_problem
from agentsdk.model import ModelRequest, ModelResponse, StopReason, Usage
from agentsdk.postgres import PostgresRunStore
from agentsdk.primitives import Message, Role, ToolCall
from agentsdk.providers import OpenAICompatibleModelClient
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec

load_dotenv()
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
BASE_URL = os.environ.get("BASE_URL", "").strip()
API_KEY = os.environ.get("MODEL_API_KEY", "").strip()
LIVE_MODELS = ["openai.gpt-4o-mini", "bedrock.anthropic.claude-haiku-4-5"]
TENANT, PROJECT = "SYN-m68", "p-m68"
LEASE = 5
APPROVER = PrincipalContext(agent_principal="approval-ui", user_principal="alice")
# Fits OpenAI's strict subset: every property required, no additional properties.
SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "population": {"type": "integer"}},
    "required": ["city", "population"],
    "additionalProperties": False,
}
ANSWER = '{"city": "Paris", "population": 2100000}'
ARGS = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}
AGENT = AgentSpec(id="m68", instructions="Answer.", preferred_model="m:x", tool_profile=("ask",))


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if DSN:
        with psycopg.connect(DSN, autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = %s", (TENANT,))]
            conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                         " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
            for table in ("interruptions", "standing_decisions", "paused_turns", "run_events", "messages",
                          "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (ids,))


def say(content, calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


class Scripted:
    """Replays answers in order, then ANSWER; keeps every request."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    async def send(self, request):
        self.requests.append(request)
        return self.answers.pop(0) if self.answers else say(ANSWER)


class Blocked:
    """Never answers, so a run can be cancelled during its call."""

    def __init__(self):
        self.entered = asyncio.Event()

    async def send(self, request):
        self.entered.set()
        await asyncio.sleep(3600)


def config(**fields):
    return RunConfig(**{"tenant_id": TENANT, "project_id": PROJECT, "max_turns": 6, **fields})


def offline(model, **kwargs):
    return Runner({"m": model}, **kwargs)


def http_client(handler):
    return OpenAICompatibleModelClient(base_url="https://gateway.example/", api_key="k", model="x",
                                       client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def completion(content):
    return {"id": "r", "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


# --- FR-216: the structured result --------------------------------------------------------------------


async def test_a_completed_run_with_a_schema_returns_its_parsed_answer():
    model = Scripted()
    result = await offline(model).run(AGENT, "go", config(output_schema=SCHEMA))
    assert result.status is RunStatus.COMPLETED, result
    assert result.structured == {"city": "Paris", "population": 2100000} == json.loads(result.output)
    assert schema_problem(result.output, SCHEMA) is None


async def test_a_handles_result_carries_the_parsed_answer_too():
    runner = offline(Scripted())
    handle = await runner.start(AGENT, "go", config(output_schema=SCHEMA))
    result = await asyncio.wait_for(handle.result(), 15)
    assert result.structured == {"city": "Paris", "population": 2100000}, result
    await runner.aclose()


async def test_a_run_with_no_schema_has_none_even_when_its_answer_is_json():
    result = await offline(Scripted()).run(AGENT, "go", config())
    assert (result.status, result.output, result.structured) == (RunStatus.COMPLETED, ANSWER, None)


async def test_a_run_failed_by_its_schema_has_none():
    model = Scripted(say("not json"), say('{"city": 3}'))
    result = await offline(model).run(AGENT, "go", config(output_schema=SCHEMA))
    assert (result.status, result.error, result.structured) == (
        RunStatus.FAILED, "output_contract_violation", None), result
    assert len(model.requests) == 2, "the schema re-ask did not happen"


async def test_a_re_asked_run_returns_its_second_answer_parsed():
    model = Scripted(say("not json"))
    result = await offline(model).run(AGENT, "go", config(output_schema=SCHEMA))
    assert result.status is RunStatus.COMPLETED and result.structured["city"] == "Paris", result
    assert len(model.requests) == 2


async def test_a_cancelled_run_has_none():
    model = Blocked()
    runner = offline(model)
    handle = await runner.start(AGENT, "go", config(output_schema=SCHEMA))
    await asyncio.wait_for(model.entered.wait(), 15)
    handle.cancel("stopped by the test")
    result = await asyncio.wait_for(handle.result(), 15)
    assert (result.status, result.structured) == (RunStatus.CANCELLED, None), result
    await runner.aclose()


# --- FR-217: strict output ----------------------------------------------------------------------------


def test_strict_output_is_refused_when_it_is_not_a_bool_or_has_no_schema():
    # The class, each beside a control that differs in that one field and is accepted (DECISION-94bfee7c).
    for value in ("yes", 1, None):
        with pytest.raises(ValueError):
            config(output_schema=SCHEMA, strict_output=value)
        assert config(output_schema=SCHEMA, strict_output=True).strict_output is True
    with pytest.raises(ValueError):
        config(strict_output=True)
    assert config(output_schema=SCHEMA, strict_output=True).output_schema == SCHEMA
    assert config(output_schema=SCHEMA).strict_output is False


async def test_the_request_carries_strict_output_from_the_config():
    for strict in (True, False):
        model = Scripted()
        await offline(model).run(AGENT, "go", config(output_schema=SCHEMA, strict_output=strict))
        assert [r.strict_output for r in model.requests] == [strict], strict


def test_strict_puts_strict_true_in_the_payload_and_nothing_else_changes():
    client = http_client(lambda request: httpx.Response(500))
    message = (Message(role=Role.USER, content="hi"),)
    plain = client.build_payload(ModelRequest(messages=message, output_schema=SCHEMA))
    strict = client.build_payload(ModelRequest(messages=message, output_schema=SCHEMA, strict_output=True))
    assert "strict" not in plain["response_format"]["json_schema"]
    assert strict["response_format"]["json_schema"] == {"name": "answer", "schema": SCHEMA, "strict": True}
    assert {k: v for k, v in strict.items() if k != "response_format"} == {
        k: v for k, v in plain.items() if k != "response_format"}


async def test_a_refused_strict_schema_is_sent_again_without_it_and_still_validated():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "json_schema strict mode is not supported"}})
        # The first unrefused answer breaks the schema, so FR-71's re-ask must still govern.
        return httpx.Response(200, json=completion("not json" if len(bodies) == 2 else ANSWER))

    result = await offline(http_client(handler)).run(AGENT, "go", config(output_schema=SCHEMA, strict_output=True))
    assert result.status is RunStatus.COMPLETED and result.structured["population"] == 2100000, result
    assert [("response_format" in b) for b in bodies] == [True, False, True, False], bodies
    assert bodies[0]["response_format"]["json_schema"]["strict"] is True


@pytest.mark.parametrize("strict", [True, False])
async def test_a_refusal_naming_only_strict_is_retried_when_strict_was_sent(strict):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if "response_format" in bodies[-1]:
            return httpx.Response(400, json={"error": {"message": "Unknown parameter: 'strict'."}})
        return httpx.Response(200, json=completion(ANSWER))

    result = await offline(http_client(handler)).run(AGENT, "go", config(output_schema=SCHEMA, strict_output=strict))
    # Strict sent: recognised and retried without response_format. Not sent: the text names nothing that
    # was, so it is a plain error as before M68.
    expected = (RunStatus.COMPLETED, 2) if strict else (RunStatus.FAILED, 1)
    assert (result.status, len(bodies)) == expected, (result, bodies)


async def test_a_schema_json_cannot_write_still_starts_its_run_before_failing():
    unsortable = {**SCHEMA, "properties": {1: {"type": "string"}, "city": {"type": "string"}}}
    result = await offline(Scripted()).run(AGENT, "go", config(output_schema=unsortable))
    assert result.status is RunStatus.FAILED, result
    assert [e.event_type for e in result.events][:1] == ["RunStarted"], [e.event_type for e in result.events]
    assert result.events[0].payload["output_contract"] == {"schema_hash": None, "strict": False}


# --- FR-216 on the resume paths, on Postgres ------------------------------------------------------------


def test_the_database_is_configured():
    assert DSN, "DATABASE_URL is not set"


def postgres_runner(tools, model):
    return Runner({"m": model}, tools=tools, persistence=Persistence.postgres(DSN, create_schema=False),
                  lease_seconds=LEASE)


def lapse(run_id):
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second' WHERE run_id = %s", (run_id,))


def ask_tool():
    return Tool(spec=ToolSpec(name="ask", description="ask", input_schema=ARGS,
                              approval_policy=ApprovalPolicy.REQUIRE_APPROVAL), fn=lambda **a: "asked")


async def test_a_resumed_run_returns_its_parsed_answer():
    from agentsdk.errors import RunLeaseLost

    def script():
        return Scripted(say(None, [ToolCall(id="c1", name="ask", arguments={"x": "1"})]))

    first = postgres_runner([ask_tool()], script())
    handle = await first.start(AGENT, "go", config(output_schema=SCHEMA))
    deadline = time.monotonic() + 15
    while not (views := await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True)):
        assert time.monotonic() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    first._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    lapse(handle.run_id)
    second = postgres_runner([ask_tool()], Scripted())
    resumed = await second.resume(handle.run_id, AGENT, config(output_schema=SCHEMA))
    await second.decide(TENANT, PROJECT, views[0].interruption.interruption_id, approve=True, principal=APPROVER)
    result = await asyncio.wait_for(resumed.result(), 30)
    assert result.status is RunStatus.COMPLETED and result.structured == json.loads(ANSWER), result
    for each in (first, second):
        await each.aclose()


async def ended_unfinished(monkeypatch, schema, model=None):
    """A run whose terminal event is stored and whose row never was (FR-204), its lease lapsed."""
    real, held = PostgresRunStore.finish_run, []
    monkeypatch.setattr(PostgresRunStore, "finish_run", lambda self, scope, *a, **k: held.append(scope.run_id))
    first = postgres_runner([], model or Scripted())
    result = await first.run(AGENT, "go", config(output_schema=schema))
    monkeypatch.setattr(PostgresRunStore, "finish_run", real)
    await first.aclose()
    [run_id] = held
    lapse(run_id)
    return run_id, result


async def finished_by_resume(run_id, schema):
    runner = postgres_runner([], Scripted())
    async with runner:
        handle = await runner.resume(run_id, AGENT, config(output_schema=schema))
        return await asyncio.wait_for(handle.result(), 15)


# (the run's schema, the resuming config's schema, structured expected): the run's own contract decides.
ENDED = [(SCHEMA, SCHEMA, json.loads(ANSWER)), (None, None, None), (None, SCHEMA, None), (SCHEMA, None, json.loads(ANSWER))]


@pytest.mark.parametrize("ran_with, resumed_with, expected", ENDED)
async def test_a_run_finished_from_its_stored_terminal_event_has_its_own_runs_structured(
        monkeypatch, ran_with, resumed_with, expected):
    run_id, _ = await ended_unfinished(monkeypatch, ran_with)
    result = await finished_by_resume(run_id, resumed_with)
    assert (result.status, result.output, result.structured) == (RunStatus.COMPLETED, ANSWER, expected), result


async def test_a_run_failed_by_its_schema_and_finished_from_its_stored_event_has_none(monkeypatch):
    run_id, first = await ended_unfinished(monkeypatch, SCHEMA, Scripted(say("not json"), say("[1, 2]")))
    assert (first.status, first.error) == (RunStatus.FAILED, "output_contract_violation"), first
    result = await finished_by_resume(run_id, SCHEMA)
    # Its stored output is JSON, so only the status keeps it from being returned as the answer.
    assert (result.status, result.output, result.structured) == (RunStatus.FAILED, "[1, 2]", None), result


@pytest.mark.parametrize("schema, expected", [(SCHEMA, json.loads(ANSWER)), (None, None)])
async def test_an_abandoned_run_finished_from_its_stored_event_has_its_structured(monkeypatch, schema, expected):
    run_id, _ = await ended_unfinished(monkeypatch, schema)
    runner = postgres_runner([], Scripted())
    async with runner:
        result = await runner.abandon(run_id, TENANT, PROJECT)
    assert (result.status, result.output, result.structured) == (RunStatus.COMPLETED, ANSWER, expected), result


async def paused_and_lost(output_schema, strict_output=False):
    """A run paused on an approval with this contract, its process lost and its lease lapsed."""
    from agentsdk.errors import RunLeaseLost

    first = postgres_runner([ask_tool()], Scripted(say(None, [ToolCall(id="c1", name="ask", arguments={"x": "1"})])))
    handle = await first.start(AGENT, "go", config(output_schema=output_schema, strict_output=strict_output))
    deadline = time.monotonic() + 15
    while not await first.interruptions(TENANT, PROJECT, run_id=handle.run_id, pending_only=True):
        assert time.monotonic() < deadline, "the run never paused"
        await asyncio.sleep(0.05)
    first._live[handle.run_id][1].lose("killed-by-test")
    with pytest.raises(RunLeaseLost):
        await asyncio.wait_for(handle.result(), 15)
    await first.aclose()
    lapse(handle.run_id)
    return handle.run_id


def started_payload(run_id):
    with psycopg.connect(DSN, autocommit=True) as conn:
        return conn.execute("SELECT payload FROM run_events WHERE run_id = %s AND event_type = 'RunStarted'",
                            (run_id,)).fetchone()[0]


async def resumed_or_refused(run_id, **contract):
    """'resumed', or the refusal's reason; a resumed run is cancelled so it holds nothing."""
    from agentsdk.errors import RunNotResumable

    runner = postgres_runner([ask_tool()], Scripted())
    async with runner:
        try:
            handle = await runner.resume(run_id, AGENT, config(**contract))
        except RunNotResumable as refused:
            return refused.reason
        handle.cancel("the test only checks that it resumed")
        await asyncio.wait_for(handle.result(), 15)
        return "resumed"


REORDERED = {"additionalProperties": False, "required": ["city", "population"], "type": "object",
             "properties": {"population": {"type": "integer"}, "city": {"type": "string"}}}
OTHER = {**SCHEMA, "required": ["city"]}


async def test_a_resume_with_another_schema_or_strict_flag_is_refused_and_the_same_one_resumes():
    run_id = await paused_and_lost(SCHEMA, strict_output=True)
    contract = started_payload(run_id)["output_contract"]
    assert contract["strict"] is True and len(contract["schema_hash"]) == 64, contract
    for changed in ({"output_schema": OTHER, "strict_output": True}, {"output_schema": SCHEMA},
                    {"output_schema": None}):
        assert await resumed_or_refused(run_id, **changed) == "mismatch: output_schema", changed
    # Key order is not a difference: the same schema, written another way, resumes.
    assert await resumed_or_refused(run_id, output_schema=REORDERED, strict_output=True) == "resumed"


async def test_a_run_without_a_schema_records_no_contract_and_refuses_one_added_on_resume():
    run_id = await paused_and_lost(None)
    assert "output_contract" not in started_payload(run_id)
    assert await resumed_or_refused(run_id, output_schema=SCHEMA) == "mismatch: output_schema"
    assert await resumed_or_refused(run_id) == "resumed"


@pytest.mark.parametrize("stored", ["payload - 'output_contract'",  # as a pre-M68 Runner wrote it
                                    "jsonb_set(payload, '{output_contract}', 'null'::jsonb)"])  # an explicit null
async def test_a_run_with_no_recorded_contract_resumes_only_without_a_schema(stored):
    run_id = await paused_and_lost(SCHEMA)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f"UPDATE run_events SET payload = {stored} WHERE run_id = %s AND event_type = 'RunStarted'",
                     (run_id,))
    assert started_payload(run_id).get("output_contract") is None
    assert await resumed_or_refused(run_id, output_schema=SCHEMA) == "mismatch: output_schema"
    assert await resumed_or_refused(run_id) == "resumed"


# --- live, on the gateway's models ----------------------------------------------------------------------


def test_the_gateway_is_configured():
    assert BASE_URL and API_KEY, "BASE_URL and MODEL_API_KEY are not set"


@pytest.mark.parametrize("model_id", LIVE_MODELS)
async def test_live_a_strict_schema_run_completes_with_its_parsed_answer(model_id):
    client = OpenAICompatibleModelClient(base_url=BASE_URL, api_key=API_KEY, model=model_id, timeout=60.0)
    spec = AgentSpec(id="m68-live", instructions="Answer with the city and its population.",
                     preferred_model=f"gw:{model_id}", tool_profile=())
    async with Runner({"gw": client}) as runner:
        result = await runner.run(spec, "What is the capital of France, and roughly how many people live there?",
                                  config(output_schema=SCHEMA, strict_output=True))
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert isinstance(result.structured, dict) and schema_problem(result.output, SCHEMA) is None, result.output
    assert "paris" in result.structured["city"].lower(), result.structured
