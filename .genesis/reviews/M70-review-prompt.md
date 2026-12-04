You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M70, its one review round. Use a fresh session: Fable 5.2.** M70 was implemented by an
Opus 5.5 session; M69's reviewer was Sonnet 5.5 and M68's Fable 5.2. If your session holds any
memory of an M70 review or implementation, say so and ask for a fresh one.

M70 is Phase 6 increment 3a's third and last milestone. It adds token streaming as a side channel
(P6-D47, P6-D48 in SPEC.md's Phase 6 decision table):
- `RunConfig.stream_text` (bool, default False) and the public frozen `TextDelta(turn, attempt,
  text)`, exported from `agentsdk`;
- `RunHandle.text()`, an async iterator of the run's deltas from its first, ending when the run
  ends. `Runner.start` wires it (`RunControl.on_text = handle._delta`) only when `stream_text` is
  set; `Runner.run` goes through `_start(..., streams=False)`, so it streams nothing; `Runner.resume`
  wires it when its config sets `stream_text`;
- `agentsdk.model.TEXT_DELTAS`, a context variable the loop sets only around its turn call to
  `ModelClient.send` (not a compaction's), holding `(attempt, text) -> None`;
- in `OpenAICompatibleModelClient`: `_open` (send and classify the status, split out of `_post`),
  `_streamed` (one streamed HTTP call, a new attempt; the `stream` refusal), `_read_chunks` (the SSE
  reader) and `_Assembled` (chunks into the body `_parse` reads).

**What you are judging** is whether M70 builds FR-220 and FR-221 as approved, whether AC-127 holds,
whether NFR-69 and NFR-70 hold, and whether every older test passes unchanged.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round. The owner chose one review round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as it stands**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. SPEC.md did not change during M70 (`git diff HEAD -- SPEC.md` is empty).

## The requirements, verbatim

- FR-220: **Text deltas** (M70, P6-D47, P6-D48). `RunConfig.stream_text`, a `bool`, default
  `False`, refused at construction when not a `bool`. `RunHandle.text()` returns an async
  iterator of `TextDelta`, a public frozen type with `turn` (the loop's turn number), `attempt`
  (1 and up: a call the client retries starts again at the next attempt) and `text` (a non-empty
  `str`). Like `events()`, it yields every delta from the run's first, whenever it is called, then
  each new one, and ends when the run ends; cancelling it does not cancel the run. A run with
  `stream_text` off, a run driven by `Runner.run`, and a run whose client does not stream yield
  none. Deltas are what the model sent, before the `after_model` hook; the turn's answer is what
  `RunResult`, `ModelCalled` and the stored messages hold. A cancelled or failed call's deltas are
  not an answer.
- FR-221: **The streamed wire** (M70). While the context variable holds a callback,
  `OpenAICompatibleModelClient` sends `"stream": true` and `"stream_options": {"include_usage":
  true}`, reads the server-sent events, calls the callback with each piece of `delta.content`,
  and assembles from the chunks the body `_parse` reads today: the content, each tool call by
  `index` (id, name and arguments joined), the finish reason, the usage chunk and the response
  id. Every error class is as for an unstreamed call (FR-33), a stream cut before its end is
  `ModelProviderUnavailable`, and a malformed chunk is a `ModelError`. A 4xx whose text names
  `stream` is a refusal: the call is made once more unstreamed, the client never streams again,
  and the whole content reaches the callback as one delta. With no callback, the client sends
  what it sends today.
- NFR-69: A run whose config sets neither `strict_output` nor `stream_text`, on a client
  constructed with `cache_prompts=False`, sends the same request bytes and behaves as before M68;
  `RunResult` only gains `structured`. With markers on, only the marked contents' shape changes,
  and every response is read and recorded as before. Approved tests change only as follows: each
  request recorded in `tests/fixtures/nfr29_ungated_plan.json` gains `"strict_output": false`, the
  `ModelRequest` field FR-217 adds, which is not sent; and the client helpers of
  `tests/test_model_client.py` and `tests/test_honest_results.py` are constructed with
  `cache_prompts=False`, so their byte-for-byte payload checks keep pinning M62's unmarked
  payload (M69, owner approval 2026-12-03).
- NFR-70: Phase 6's increment 3a adds no runtime dependency (NFR-6), no migration and no stored
  column; the one stored addition is FR-216's `output_contract` in a schema run's `RunStarted`
  payload. A marker carries nothing but the message content already sent. A text delta is never
  stored, written to an event sink or exported, and never carries a credential (FR-33's scrub
  applies to each piece before the callback sees it).
- AC-127: FR-220 and FR-221, offline with an HTTP transport replaying recorded server-sent
  events: a streamed text answer and a streamed parallel tool-call answer each produce the same
  `ModelResponse` as their unstreamed bodies; the deltas joined equal the content; a retried call
  shows a new `attempt`; a cut stream, a malformed chunk and a refused `stream` each behave as
  FR-221 says; cancelling a run mid-stream ends its `text()` iterator and leaves the run
  `cancelled` as today; a run without `stream_text` streams nothing and sends no `stream` field.
  Live, on the gateway's model: a run with `stream_text` yields more than one delta, their join
  equals `RunResult.output`, and its usage and cost equal an unstreamed run's accounting.

## The change

`git diff HEAD` over: `agentsdk/providers/openai_compatible.py` and `agentsdk/loop.py` (both CRLF),
`agentsdk/api.py`, `agentsdk/handle.py`, `agentsdk/model.py`, `agentsdk/__init__.py`, `README.md`;
and the new `tests/test_streaming.py` and `tests/fixtures/m70_sse.json`. No approved test changed.
This review is read-only: probes go in a temporary directory outside the repository.

The author's evidence, which you must not take on trust:
- `tests/test_streaming.py`: 31 tests: 28 offline, 3 live (two runs on the gateway, one check that it is configured).
- `tests/fixtures/m70_sse.json`: SSE recorded from the gateway on 2026-12-03, a text answer and a
  parallel tool-call answer on `openai.gpt-4o-mini` and `bedrock.anthropic.claude-haiku-4-5`. The
  expected unstreamed bodies are written out by hand in the test from the recordings.
- 16 mutants (S1 to S16), each one exact edit, every one failed a named test.
- Six older suites touching the changed modules (model client, run handles, agent loop, honest
  results, prompt caching, structured output): 611 passed.

Choices the author made where SPEC.md is silent, to judge:
- After a `stream` refusal the client never streams again; on every later turn call of a streaming
  run it still passes the whole content to the callback as one delta, so `text()` keeps showing the
  answers. FR-221 states the one delta only for the refused call itself.
- `attempt` counts every HTTP call within one `send`: a retry, the `stream` refusal's re-send, and the
  re-sends of the `cache_control` and `response_format` refusals each start a new attempt.
- The end of a stream is `data: [DONE]`; a stream that closes without it is `ModelProviderUnavailable`
  even after a `finish_reason` and usage.
- A `stream` refusal is recognised only on the status line (inside `_open`); an error chunk inside a
  2xx stream is a `ModelError` and never a refusal.
- Scrubbing is per chunk (NFR-70's words). A credential split across two chunks is not redacted in
  the pieces; the assembled answer is scrubbed whole by `_parse`. README declares this.

## Attack these first

1. **Same response, streamed or not.** For each recording, does `_Assembled` give the body an
   unstreamed call returns? Probe content `""` against `None`, a tool call whose id or name repeats
   or arrives late, interleaved tool-call indexes, a usage chunk with `choices: []`, a chunk with no
   `id`, `finish_reason` on a later chunk than the last content. Compare the stored `ModelCalled`,
   messages and `RunResult` of a streamed and an unstreamed run.
2. **Error classes (FR-33).** Every failure must leave `send` as an `AgentSDKError`: a reset mid-
   stream, a read timeout mid-stream, a non-UTF-8 line, a `data:` line with no space, a 2xx with a
   JSON (not SSE) body while streaming was asked, an enormous single line. A cut stream is
   `ModelProviderUnavailable`; a malformed chunk a `ModelError`. Are timeouts mid-stream retried as
   FR-15 says, and do their deltas then carry a new `attempt`?
3. **The refusal.** Only a plain `ModelError` from the status line naming `stream`. Probe a 429 and
   a 5xx naming it, a 4xx naming `stream_options` only, a `stream` refusal combined with a
   `cache_control` or `response_format` refusal, and concurrent sends on one client racing the
   refusal.
4. **Who streams.** Only a top-level run from `Runner.start` (or `resume`) with `stream_text`. Check
   that a child run (delegation, subagent pool), a compaction call, a `Runner.run` run and an
   orchestrator's runs stream nothing, and that `TEXT_DELTAS` cannot leak into a task created while
   it is set (anything `send` spawns, or a tool).
5. **`text()` semantics.** From the first delta whenever called; several readers at once; a reader
   on another event loop or thread (as `events()` supports); ends after the run ends, including a
   failed run, a cancelled run, a run whose terminal event cannot be written, and a resumed run's
   handle; cancelling the reader leaves the run running. Cancelling the run mid-stream must leave it
   `cancelled` with its usage unknown, as an unstreamed call cancelled in flight.
6. **NFR-69 and NFR-70.** With `stream_text` off and `cache_prompts=False`, is every request
   byte-identical to HEAD's? Compare against a `git archive HEAD` copy. Is a delta ever stored,
   emitted to an event sink, exported to telemetry, or logged?
7. **Test honesty.** Does any new test pass vacuously? Is the cancel test really cancelling
   mid-stream? Are the hand-written expected bodies really independent of the code under test?

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Save every probe script you run under PROBES_DIR (given in your instructions) so the author
can rerun it. Do not edit the repository. Never print a DSN, URL or credential; on an error print
the exception type only. Do not read `.env` or `secret.json`. Run one pytest session at a time,
never the full suite, and keep every command in the foreground under 590 s. Live calls cost money:
keep any live probe to a few small requests.
