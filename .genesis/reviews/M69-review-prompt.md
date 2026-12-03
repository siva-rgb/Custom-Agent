You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M69, its one review round. Use a fresh session: Sonnet 5.5.** M69 was implemented by an
Opus 5.5 session; M68's reviewer was Fable 5.2. If your session holds any memory of an M69 review or
implementation, say so and ask for a fresh one.

M69 is Phase 6 increment 3a's second milestone. It adds:
- `OpenAICompatibleModelClient(cache_prompts=True)`, on by default: `build_payload` writes the
  system message's content, and the content of the last wire message whose content is a non-empty
  string, as one text part carrying `"cache_control": {"type": "ephemeral"}` (FR-218);
- a refusal path: a 4xx naming `cache_control` on a marked request is retried once without markers
  inside the same `send`, and that client never marks again (FR-218);
- the ADR-12 harness's `--no-cache-prompts` and `--baseline` options, a "Cache and cost" section in
  its report, and a live rerun of all 42 tasks, 3 repetitions, both arms (FR-219). The new report is
  `evals/adr12/reports/adr12-comparison-2026-12-03.json` and `.md`.

**What you are judging** is whether M69 builds FR-218 and FR-219 as approved, whether AC-126 holds,
whether NFR-69 and NFR-70 hold, and whether every older test passes with only NFR-69's listed edits.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round. The owner chose one review round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as it stands**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. **SPEC.md changed once during M69**, with the owner's approval
(2026-12-03): NFR-69's list of approved test edits gained the `cache_prompts=False` line for the
client helpers of `tests/test_model_client.py` and `tests/test_honest_results.py`. `git diff HEAD
-- SPEC.md` shows exactly that change.

## The requirements, verbatim

- FR-218: **Cache markers** (M69, P6-D44, P6-D45). `OpenAICompatibleModelClient` gains
  `cache_prompts`, a keyword-only `bool`, default `True`, refused when not a `bool`. When it is
  `True`, `build_payload` writes the system message's content, and the content of the last wire
  message whose content is a non-empty string, as a list of one text part carrying
  `"cache_control": {"type": "ephemeral"}`. Nothing else changes: `ModelRequest`, hooks, stored
  messages, events, usage parsing and pricing are as before, and the cache tokens a response
  reports are costed by FR-30's classes. A prompt shorter than the model's minimum cacheable
  length is sent marked and is simply not cached. A 4xx whose text names `cache_control` is a
  refusal: the call is made once more without markers, inside the same `send`, and the client
  sends no marker again. A refusal is never a failed run.
- FR-219: **The measurement** (M69, P6-D46). The ADR-12 harness takes the client option, and
  `evals/adr12/reports/adr12-comparison-<date>.json` and `.md` record a run of all 42 tasks, 3
  repetitions, both arms, with markers on in this SDK's arm. The report adds each arm's total
  cache-read and cache-write tokens, and compares its totals with those of 2026-11-10.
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
- AC-126: FR-218 and FR-219: offline, a client with `cache_prompts` marks exactly the system
  message and the last message with text, and a client without it builds a payload equal, byte
  for byte, to that of M62's code for the same request. Live, on the gateway's model: a run of
  three turns whose prefix exceeds the model's minimum reports `cache_read_tokens` above 0 from
  its second call, and its cost uses the cache prices; and a request refused for its marker is
  sent again without one and the run completes. The comparison report of FR-219 exists.

## The change

`git diff HEAD` over: `agentsdk/providers/openai_compatible.py` (CRLF; keep it so), `evals/adr12/
run_comparison.py`, `evals/adr12/harness.py`, `evals/adr12/report.py`, `tests/test_model_client.py`,
`tests/test_honest_results.py`, `README.md`, `SPEC.md`; and the new `tests/test_prompt_caching.py`
and `evals/adr12/reports/adr12-comparison-2026-12-03.{json,md}`. This review is read-only: probes
go in a temporary directory outside the repository.

The author's evidence, which you must not take on trust:
- `tests/test_prompt_caching.py`: 17 tests, 4 of them live on the gateway.
- 11 mutants (P1 to P11), each one exact edit of the adapter, every one failed a named test.
- The live comparison: this SDK's arm $2.396 to $2.127 (-11.2%), cache-read tokens 0 to 525,219; the
  Claude arm $1.637 to $1.593. The author's reading: Haiku 4.5 caches only a prefix of 4096 tokens
  or more, and this SDK's prompts mostly fall under it (sandbox runs average about 2,700 prompt tokens
  a call and read 0% from cache; the Claude arm's about 7,000 and read 95%). Check that reading
  against the report's rows.
- The gateway accepts markers on both models, so the live refusal test puts a transport in front of
  the real gateway that refuses the first marked request only. Judge whether that meets AC-126's
  "a request refused for its marker is sent again without one and the run completes".

## Attack these first

1. **Marker placement.** Probe `build_payload` with: no instructions; a last message that is a tool
   result; an assistant message with tool calls and `None` content; an assistant message with `""`;
   a user message whose content is already a list (if any path produces one); a single system
   message. Exactly the system message and the last non-empty string content must be marked, and
   the request object must be unchanged.
2. **NFR-69's bytes.** With `cache_prompts=False`, is the payload byte-identical to HEAD's for the
   same request (with and without tools, schema, strict)? Compare against a `git archive HEAD` copy.
3. **The refusal.** Only a plain `ModelError` (a 4xx other than 429) naming `cache_control`, on a
   request that was marked, is a refusal. Probe a 429 and a 5xx naming it, a 4xx naming it on an
   unmarked client, and a refusal combined with a `response_format` refusal. Is the client's
   `_cache_prompts` shared across concurrent sends in a way that matters (a refusal racing a send
   already building its payload)?
4. **Child runs and delegation.** Do subagent clients get markers? Is any client constructed in
   `agentsdk/` (outside tests) with a different setting?
5. **Usage and cost.** The cache tokens a response reports are costed by FR-30's classes: check the
   gateway's real usage block shapes (OpenAI `prompt_tokens_details.cached_tokens`; Anthropic via
   the gateway `cache_read_input_tokens`, `cache_creation_input_tokens`) are read, and that a
   cache-write on an unpriced class leaves the cost unknown rather than understated.
6. **The report.** `arm_totals`, `_cache_section` and `_change`: is any total wrong when a row's
   count is missing? Does the baseline table compare like with like (same tasks, repetitions, price
   list)? Recompute the report's per-arm totals from its JSON rows.
7. **Test honesty.** Does any new test pass vacuously? Do the two edited helpers change anything
   beyond pinning `cache_prompts=False`?

## Report

A table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Do not edit the repository. Never print a DSN, URL or credential; on an error print the
exception type only. Do not read `.env` or `secret.json`. Run one pytest session at a time, never
the full suite. Live calls cost money: keep any live probe to a few small requests.
