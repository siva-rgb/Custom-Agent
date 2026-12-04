"""M70 gate: token streaming as a side channel (FR-220, FR-221, AC-127, NFR-69, NFR-70).

Offline with httpx.MockTransport replaying server-sent events recorded from the gateway
(tests/fixtures/m70_sse.json: a text answer and a parallel tool-call answer, on both of its models).
Each recording's expected body is written out here by hand from the recording, not computed by the
code under test. The live half fails rather than skips without the gateway (M5's lesson).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv

from agentsdk import AgentSpec, RunConfig, RunStatus, Runner, TextDelta
from agentsdk.config import REDACTED
from agentsdk.errors import ModelError, ModelProviderUnavailable
from agentsdk.model import TEXT_DELTAS, ModelRequest
from agentsdk.prices import PRICE_TABLE
from agentsdk.primitives import Message, Role
from agentsdk.providers import OpenAICompatibleModelClient
from agentsdk.providers.openai_compatible import RetryPolicy
from agentsdk.registry import call_cost
from agentsdk.tools import Tool, ToolSpec

load_dotenv()
BASE_URL = os.environ.get("BASE_URL", "").strip()
API_KEY = os.environ.get("MODEL_API_KEY", "").strip()
TENANT, PROJECT = "SYN-m70", "p-m70"
CREDENTIAL = "m70-test-credential"
RECORDED = json.loads((Path(__file__).parent / "fixtures" / "m70_sse.json").read_text(encoding="utf-8"))
SEA_4O = ("The sea is vast and mysterious, teeming with life beneath its surface. Its waves can be both calming "
          "and powerful, reflecting the mood of nature.")
SEA_HAIKU = ("The sea stretches endlessly to the horizon, its waves rolling with ancient rhythm and power. Salt air "
             "fills your lungs as you listen to the ocean's constant, soothing song.")


def _usage(prompt, completion, **details):
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "completion_tokens_details": {"reasoning_tokens": 0}, **details}


def _calls(*pairs):
    return [{"id": i, "type": "function", "function": {"name": "look", "arguments": a}} for i, a in pairs]


# The unstreamed body each recording stands for, read off the recording by hand.
EXPECTED = {
    "openai.gpt-4o-mini/text": {
        "id": None, "model": "openai.gpt-4o-mini",
        "choices": [{"message": {"role": "assistant", "content": SEA_4O}, "finish_reason": "stop"}],
        "usage": _usage(22, 30)},
    "openai.gpt-4o-mini/tools": {
        "id": "chatcmpl-Er0NMxyZtHtoDMFpUAkuhUmWkQRCB", "model": "openai.gpt-4o-mini",
        "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": _calls(
            ("call_5mzKwNGzJzItCJkIO1tlMfVU", '{"q": "a"}'), ("call_Xq7ozpSiBFEFYzrwCJKhikwW", '{"q": "b"}'))},
            "finish_reason": "tool_calls"}],
        "usage": _usage(61, 42)},
    "bedrock.anthropic.claude-haiku-4-5/text": {
        "id": None, "model": "bedrock.anthropic.claude-haiku-4-5",
        "choices": [{"message": {"role": "assistant", "content": SEA_HAIKU}, "finish_reason": "stop"}],
        "usage": _usage(18, 42)},
    "bedrock.anthropic.claude-haiku-4-5/tools": {
        "id": "chatcmpl-f30ade48-3fe4-4228-bd1b-1505752a5afd", "model": "bedrock.anthropic.claude-haiku-4-5",
        "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": _calls(
            ("tooluse_QsOabmtgLrqs4ja5eRQpA6", '{"q": "a"}'), ("tooluse_Oonn18XuuV6kumnBgVuMEA", '{"q": "b"}'))},
            "finish_reason": "tool_calls"}],
        "usage": _usage(574, 86)},
}


def _body(name):
    """EXPECTED[name], with the id its recording's first chunk carries where none is written out."""
    body = dict(EXPECTED[name])
    if body["id"] is None:
        first = next(line for line in RECORDED[name]["sse"].splitlines() if line.startswith("data:"))
        body["id"] = json.loads(first[5:])["id"]
    return body


def sse(name):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=RECORDED[name]["sse"].encode())


def events(*chunks, done=True):
    text = "".join(f"data: {c if isinstance(c, str) else json.dumps(c)}\n\n" for c in chunks)
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=(text + ("data: [DONE]\n\n" if done else "")).encode())


def piece(text, **extra):
    return {"id": "s", "model": "openai.gpt-4o-mini", "choices": [{"index": 0, "delta": {"content": text}, **extra}]}


def client(handler, **kwargs):
    kwargs.setdefault("cache_prompts", False)
    return OpenAICompatibleModelClient(base_url="https://gateway.example/", api_key=CREDENTIAL,
                                       model="openai.gpt-4o-mini",
                                       client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kwargs)


def completion(content="done"):
    return {"id": "r", "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


REQUEST = ModelRequest(instructions="Be brief.", messages=(Message(role=Role.USER, content="hi"),))


async def streamed(model, request=REQUEST):
    """The response and the (attempt, text) pieces of one send with a callback set, as the loop sets it."""
    got = []
    token = TEXT_DELTAS.set(lambda attempt, text: got.append((attempt, text)))
    try:
        return await model.send(request), got
    finally:
        TEXT_DELTAS.reset(token)


# --- the option -------------------------------------------------------------------------------------


def test_stream_text_is_off_by_default_and_refused_when_not_a_bool():
    assert RunConfig(tenant_id=TENANT, project_id=PROJECT).stream_text is False
    for value in (1, "yes", None):
        with pytest.raises(ValueError, match="stream_text"):
            RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=value)


def test_text_delta_is_a_public_frozen_type():
    delta = TextDelta(turn=1, attempt=1, text="a")
    with pytest.raises(AttributeError):
        delta.text = "b"


# --- FR-221: the streamed wire, from recordings -----------------------------------------------------


@pytest.mark.parametrize("name", sorted(RECORDED))
async def test_a_recorded_stream_gives_the_response_its_unstreamed_body_gives(name):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return sse(name)

    model = client(handler)
    response, got = await streamed(model)
    assert response == client(lambda r: httpx.Response(500))._parse(_body(name))
    assert bodies[0]["stream"] is True and bodies[0]["stream_options"] == {"include_usage": True}
    assert "".join(text for _, text in got) == (response.message.content or "")
    assert {attempt for attempt, _ in got} <= {1}
    if name.endswith("/text"):
        assert len(got) > 1, got  # pieces, not the whole answer at once
    else:
        assert got == [] and len(response.tool_calls) == 2


async def test_a_call_id_and_name_sent_again_are_taken_once_and_another_choice_is_not_this_answer():
    def call(arguments):  # a provider that repeats the id and name in every piece
        return {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "look", "arguments": arguments}}]}}]}

    other = {"choices": [{"index": 1, "delta": {"content": "not mine"}}]}
    response, got = await streamed(client(lambda r: events(
        call('{"q"'), other, call(': "a"}'),
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})))
    [tool] = response.tool_calls
    assert (tool.id, tool.name, tool.arguments) == ("c1", "look", {"q": "a"})
    assert response.message.content is None and got == []


async def test_without_a_callback_the_client_sends_what_it_sent_before():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    model = client(handler)
    await model.send(REQUEST)
    assert bodies == [model.build_payload(REQUEST)] and "stream" not in bodies[0]


async def test_a_retried_call_starts_again_at_the_next_attempt():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"error": {"message": "slow down"}}) if len(calls) == 1 else \
            events(piece("he"), piece("llo", finish_reason="stop"))

    response, got = await streamed(client(handler, retry=RetryPolicy(backoff_seconds=0)))
    assert got == [(2, "he"), (2, "llo")] and response.message.content == "hello"


async def test_a_stream_cut_before_its_end_is_provider_unavailable():
    with pytest.raises(ModelProviderUnavailable):
        await streamed(client(lambda r: events(piece("he"), done=False)))


@pytest.mark.parametrize("chunk", ["{not json", "[1, 2]", json.dumps({"choices": {"index": 0}}),
                                   json.dumps({"choices": [{"index": 0, "delta": {"tool_calls": [{"id": "x"}]}}]}),
                                   json.dumps({"error": {"message": "overloaded"}})])
async def test_a_malformed_chunk_is_a_model_error(chunk):
    with pytest.raises(ModelError) as raised:
        await streamed(client(lambda r: events(piece("he"), chunk)))
    assert type(raised.value) is ModelError


async def test_a_refused_stream_is_sent_again_unstreamed_and_the_client_never_streams_again():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if bodies[-1].get("stream"):
            return httpx.Response(400, json={"error": {"message": "stream is not supported for this model"}})
        return httpx.Response(200, json=completion("whole answer"))

    model = client(handler)
    response, got = await streamed(model)
    assert response.message.content == "whole answer"
    assert got == [(2, "whole answer")]  # the whole content, as one piece, of the call that carried it
    assert [b.get("stream") for b in bodies] == [True, None]
    response, got = await streamed(model)
    assert got == [(1, "whole answer")] and [b.get("stream") for b in bodies] == [True, None, None]


@pytest.mark.parametrize("status, text", [
    (400, "max_tokens is too large"), (500, "stream crashed"), (429, "stream rate limited"),
    # M70 review F2: the word `stream`, not one containing it
    (400, "upstream rejected the request"), (404, "no healthy upstream for model"),
    (400, "BedrockException - An error occurred when calling the ConverseStream operation"),
    (401, "key not allowed to use streaming"), (400, "downstream model context window exceeded")])
async def test_only_a_4xx_naming_stream_is_a_refusal(status, text):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(status, json={"error": {"message": text}})

    model = client(handler, retry=RetryPolicy(attempts=1))
    with pytest.raises(ModelError):
        await streamed(model)
    assert len(bodies) == 1 and model._streams is True


@pytest.mark.parametrize("text", ["stream is not supported", "Unsupported parameter: 'stream'",
                                  "stream_options: Extra inputs are not permitted"])
async def test_a_4xx_naming_stream_or_stream_options_is_a_refusal(text):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if bodies[-1].get("stream"):
            return httpx.Response(400, json={"error": {"message": text}})
        return httpx.Response(200, json=completion("whole"))

    model = client(handler)
    response, got = await streamed(model)
    assert got == [(2, "whole")] and model._streams is False and len(bodies) == 2


# --- M70 review: the streamed answer is read as the unstreamed one is -----------------------------


def raw_events(*chunks):
    """Chunks written as a server that does not escape non-ASCII writes them."""
    text = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=text.encode("utf-8"))


@pytest.mark.parametrize("separator", [" ", " ", "\x85", "\x0b", "\x1c"])
async def test_an_answer_holding_a_unicode_line_separator_is_read_whole(separator):
    """F1: lines are split at LF only, not at every Unicode line boundary."""
    text = f"a{separator}b"
    response, got = await streamed(client(lambda r: raw_events(piece(text[:2]), piece(text[2:], finish_reason="stop"))))
    assert response.message.content == text and "".join(t for _, t in got) == text


@pytest.mark.parametrize("body", [
    b"data: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"hi\"}}]}\r\n\r\ndata:[DONE]\r\n\r\n",  # CRLF, no space
    b": comment\nevent: message\ndata:\n\ndata: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"hi\"}}]}\n\n"
    b"data: [DONE]\n\n",  # a comment, an event line and an empty data line
    b"data: {\"choices\": [{\"index\": 0,\ndata:  \"delta\": {\"content\": \"hi\"}}]}\n\ndata: [DONE]\n\n",  # two data lines
    b"\xef\xbb\xbfdata: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"hi\"}}]}\n\ndata: [DONE]\n\n",  # a BOM
    b"data: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"hi\"}}]}\n\ndata: [DONE]",  # no blank line at the end
    b"data: {\"choices\": [{\"index\": null, \"delta\": {\"content\": \"hi\"}}]}\n\ndata: [DONE]\n\n",  # a null index
])
async def test_the_event_format_is_read_as_the_sse_format_says(body):
    """F9a, F9b."""
    response, got = await streamed(client(lambda r: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body)))
    assert response.message.content == "hi" and got == [(1, "hi")]


class Blocks(httpx.AsyncByteStream):
    """A body delivered in the given blocks."""

    def __init__(self, *blocks):
        self.blocks = blocks

    async def __aiter__(self):
        for block in self.blocks:
            yield block


HI = b"data: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"hi\"}}]}"


@pytest.mark.parametrize("blocks", [
    (HI + b"\r\r", b"data: [DONE]\r\r"),  # CR-only line ends (round 2 N4)
    (HI + b"\r", b"\n\r", b"\ndata: [DONE]\r\n\r\n"),  # a CRLF split across blocks is one line end
    (HI[:7], HI[7:] + b"\n", b"\n", b"data: [DO", b"NE]\n\n"),
    # one event's JSON over two data lines, the CRLF between them split across blocks: one line end
    (b"data: {\"choices\": [{\"index\": 0,\r", b"\ndata:  \"delta\": {\"content\": \"hi\"}}]}\r\n\r\n",
     b"data: [DONE]\r\n\r\n"),
])
async def test_line_ends_are_found_across_blocks(blocks):
    response, got = await streamed(client(lambda r: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Blocks(*blocks))))
    assert response.message.content == "hi" and got == [(1, "hi")]


async def test_the_content_type_is_matched_whatever_its_case():
    """Round 2 N1."""
    response, got = await streamed(client(lambda r: httpx.Response(
        200, headers={"content-type": "Text/Event-Stream; charset=UTF-8"}, content=HI + b"\n\ndata: [DONE]\n\n")))
    assert response.message.content == "hi" and got == [(1, "hi")]


@pytest.mark.parametrize("body, error", [
    (json.dumps(completion("plain")).encode(), ModelError),  # not an event stream (round 2 N2)
    (b"<html>busy</html>\n", ModelError),
    (b": keep-alive\n\n: keep-alive\n\n", ModelProviderUnavailable),  # only comments, then cut: cut off
    (b"", ModelProviderUnavailable)])
async def test_a_body_labelled_an_event_stream_that_holds_no_event(body, error):
    with pytest.raises(error) as raised:
        await streamed(client(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                       content=body)))
    assert type(raised.value) is error


async def test_a_tool_name_sent_whole_in_each_growing_piece_is_taken_as_its_last():
    """Round 2 N3: a provider that sends the name so far, not the next piece."""
    def call(name, arguments):
        return {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": name, "arguments": arguments}}]}}]}

    response, _ = await streamed(client(lambda r: events(call("get", ""), call("get_weather", "{}"))))
    assert [t.name for t in response.tool_calls] == ["get_weather"]


async def test_text_that_is_not_utf8_is_a_model_error_as_unstreamed():
    """F9f."""
    body = b"data: {\"choices\": [{\"index\": 0, \"delta\": {\"content\": \"\xff\"}}]}\n\ndata: [DONE]\n\n"
    with pytest.raises(ModelError) as raised:
        await streamed(client(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                       content=body)))
    assert type(raised.value) is ModelError


async def test_empty_content_stays_empty_and_absent_content_stays_absent():
    """F3: the gateway's unstreamed Haiku tool-call answer holds content "", gpt-4o-mini's none."""
    call = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "look", "arguments": "{}"}}]}
    for delta, expected in (({"content": "", **call}, ""), (call, None)):
        response, got = await streamed(client(lambda r: events(
            {"choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}]})))
        assert response.message.content == expected and got == []


@pytest.mark.parametrize("body", [b"data: [DONE]\n\n", b"data: {\"choices\": []}\n\ndata: [DONE]\n\n"])
async def test_a_stream_with_no_choice_is_a_model_error_as_unstreamed(body):
    """F5."""
    with pytest.raises(ModelError, match="no choices"):
        await streamed(client(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                       content=body)))


async def test_object_arguments_list_content_and_a_name_in_pieces_are_read_as_unstreamed():
    """F9c, F9d, F9e."""
    response, _ = await streamed(client(lambda r: events(
        {"choices": [{"index": 0, "delta": {"content": [{"type": "text", "text": "hi"}], "tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "lo", "arguments": {"q": "a"}}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "ok"}}]}}]})))
    [tool] = response.tool_calls
    assert (tool.name, tool.arguments, tool.arguments_error) == ("look", {"q": "a"}, None)
    assert response.message.content == '[{"type": "text", "text": "hi"}]'


@pytest.mark.parametrize("answer, error", [(httpx.Response(200, json=completion("plain")), None),
                                           (httpx.Response(200, text="<html>busy</html>"), "non-JSON"),
                                           (httpx.Response(200, content=b""), "non-JSON")])
async def test_a_2xx_that_is_not_an_event_stream_is_read_as_an_unstreamed_answer(answer, error):
    """F4: a provider that ignores `stream`."""
    model = client(lambda r: answer)
    if error is None:
        response, got = await streamed(model)
        assert response.message.content == "plain" and got == [(1, "plain")] and model._streams is True
    else:
        with pytest.raises(ModelError, match=error) as raised:
            await streamed(model)
        assert type(raised.value) is ModelError


class Closing(httpx.AsyncByteStream):
    def __init__(self, body, fail=False):
        self.body, self.fail, self.closed = body, fail, 0

    async def __aiter__(self):
        yield self.body

    async def aclose(self):
        self.closed += 1
        if self.fail:
            raise httpx.ReadError("close failed")


@pytest.mark.parametrize("fail", [False, True])
async def test_the_stream_is_closed_and_a_failed_close_after_the_end_loses_nothing(fail):
    """F6 (mutant C), F9g."""
    stream = Closing(b"data: " + json.dumps(piece("hi", finish_reason="stop")).encode() + b"\n\ndata: [DONE]\n\n",
                     fail)
    response, got = await streamed(client(lambda r: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=stream)))
    assert response.message.content == "hi" and got == [(1, "hi")] and stream.closed >= 1


async def test_an_error_chunk_naming_stream_is_not_a_refusal():
    model = client(lambda r: events(piece("he"), {"error": {"message": "stream interrupted"}}))
    with pytest.raises(ModelError):
        await streamed(model)
    assert model._streams is True


async def test_a_piece_never_carries_the_credential():
    response, got = await streamed(client(lambda r: events(piece(f"key {CREDENTIAL} here"), piece("."))))
    assert got == [(1, f"key {REDACTED} here"), (1, ".")]
    assert CREDENTIAL not in json.dumps([text for _, text in got]) and CREDENTIAL not in response.message.content


async def test_a_refused_marker_and_schema_still_stream_with_new_attempts():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if "cache_control" in json.dumps(bodies[-1]):
            return httpx.Response(400, json={"error": {"message": "cache_control: Extra inputs are not permitted"}})
        if "response_format" in bodies[-1]:
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        return events(piece('{"ok"'), piece(": true}", finish_reason="stop"))

    request = ModelRequest(messages=(Message(role=Role.USER, content="hi"),), output_schema={"type": "object"})
    response, got = await streamed(client(handler, cache_prompts=True), request)
    assert response.message.content == '{"ok": true}' and [a for a, _ in got] == [3, 3], got
    # marked with the schema, unmarked with it, then unmarked without it: every one streamed
    assert [("cache_control" in json.dumps(b), "response_format" in b, b["stream"]) for b in bodies] == [
        (True, True, True), (False, True, True), (False, False, True)]


# --- FR-220: RunHandle.text() ------------------------------------------------------------------------


def agent(tools=()):
    return AgentSpec(id="m70", instructions="Answer.", preferred_model="gw:openai.gpt-4o-mini", tool_profile=tools)


def look_tool():
    return Tool(spec=ToolSpec(name="look", description="Look a letter up.",
                              input_schema={"type": "object", "properties": {"q": {"type": "string"}}}),
                fn=lambda q="": f"found {q}")


def turns(bodies):
    """A tool-call turn then a text turn, each streamed or not as its request asks."""

    def handler(request):
        bodies.append(json.loads(request.content))
        name = "openai.gpt-4o-mini/tools" if len(bodies) == 1 else "openai.gpt-4o-mini/text"
        return sse(name) if bodies[-1].get("stream") else httpx.Response(200, json=_body(name))

    return handler


def recorded(result):
    """What a run records, its timings and its run-derived keys aside."""
    timing = {"started_at", "duration_ms", "queued_ms", "ended_at", "timestamp", "idempotency_key"}
    return [(e.event_type, {k: v for k, v in e.payload.items() if k not in timing and not k.endswith("_ms")})
            for e in result.events]


async def test_a_streaming_run_yields_its_text_and_records_what_an_unstreamed_run_records():
    streamed_bodies, plain_bodies = [], []
    config = RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=True)
    async with Runner({"gw": client(turns(streamed_bodies))}, tools=[look_tool()]) as runner:
        handle = await runner.start(agent(("look",)), "look up a and b", config)
        live = [d async for d in handle.text()]
        result = await handle.result()
        later = [d async for d in handle.text()]  # from the first, whenever called
    async with Runner({"gw": client(turns(plain_bodies))}, tools=[look_tool()]) as runner:
        plain = await runner.run(agent(("look",)), "look up a and b", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    assert result.status is RunStatus.COMPLETED and result.output == SEA_4O
    assert live == later and len(live) > 1 and all(isinstance(d, TextDelta) for d in live)
    assert {(d.turn, d.attempt) for d in live} == {(2, 1)}  # the tool-call turn wrote no text
    assert "".join(d.text for d in live) == result.output
    assert [b.get("stream") for b in streamed_bodies] == [True, True]
    assert [b.get("stream") for b in plain_bodies] == [None, None]
    assert (result.output, result.usage, result.cost_usd) == (plain.output, plain.usage, plain.cost_usd)
    assert recorded(result)[1:] == recorded(plain)[1:]  # RunStarted aside: it names its own run
    assert result.cost_usd is not None


@pytest.mark.parametrize("how", ["run", "start without stream_text"])
async def test_a_run_without_streaming_sends_no_stream_field_and_yields_no_text(how):
    bodies = []
    async with Runner({"gw": client(turns(bodies))}, tools=[look_tool()]) as runner:
        if how == "run":
            result = await runner.run(agent(("look",)), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT,
                                                                       stream_text=True))
            assert result.status is RunStatus.COMPLETED
        else:
            handle = await runner.start(agent(("look",)), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT))
            assert [d async for d in handle.text()] == []
            assert (await handle.result()).status is RunStatus.COMPLETED
    assert [b.get("stream") for b in bodies] == [None, None]


async def test_a_client_that_does_not_stream_yields_no_text():
    class Plain:
        async def send(self, request):
            from agentsdk.model import ModelResponse, StopReason

            return ModelResponse(message=Message(role=Role.ASSISTANT, content="done"), stop_reason=StopReason.END_TURN)

    async with Runner({"gw": Plain()}) as runner:
        handle = await runner.start(agent(), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=True))
        assert [d async for d in handle.text()] == []
        assert (await handle.result()).output == "done"


class Stalled(httpx.AsyncByteStream):
    """One piece, then nothing until released."""

    def __init__(self):
        self.release = asyncio.Event()

    async def __aiter__(self):
        yield f"data: {json.dumps(piece('first'))}\n\n".encode()
        await self.release.wait()

    async def aclose(self):
        self.release.set()


async def test_cancelling_a_run_mid_stream_ends_its_text_and_the_run_is_cancelled():
    stream = Stalled()
    model = client(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream))
    async with Runner({"gw": model}) as runner:
        handle = await runner.start(agent(), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=True))
        text = handle.text()
        first = await asyncio.wait_for(anext(text), 10)
        handle.cancel()
        rest = await asyncio.wait_for(_drain(text), 10)
        result = await asyncio.wait_for(handle.result(), 10)
    assert first == TextDelta(turn=1, attempt=1, text="first") and rest == []
    assert result.status is RunStatus.CANCELLED
    # as an unstreamed call cancelled in flight: it may be billed, so the cost is unknown (F8)
    assert result.cost_usd is None and result.usage.prompt_tokens == 0 and stream.release.is_set()


async def _drain(iterator):
    return [d async for d in iterator]


async def test_cancelling_the_text_iteration_does_not_cancel_the_run():
    async with Runner({"gw": client(lambda r: events(piece("a"), piece("b", finish_reason="stop")))}) as runner:
        handle = await runner.start(agent(), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=True))
        reader = asyncio.ensure_future(_drain(handle.text()))
        await asyncio.sleep(0)
        reader.cancel()
        result = await handle.result()
    assert result.status is RunStatus.COMPLETED and result.output == "ab"
    assert [d.text for d in [d async for d in handle.text()]] == ["a", "b"]


# --- M70 review F6: who streams ----------------------------------------------------------------------


def tool_answer(name, stream, prompt=9):
    call = {"index": 0, "id": f"c-{name}", "function": {"name": name, "arguments": "{}"}}
    usage = {"prompt_tokens": prompt, "completion_tokens": 3, "total_tokens": prompt + 3}
    if stream:
        return events({"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]},
                      {"choices": [], "usage": usage})
    return httpx.Response(200, json={"id": "s", "usage": usage, "choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, "tool_calls": [{**call, "type": "function"}]}}]})


def text_answer(text, stream):
    if stream:
        return events(piece(text[:2]), piece(text[2:], finish_reason="stop"))
    return httpx.Response(200, json=completion(text))


async def test_a_tool_and_the_child_run_it_starts_see_no_callback_and_stream_nothing():
    """The callback is set around the turn call only and reset after it (mutant B); a child run is
    driven by Runner.run, so it streams nothing whatever its config says."""
    seen, inside, holder = [], {}, {}

    def handler(request):
        body = json.loads(request.content)
        child = "CHILD" in json.dumps(body["messages"])
        seen.append(("child" if child else "parent", body.get("stream")))
        if child or body["messages"][-1]["role"] == "tool":
            return text_answer("child answer" if child else "parent answer", body.get("stream"))
        return tool_answer("spawn", body.get("stream"))

    async def spawn():
        inside["callback"] = TEXT_DELTAS.get()
        child = AgentSpec(id="child", instructions="CHILD. Answer.", preferred_model="gw:openai.gpt-4o-mini",
                          tool_profile=())
        return (await holder["runner"].run(child, "sub task", RunConfig(tenant_id=TENANT, project_id=PROJECT,
                                                                         stream_text=True))).output

    tool = Tool(spec=ToolSpec(name="spawn", description="Run a child.", input_schema={"type": "object"}), fn=spawn)
    async with Runner({"gw": client(handler)}, tools=[tool]) as runner:
        holder["runner"] = runner
        handle = await runner.start(agent(("spawn",)), "go", RunConfig(tenant_id=TENANT, project_id=PROJECT,
                                                                       stream_text=True))
        deltas = [d async for d in handle.text()]
        result = await handle.result()
    assert result.status is RunStatus.COMPLETED and result.output == "parent answer"
    assert inside == {"callback": None}
    assert seen == [("parent", True), ("child", None), ("parent", True)], seen
    assert [d.turn for d in deltas] == [2, 2] and "".join(d.text for d in deltas) == "parent answer"


async def test_a_compaction_call_in_a_streaming_run_streams_nothing():
    """P6-D48 (mutant D): only the turn call gets the callback."""
    from agentsdk.context_policy import ContextPolicy

    seen, turns_made = [], []

    def handler(request):
        body = json.loads(request.content)
        compaction = "You compact" in json.dumps(body["messages"])
        seen.append(("compaction" if compaction else "turn", body.get("stream")))
        if compaction:
            return text_answer("a summary of what came before", body.get("stream"))
        turns_made.append(1)
        return tool_answer("read", body.get("stream"), prompt=900) if len(turns_made) <= 4 else \
            text_answer("final answer", body.get("stream"))

    read = Tool(spec=ToolSpec(name="read", description="Read.", input_schema={"type": "object"}),
                fn=lambda: "lorem ipsum " * 150)
    async with Runner({"gw": client(handler)}, tools=[read]) as runner:
        handle = await runner.start(agent(("read",)), "go", RunConfig(
            tenant_id=TENANT, project_id=PROJECT, stream_text=True,
            context_policy=ContextPolicy(context_window=1000, keep_recent_turns=1)))
        deltas = [d async for d in handle.text()]
        result = await handle.result()
    assert result.status is RunStatus.COMPLETED and result.output == "final answer"
    compactions = [flag for who, flag in seen if who == "compaction"]
    assert compactions and set(compactions) == {None}, seen  # the test reached a compaction, unstreamed
    assert {flag for who, flag in seen if who == "turn"} == {True}
    assert "".join(d.text for d in deltas) == "final answer"


DSN = os.environ.get("DATABASE_URL")


@pytest.fixture
def m70_rows():
    yield
    if DSN:
        import psycopg

        from agentsdk.config import normalise_database_url

        with psycopg.connect(normalise_database_url(DSN), autocommit=True) as conn:
            ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = %s", (TENANT,))]
            for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
                conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (ids,))


class Held:
    """A model call that never returns: the process is killed during it."""

    def __init__(self):
        self.inside = asyncio.Event()

    async def send(self, request):
        self.inside.set()
        await asyncio.sleep(3600)


async def test_a_resumed_run_with_stream_text_yields_its_text_and_one_without_yields_none(m70_rows):
    """FR-220 on Runner.resume (mutant A): a run killed during its model call, resumed by another
    Runner whose client streams."""
    assert DSN, "DATABASE_URL is not set"
    from agentsdk import Persistence
    from agentsdk.config import normalise_database_url
    from agentsdk.errors import RunLeaseLost

    import psycopg

    dsn = normalise_database_url(DSN)
    spec = AgentSpec(id="m70-resume", instructions="Answer.", preferred_model="gw:openai.gpt-4o-mini",
                     tool_profile=())
    for stream_text in (True, False):
        config = RunConfig(tenant_id=TENANT, project_id=PROJECT, stream_text=stream_text)
        held = Held()
        first = Runner({"gw": held}, persistence=Persistence.postgres(dsn, create_schema=False), lease_seconds=5)
        handle = await first.start(spec, "go", config)
        await asyncio.wait_for(held.inside.wait(), 30)
        first._live[handle.run_id][1].lose("killed-by-test")
        with pytest.raises(RunLeaseLost):
            await asyncio.wait_for(handle.result(), 15)
        with psycopg.connect(dsn, autocommit=True) as conn:  # a dead process renews nothing
            conn.execute("UPDATE runs SET lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
                         (handle.run_id,))
        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content))
            return text_answer("resumed answer", bodies[-1].get("stream"))

        second = Runner({"gw": client(handler)}, persistence=Persistence.postgres(dsn, create_schema=False),
                        lease_seconds=5)
        async with second:
            resumed = await second.resume(handle.run_id, spec, config)
            deltas = [d async for d in resumed.text()]
            result = await resumed.result()
        await first.aclose()
        assert result.status is RunStatus.COMPLETED and result.output == "resumed answer", result
        assert [b.get("stream") for b in bodies] == [True if stream_text else None]
        assert "".join(d.text for d in deltas) == ("resumed answer" if stream_text else "")


# --- live, on the gateway's models ------------------------------------------------------------------


def test_the_gateway_is_configured():
    assert BASE_URL and API_KEY, "BASE_URL and MODEL_API_KEY are not set"


@pytest.mark.parametrize("model_id", ["openai.gpt-4o-mini", "bedrock.anthropic.claude-haiku-4-5"])
async def test_live_a_streaming_run_yields_pieces_that_join_to_its_output_and_accounts_as_unstreamed(model_id):
    model = OpenAICompatibleModelClient(base_url=BASE_URL, api_key=API_KEY, model=model_id, timeout=60.0)
    spec = AgentSpec(id="m70-live", instructions="Answer in three sentences.", preferred_model=f"gw:{model_id}",
                     tool_profile=())
    async with Runner({"gw": model}) as runner:
        handle = await runner.start(spec, "Describe the sea.", RunConfig(tenant_id=TENANT, project_id=PROJECT,
                                                                         stream_text=True))
        deltas = [d async for d in handle.text()]
        result = await handle.result()
        plain = await runner.run(spec, "Describe the sea.", RunConfig(tenant_id=TENANT, project_id=PROJECT))
    assert result.status is RunStatus.COMPLETED, (result.status, result.error)
    assert plain.status is RunStatus.COMPLETED, (plain.status, plain.error)
    assert len(deltas) > 1 and "".join(d.text for d in deltas) == result.output
    # AC-127 (review F7): the same accounting as the unstreamed run of the same prompt -- the same
    # prompt tokens, the answer's own completion tokens, and each run's cost priced the same way.
    for run in (result, plain):
        [called] = [e.payload for e in run.events if e.event_type == "ModelCalled"]
        assert run.usage.completion_tokens > 0 and called["usage"]["completion_tokens"] == run.usage.completion_tokens
    assert result.usage.prompt_tokens == plain.usage.prompt_tokens > 0
    price = PRICE_TABLE.get(model_id)
    if price is None:  # Haiku 4.5 is unpriced by design (prices.py): unknown both ways
        assert result.cost_usd is None and plain.cost_usd is None
    else:
        assert result.cost_usd == call_cost(result.usage, price) > 0
        assert plain.cost_usd == call_cost(plain.usage, price) > 0
