You are the independent L4 reviewer for round 2 of M70 in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**Use a fresh session: Sonnet 5.5.** M70 was implemented by Opus 5.5; round 1 was reviewed by
Fable 5.2. If your session holds any memory of an M70 review or implementation, say so.

Round 1's brief, `.genesis/reviews/M70-review-prompt.md`, still holds: read it first, whole. Its
requirement quotes (FR-220, FR-221, NFR-69, NFR-70, AC-127), its description of the change, its
"Choices the author made" and its seven "Attack these first" items all apply to this round, and
SPEC.md still has not changed (`git diff HEAD -- SPEC.md` is empty).

Round 1 **rejected** on F1 and F2. The owner chose this second round before the gates. **The
previous round's findings are this round's contract**: the ledger below lists every one with what
was done. Check each row against the code and the tests yourself; a missing or false row is itself a
finding. Round 1's probe scripts are in PROBES_DIR (given in your instructions) under their round-1
names (`p1_assembly.py`, `p2_errors.py`, `p3_refusal.py`, `p45_who_streams_and_text.py`, ...): rerun
them, then attack the repairs with probes of your own.

## Ledger of round 1

| id | round 1 claim | what was done | pinned by (tests/test_streaming.py) |
|---|---|---|---|
| F1 blocking | `aiter_lines()` split on U+2028/U+2029/U+0085, failing the turn | `_read_chunks` now reads `_events(response)`, which splits bytes at LF only (a CR before it dropped) | `test_an_answer_holding_a_unicode_line_separator_is_read_whole` (5 separators) |
| F2 blocking | any 4xx containing "stream" was a refusal | `_NAMES_STREAM`, the word `stream` (letters and digits may not touch it; `stream_options` still matches) | `test_only_a_4xx_naming_stream_is_a_refusal` (the five round-1 texts added), `test_a_4xx_naming_stream_or_stream_options_is_a_refusal` |
| F3 | content `""` became `None` | `_Assembled.pieces` is None until a choice carries content, even `""`; the Haiku tool-call expected body now has `content: ""` (as the gateway's unstreamed answer, round 1's live probe) | `test_empty_content_stays_empty_and_absent_content_stays_absent`, the recorded-stream test |
| F4 | a 2xx that is not SSE was "cut off" | `_streamed` reads a 2xx whose content-type is not `text/event-stream` with `_body` (split out of `_post`), as an unstreamed answer, one delta | `test_a_2xx_that_is_not_an_event_stream_is_read_as_an_unstreamed_answer` |
| F5 | a stream with no choice was an empty answer | `_Assembled.body()` gives `choices: []` when no chunk held choice 0, so `_parse` raises "no choices" | `test_a_stream_with_no_choice_is_a_model_error_as_unstreamed` |
| F6 | no test of resume wiring, the reset, compaction, child runs, closing | five tests added | `test_a_resumed_run_with_stream_text_yields_its_text_and_one_without_yields_none` (Postgres), `test_a_tool_and_the_child_run_it_starts_see_no_callback_and_stream_nothing`, `test_a_compaction_call_in_a_streaming_run_streams_nothing`, `test_the_stream_is_closed_and_a_failed_close_after_the_end_loses_nothing` |
| F7 | the live test ran no unstreamed run | it now runs the same prompt unstreamed and compares prompt tokens and how each cost is priced (Haiku: unknown both ways) | `test_live_a_streaming_run_yields_pieces_that_join_to_its_output_and_accounts_as_unstreamed` |
| F8 | the cancel test did not assert unknown usage | asserts `cost_usd is None`, zero usage, the stream closed | `test_cancelling_a_run_mid_stream_ends_its_text_and_the_run_is_cancelled` |
| F9a | empty `data:`, two `data:` lines, a BOM | SSE parsing per the format: data lines joined with LF, empty events skipped, a leading BOM dropped; a last `[DONE]` with no blank line accepted | `test_the_event_format_is_read_as_the_sse_format_says` |
| F9b | `index: null` dropped | a null or absent index is choice 0 | same test |
| F9c | object arguments became a repr | non-string arguments are `json.dumps`ed | `test_object_arguments_list_content_and_a_name_in_pieces_are_read_as_unstreamed` |
| F9d | list content was a ModelError | serialised as `_parse` does | same test |
| F9e | a name in two pieces kept the first | a piece equal to the name held is a repeat; any other is appended (same for the id) | same test, and `test_a_call_id_and_name_sent_again_are_taken_once_and_another_choice_is_not_this_answer` |
| F9f | non-UTF-8 accepted with U+FFFD | strict UTF-8 per event: a ModelError | `test_text_that_is_not_utf8_is_a_model_error_as_unstreamed` |
| F9g | `aclose()` raising after `[DONE]` lost the answer | the stream's close is guarded | `test_the_stream_is_closed_and_a_failed_close_after_the_end_loses_nothing` |
| (README) | `stream_options` refusal worth a line | the README row names it, and the non-streamed fallback | — |

Not changed, by choice: the unstreamed path's own `aclose()` failure after a read (round 1's probe
shows it raising there too) is HEAD's behaviour, outside M70. A 64 MB single line is buffered whole,
as an unstreamed body is.

The author's evidence, not to be trusted: `tests/test_streaming.py` 63 passed (live included); 25
mutants (S1-S16, round 1's A-D with current anchors, N2-N6), every one failed a named test; the
round-1 probes `p1_assembly.py` gives 0 DIFFERENT, `p3_refusal.py` shows the five non-refusals
raising after one call; seven older suites plus the new file: 674 passed.

## Attack these first (round 2)

1. **`_events`** (`agentsdk/providers/openai_compatible.py`): a block boundary inside a CRLF, inside a
   multi-byte UTF-8 character, inside `[DONE]`; `data:[DONE]` with trailing spaces; a stream that
   ends with a partial line or with pending data that is not `[DONE]` (must be cut off, not
   malformed); `event:`/`id:`/`retry:` fields; a line that is only `\r`.
2. **The refusal regex**: texts naming `"stream"` in quotes, `stream=true`, `Stream`, `streams`,
   `stream_options.include_usage`, `x-stream`, and a 4xx JSON body whose `error.message` is absent.
3. **The non-SSE fallback**: content-type absent, `text/event-stream; charset=utf-8`, uppercase, a
   JSON body labelled `text/event-stream`, and an SSE body labelled `application/json`.
4. **`_Assembled` name and id rule**: can it now corrupt a real provider's shape (the two
   recordings, or a name repeated after its arguments began)?
5. Round 1's seven items again, briefly, on the repaired code.

## Report

As round 1: a "probed: ..." or "not probed" line per item above and per ledger row (say whether the
row is true), then a findings table (id, severity blocking / should-fix / nit, file:line, claim,
probe and output), then a verdict. Save every probe under PROBES_DIR with an `r2_` prefix. Do not
edit the repository. Never print a DSN, URL or credential; on an error print the exception type
only. Do not read `.env` or `secret.json`. One pytest session at a time, never the full suite,
every command in the foreground under 590 s. A few small live requests at most.
