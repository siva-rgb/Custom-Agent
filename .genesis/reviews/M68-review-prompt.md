You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M68, its one review round. Use a fresh session: Fable 5.2.** M68 was implemented by an
Opus 5.5 session; the previous milestone's last reviewer was Sonnet 5.5. If your session holds any
memory of an M68 review or implementation, say so and ask for a fresh one.

M68 opens Phase 6 increment 3a (structured output, prompt caching, token streaming). It adds:
- `RunResult.structured`: the parsed answer of a completed run with an `output_schema` (FR-216);
- `RunConfig.strict_output`: asks the provider to constrain its answer to the schema, carried on
  `ModelRequest`, sent as `"strict": true` inside `response_format.json_schema`, refused and retried
  like any `response_format` (FR-217);
- an `output_contract` (schema SHA-256 and strict flag) in a schema run's `RunStarted` payload, and a
  resume that refuses `mismatch: output_schema` when the contract differs (FR-216, amended).

**What you are judging** is whether M68 builds FR-216 and FR-217 as approved, whether AC-125 holds,
whether NFR-69 and NFR-70 hold, and whether every older test passes with only NFR-69's listed edit.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round. The owner chose one review round for M68.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as it stands**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. **SPEC.md changed once during M68**, with the owner's approval
(2026-12-02, after the first gate run): FR-216 gained its resume sentences, NFR-69 its listed
fixture edit, and NFR-70 now says "no stored column" and names `output_contract` as the one stored
addition. `git diff HEAD -- SPEC.md` shows the whole increment-3a section, which is new this
milestone.

## The requirements, verbatim

- FR-216: **The structured result** (M68, P6-D42). `RunResult` gains `structured`, default `None`.
  For a run whose config sets `output_schema` and that ends `completed`, it is the JSON document
  `output` parses to, which FR-71 has already validated; otherwise `None`, a run with no schema
  and a run that ends any other way included. Every path that returns a `RunResult` sets it:
  `run`, a handle's result, `resume` and recovery. It is derived from `output` and is not stored.
  A run whose config sets `output_schema` records in its `RunStarted` payload an `output_contract`:
  the SHA-256 of the schema as canonical JSON (keys sorted) and its `strict_output`. `resume`
  refuses `mismatch: output_schema` when the resuming config's contract differs from the one
  recorded, a schema added or dropped included; a run started before M68 recorded none, so it
  resumes only without a schema (owner decision, 2026-12-02).
- FR-217: **Strict output** (M68, P6-D43). `RunConfig.strict_output`, a `bool`, default `False`,
  refused at construction by field name as FR-79 refuses `output_schema`: a value that is not a
  `bool`, and `True` with no `output_schema`. It is carried on `ModelRequest` beside
  `output_schema`. When it is `True`, the `json_schema` that `build_payload` sends carries
  `"strict": true`. A provider that refuses it is handled as a refused `response_format` is
  today: the call is made once more without `response_format`, and the instructions and FR-71's
  re-ask still govern.
- NFR-69: A run whose config sets neither `strict_output` nor `stream_text`, on a client
  constructed with `cache_prompts=False`, sends the same request bytes and behaves as before M68;
  `RunResult` only gains `structured`. With markers on, only the marked contents' shape changes,
  and every response is read and recorded as before. Approved tests change only as follows: each
  request recorded in `tests/fixtures/nfr29_ungated_plan.json` gains `"strict_output": false`, the
  `ModelRequest` field FR-217 adds, which is not sent.
- NFR-70: Phase 6's increment 3a adds no runtime dependency (NFR-6), no migration and no stored
  column; the one stored addition is FR-216's `output_contract` in a schema run's `RunStarted`
  payload. A marker carries nothing but the message content already sent. A text delta is never
  stored, written to an event sink or exported, and never carries a credential (FR-33's scrub
  applies to each piece before the callback sees it).
- AC-125: FR-216 and FR-217, offline with `FakeProvider`: a completed run with a schema has
  `structured` equal to its parsed `output`; a run with no schema, a run failed
  `output_contract_violation`, and a cancelled run have `None`; each path that returns a
  `RunResult` is covered. `strict_output` puts `"strict": true` in the payload, a refused strict
  schema is retried without `response_format` and still validated, and each invalid
  `strict_output` is refused by field name. Live, on the gateway's model: a schema run with
  `strict_output` ends `completed` with `structured` set.

## The change

`git diff HEAD` over: `agentsdk/api.py`, `agentsdk/context.py`, `agentsdk/loop.py`,
`agentsdk/model.py`, `agentsdk/postgres.py`, `agentsdk/providers/openai_compatible.py`,
`tests/fixtures/nfr29_ungated_plan.json`, `SPEC.md`; and the new `tests/test_structured_output.py`.
Line endings: `loop.py`, `context.py` and `openai_compatible.py` are CRLF; keep them so if you edit
(you should not need to edit anything: this review is read-only, and probes go in a temporary
directory outside the repository).

The author's evidence, which you must not take on trust:
- `tests/test_structured_output.py`: 19 tests, 2 of them live on the gateway's two models.
- 16 mutants, each one exact edit, every one failed a named test: S1 to S6 (strict carried and
  refused), R1 to R4 (`structured` on each path), C1 to C6 (the contract recorded, read, compared,
  key-order-free, absent without a schema).
- The first gate run (before the resume fix) hit its 6-hour bound at 75% with 4 failures, all the
  NFR-29 fixture now listed in NFR-69; the machine was loaded by an unrelated process.

## Attack these first

1. **Every `RunResult` path.** FR-216 says every path that returns a `RunResult` sets `structured`:
   `run`, a handle's result, `resume`, recovery. Find every construction of `RunResult` in
   `agentsdk/` and say, for each, whether it can carry a completed schema run's answer and whether
   it sets the field. `abandon` returns no completed run; confirm that.
2. **The child path.** An orchestrator's node runs a child with an `output_schema` from its pool.
   Does its result carry `structured`, and does a child's `RunStarted` now carry `output_contract`?
   Is anything (a stored child result, a parent's read of it, the fixture) changed by that?
3. **Resume comparison.** `_resume_mismatch` compares `_output_contract(config)` with the stored
   payload's `output_contract`. Probe: a schema whose JSON differs only in key order; a schema with
   non-ASCII text; a stored value read back from jsonb (types and key order); a run with
   `output_contract` explicitly `null`. Is the refusal ordered correctly against the other
   mismatch fields, and does any refusal write a row?
4. **The resume state query.** `PostgresRunStore.resume_state` gained a correlated subquery on
   `run_events`, and its manifest slice changed from `row[15:]` to `row[15:-1]`. Check the slice,
   the subquery's cost on a run with many events (is there an index on `(run_id, event_type)`?),
   and that tenancy is still enforced (NFR-63).
5. **NFR-69's "same request bytes".** With `strict_output=False`, is the payload byte-identical to
   before M68? Compare `build_payload` on HEAD and on the working tree for requests with and
   without a schema.
6. **The refusal path for strict.** FR-217 says a refused strict schema is handled like any refused
   `response_format`. Read the adapter's refusal detection: does a 4xx that names `strict` (not
   `response_format` or `json_schema`) get recognised?
7. **Test honesty.** For each new test, is the state it claims to guard actually reached (for
   example, does the "resumed" control really resume, and does the pre-M68 test really strip the
   key)? Does any test pass vacuously?

## Report

A table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Do not edit the repository; do not write to the database outside a tenant named
`SYN-m68-review`, and delete only that tenant's rows. Never print a DSN or a credential; on a
database error print the exception type only. Do not read `.env` or `secret.json`. Run one pytest
session at a time.
