"""M69 gate: cache markers (FR-218, AC-126, NFR-69).

Offline with httpx.MockTransport; the live half on the gateway's models, which fails rather than
skips without them (M5's lesson). The gateway accepts markers on both models, so the live refusal
is made by a transport in front of the real gateway that refuses the first marked request only.
"""
from __future__ import annotations

import json
import os
from decimal import Decimal

import httpx
import pytest
from dotenv import load_dotenv

from agentsdk import AgentSpec, RunConfig, RunStatus, Runner
from agentsdk.errors import ModelError
from agentsdk.model import ModelRequest
from agentsdk.prices import PRICE_TABLE
from agentsdk.primitives import ContentProvenance, Message, Role, ToolCall, ToolResult
from agentsdk.providers import OpenAICompatibleModelClient
from agentsdk.providers.openai_compatible import RetryPolicy
from agentsdk.registry import add_costs, call_cost
from agentsdk.tools import Tool, ToolSpec

load_dotenv()
BASE_URL = os.environ.get("BASE_URL", "").strip()
API_KEY = os.environ.get("MODEL_API_KEY", "").strip()
LIVE_MODELS = ["openai.gpt-4o-mini", "bedrock.anthropic.claude-haiku-4-5"]
TENANT, PROJECT = "SYN-m69", "p-m69"
MARK = {"cache_control": {"type": "ephemeral"}}
REFUSAL = {"error": {"message": "cache_control: Extra inputs are not permitted"}}


def client(handler, **kwargs):
    return OpenAICompatibleModelClient(base_url="https://gateway.example/", api_key="m69-test-credential", model="openai.gpt-4o-mini",
                                       client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kwargs)


def completion(content="done", usage=None):
    return {"id": "r", "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def marked(part_list, text):
    return part_list == [{"type": "text", "text": text, **MARK}]


def is_marked(body):
    return "cache_control" in json.dumps(body)


def unwrapped(payload):
    """The payload with each marked content put back as its string: what is left must be unchanged."""
    out = json.loads(json.dumps(payload))
    for m in out["messages"]:
        if isinstance(m.get("content"), list):
            [part] = m["content"]
            assert part.pop("cache_control") == MARK["cache_control"] and part.pop("type") == "text"
            m["content"] = part.pop("text")
            assert part == {}, part
    return out


PROV = ContentProvenance.internal_tool()
TOOLED = ModelRequest(
    instructions="Be brief.",
    messages=(Message(role=Role.USER, content="look up a and b"),
              Message(role=Role.ASSISTANT, content=None, tool_calls=(
                  ToolCall(id="c1", name="look", arguments={"q": "a"}),
                  ToolCall(id="c2", name="look", arguments={"q": "b"}))),
              Message(role=Role.TOOL, tool_results=(ToolResult(tool_call_id="c1", content="A", provenance=PROV),
                                                    ToolResult(tool_call_id="c2", content="B", provenance=PROV)))),
    tools=({"type": "function", "function": {"name": "look", "parameters": {"type": "object"}}},),
)


# --- the option -------------------------------------------------------------------------------------


def test_cache_prompts_is_refused_when_not_a_bool_and_is_on_by_default():
    for value in ("yes", 1, None):
        with pytest.raises(ValueError):
            client(lambda r: httpx.Response(500), cache_prompts=value)
        assert client(lambda r: httpx.Response(500), cache_prompts=False)._cache_prompts is False
    assert client(lambda r: httpx.Response(500))._cache_prompts is True


# --- the markers ------------------------------------------------------------------------------------


def test_markers_go_on_the_system_message_and_the_last_message_with_text_only():
    wire = client(lambda r: httpx.Response(500)).build_payload(TOOLED)["messages"]
    assert [m["role"] for m in wire] == ["system", "user", "assistant", "tool", "tool"]
    assert marked(wire[0]["content"], "Be brief.")
    assert wire[1]["content"] == "look up a and b"  # not the last with text
    assert wire[2]["content"] is None and wire[3]["content"] == "A"
    assert marked(wire[4]["content"], "B")


def test_without_instructions_only_the_last_message_with_text_is_marked_and_empty_text_is_skipped():
    request = ModelRequest(messages=(Message(role=Role.USER, content="hi"), Message(role=Role.ASSISTANT, content="")))
    wire = client(lambda r: httpx.Response(500)).build_payload(request)["messages"]
    assert marked(wire[0]["content"], "hi") and wire[1]["content"] == ""


def test_a_marked_payload_differs_from_an_unmarked_one_only_in_the_marked_contents_shape():
    for request in (TOOLED, ModelRequest(messages=(Message(role=Role.USER, content="hi"),), output_schema={"type": "object"})):
        on = client(lambda r: httpx.Response(500)).build_payload(request)
        off = client(lambda r: httpx.Response(500), cache_prompts=False).build_payload(request)
        assert is_marked(on) and not is_marked(off)
        assert unwrapped(on) == off


def test_building_a_payload_never_changes_the_request():
    before = json.dumps(TOOLED.messages[0].content), TOOLED.instructions
    client(lambda r: httpx.Response(500)).build_payload(TOOLED)
    assert (json.dumps(TOOLED.messages[0].content), TOOLED.instructions) == before


# --- the refusal ------------------------------------------------------------------------------------


async def test_a_refused_marker_is_sent_again_without_it_and_this_client_never_marks_again():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if is_marked(bodies[-1]):
            return httpx.Response(400, json=REFUSAL)
        return httpx.Response(200, json=completion())

    model = client(handler)
    for _ in range(2):
        response = await model.send(TOOLED)
        assert response.message.content == "done"
    assert [is_marked(b) for b in bodies] == [True, False, False], bodies
    assert unwrapped(bodies[0]) == bodies[1] == bodies[2]


@pytest.mark.parametrize("status, text, cache_prompts", [
    (400, "Invalid request: messages too long", True),  # a 4xx that does not name the marker
    (400, "cache_control: Extra inputs are not permitted", False),  # no marker was sent
    (500, "cache_control backend fault", True),  # a server error is not a refusal
])
async def test_only_a_4xx_naming_the_marker_on_a_marked_request_is_a_refusal(status, text, cache_prompts):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(status, json={"error": {"message": text}})

    model = client(handler, cache_prompts=cache_prompts, retry=RetryPolicy(attempts=1))
    with pytest.raises(ModelError):
        await model.send(TOOLED)
    assert len(bodies) == 1 and model._cache_prompts is cache_prompts, bodies


async def test_a_run_whose_marker_and_schema_are_both_refused_completes():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if is_marked(bodies[-1]):
            return httpx.Response(400, json=REFUSAL)
        if "response_format" in bodies[-1]:
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        return httpx.Response(200, json=completion('{"ok": true}'))

    agent = AgentSpec(id="m69", instructions="Answer.", preferred_model="gw:x", tool_profile=())
    result = await Runner({"gw": client(handler)}).run(agent, "go", RunConfig(
        tenant_id=TENANT, project_id=PROJECT, output_schema={"type": "object"}))
    assert (result.status, result.structured) == (RunStatus.COMPLETED, {"ok": True}), result
    assert [(is_marked(b), "response_format" in b) for b in bodies] == [(True, True), (False, True), (False, False)]


async def test_cache_tokens_a_response_reports_are_costed_by_their_own_class():
    usage = {"prompt_tokens": 2000, "completion_tokens": 10, "total_tokens": 2010,
             "prompt_tokens_details": {"cached_tokens": 1500}}
    model = client(lambda r: httpx.Response(200, json=completion(usage=usage)))
    agent = AgentSpec(id="m69", instructions="Answer.", preferred_model="gw:openai.gpt-4o-mini", tool_profile=())
    result = await Runner({"gw": model}).run(agent, "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    price = PRICE_TABLE["openai.gpt-4o-mini"]
    assert result.usage.cache_read_tokens == 1500
    assert result.cost_usd == 500 * price.input + 1500 * price.cache_read + 10 * price.output != Decimal(0)


# --- live, on the gateway's models ------------------------------------------------------------------

# Over every model's minimum cacheable prefix (Haiku 4.5's is the largest, 4096 tokens).
LONG = "\n".join(f"Rule {i}: answer briefly and never invent facts about item number {i}." for i in range(700))
STEPS = ("Call the `step` tool with n=1. After its result, call `step` with n=2. After that result, "
         "reply with the single word done.\n\n" + LONG)


def step_tool():
    return Tool(spec=ToolSpec(name="step", description="Record a step.",
                              input_schema={"type": "object", "properties": {"n": {"type": "integer"}},
                                            "required": ["n"]}), fn=lambda n: f"step {n} recorded")


def test_the_gateway_is_configured():
    assert BASE_URL and API_KEY, "BASE_URL and MODEL_API_KEY are not set"


def model_calls(result):
    return [e.payload for e in result.events if e.event_type == "ModelCalled"]


@pytest.mark.parametrize("model_id", LIVE_MODELS)
async def test_live_a_three_turn_run_reads_its_cached_prefix_from_its_second_call(model_id):
    model = OpenAICompatibleModelClient(base_url=BASE_URL, api_key=API_KEY, model=model_id, timeout=60.0)
    spec = AgentSpec(id="m69-live", instructions=STEPS, preferred_model=f"gw:{model_id}", tool_profile=("step",))
    async with Runner({"gw": model}, tools=[step_tool()]) as runner:
        result = await runner.run(spec, "Begin.", RunConfig(tenant_id=TENANT, project_id=PROJECT, max_turns=6))
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    calls = model_calls(result)
    assert len(calls) >= 3, [c["stop_reason"] for c in calls]
    reads = [c["usage"]["cache_read_tokens"] for c in calls]
    # Anthropic caches what is marked, so every later call reads; OpenAI caches on its own and not on every
    # call (M69 review F1: [0, 0, 11264] seen once), so some later call must.
    marker_driven = "anthropic" in model_id
    assert (all if marker_driven else any)(r > 0 for r in reads[1:]), reads
    price = PRICE_TABLE.get(model_id)
    if price is not None:  # Haiku 4.5 is unpriced by design (prices.py); its cost stays unknown
        expected = Decimal(0)
        for c in calls:
            expected = add_costs(expected, call_cost(_usage(c["usage"]), price))
        assert result.cost_usd == expected and expected is not None, (result.cost_usd, expected)
        uncached = sum(call_cost(_usage({**c["usage"], "cache_read_tokens": 0}), price) for c in calls)
        assert result.cost_usd < uncached, "the cache reads were not priced below input"


def _usage(fields):
    from agentsdk.model import Usage

    return Usage(**fields)


class RefusingFirstMark(httpx.AsyncBaseTransport):
    """The real gateway, behind a refusal of the first marked request only."""

    def __init__(self):
        self.inner, self.bodies = httpx.AsyncHTTPTransport(), []

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        if is_marked(body) and sum(is_marked(b) for b in self.bodies) == 1:
            return httpx.Response(400, json=REFUSAL)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


async def test_live_a_request_refused_for_its_marker_is_sent_again_without_it_and_the_run_completes():
    transport = RefusingFirstMark()
    model = OpenAICompatibleModelClient(base_url=BASE_URL, api_key=API_KEY, model=LIVE_MODELS[0], timeout=60.0,
                                        client=httpx.AsyncClient(transport=transport, timeout=60.0))
    spec = AgentSpec(id="m69-live", instructions="Reply with the single word ok.",
                     preferred_model=f"gw:{LIVE_MODELS[0]}", tool_profile=())
    async with Runner({"gw": model}) as runner:
        result = await runner.run(spec, "Go.", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    assert result.status is RunStatus.COMPLETED and result.output, (result.status, result.error)
    assert [is_marked(b) for b in transport.bodies] == [True, False], [is_marked(b) for b in transport.bodies]


# --- FR-219: the measurement's harness, offline ------------------------------------------------------


def test_the_comparison_harness_marks_this_sdks_arm_unless_told_not_to():
    from evals.adr12.run_comparison import PRICES, gateway

    for expected in (True, False):
        _, _, factory = gateway("m", PRICES, 1000, "https://gateway.example/", "k", cache_prompts=expected)
        assert factory()._cache_prompts is expected
    assert gateway("m", PRICES, 1000, "https://gateway.example/", "k")[2]()._cache_prompts is True


def test_the_report_states_each_arms_cache_totals_beside_the_baselines():
    from evals.adr12.report import UNAVAILABLE, arm_totals, build_markdown

    def row(arm, read, cost):
        return {"arm": arm, "task": "t", "kind": "single-step", "passed": True, "status": "completed", "turns": 1,
                "wall_ms": 1.0, "prompt_tokens": 100, "completion_tokens": 5, "cache_read_tokens": read,
                "cache_write_tokens": 0, "cost_usd": cost, "sdk_cost_estimate_usd": None, "answer": "a"}

    then = [row("agentsdk", 0, "2.00"), row("claude-agent-sdk", 90, "1.00")]
    now = [row("agentsdk", 80, "1.50"), row("claude-agent-sdk", 90, "1.00"), row("agentsdk", None, "0.10")]
    assert arm_totals(then)["agentsdk"] == {"prompt_tokens": "100", "cache_read_tokens": "0",
                                           "cache_write_tokens": "0", "completion_tokens": "5", "cost_usd": "2.00"}
    assert arm_totals(now)["agentsdk"]["cache_read_tokens"] == UNAVAILABLE  # one run uncounted: no total
    alike = {"tasks": ["t"], "repetitions": 1, "pricing": {"input": "1"}}
    metadata = {"date": "d", "gateway_model": "m", "arms": ["agentsdk", "claude-agent-sdk"], **alike,
                "cache_prompts": True,
                "baseline": {"report": "old.json", "date": "then", "totals": arm_totals(then), **alike}}
    text = build_markdown(metadata, now[:2])
    assert "## Cache and cost" in text and "This SDK's arm marked its prompts" in text
    assert "| agentsdk | 2.00 | 1.50 | -25.0% | 0 | 80 |" in text, text
    assert "the same tasks, repetitions and prices" in text and "NOT comparable" not in text
    # M69 review F3: a baseline of other repetitions or prices is said to be so, never called the same.
    other = {**metadata, "baseline": {**metadata["baseline"], "repetitions": 3, "pricing": {"input": "2"}}}
    assert "NOT comparable as a whole: its repetitions, pricing differ" in build_markdown(other, now[:2])
    assert "## Cache and cost" not in build_markdown({k: v for k, v in metadata.items()
                                                       if k not in ("cache_prompts", "baseline")}, now[:2])


def test_a_baseline_that_cannot_be_read_fails_before_any_task_runs(tmp_path):
    from evals.adr12.harness import run_comparison
    from evals.adr12.tasks import TASKS

    class Counting:
        name, runs = "counting", 0

        async def run(self, task, root):
            Counting.runs += 1
            raise AssertionError("a task ran before the baseline was read")

    for broken in (tmp_path / "missing.json", tmp_path / "not-json.json"):
        if broken.name == "not-json.json":
            broken.write_text("{", encoding="utf-8")
        with pytest.raises((FileNotFoundError, ValueError)):
            run_comparison(arms=[Counting()], tasks=TASKS[:1], repetitions=1, pricing=None,
                           reports_dir=tmp_path / "reports", workdir=tmp_path / "work", gateway_model="m",
                           baseline=broken)
    assert Counting.runs == 0
    assert not list((tmp_path / "reports").glob("*")), "a report was written"
