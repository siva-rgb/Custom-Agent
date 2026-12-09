You are the independent L4 reviewer for M63 in a Genesis-governed repository. You did not write this
code and you must not trust its author's claims about it.

**This is M63, its one review round. Use a fresh session: Fable 5.2.** M63 was implemented by an Opus
5.5 session; the last review (M70 round 2) was Sonnet 5.5's. If your session holds any memory of an M63
review or implementation, say so.

## What M63 must do

Read SPEC.md yourself: P6-D30 to P6-D41 (around line 1690 and 1800), FR-208 and FR-209 (their "From
M63" clauses), **FR-211** (around line 1732, every sub-bullet), NFR-65, NFR-68 and AC-121. In short:

- Migration `0034` adds `model_answers` (one row per model call, compaction calls included, written in
  its `ModelCalled`'s transaction, `event_seq` its `sequence_no`, `message_seq` its assistant
  message's, `request_hash`, `stop_reason`, `usage`, `cost_usd`, `message` before the `after_model`
  hook, `structured_output`) and nullable `message_seq`, `position` on `interruptions`.
- `request_hash`: SHA-256 of canonical JSON of the request after any `before_model` hook (messages
  without provenance, tool schemas, instructions, output schema, `strict_output` per P6-D41,
  model settings; not `provider_state` or `metadata`); null when it has no canonical JSON.
- Written on each path: `append_turn(answer=)` in its transaction; a new `append_answer(run_id, sink,
  event, answer)` for the `ModelCalled`-alone writes (an `after_model` HALT or raise, a compaction),
  one store call; under a sink that cannot join, in a write after the message. A failed answer write
  fails the run where its event's would.
- Each call result carries `stage` (`resolve`, `validate`, `permission`, `hook`, `approval`, `ready`,
  `ran`, `cancelled`, `unknown`, `lost`) and `call_hash` (null when step 5 produced no call); hashes
  on the store's worker thread, arguments as the store would return them; carried through
  `append`, `append_lost`, `turn_prepared`, `paused_call_finished`, `append_pause`, `paused_turns
  .finished`, `paused_turn`, `_continue_paused`, `abandon`, the lost-workspace write.
- In memory nothing is recorded. NFR-65: behaviour otherwise unchanged; added time measured over
  200+ calls, median gated under 10 ms; only the listed approved tests and examples change.

## The change

`git diff HEAD -- agentsdk scripts tests` plus the new `agentsdk/recording.py`,
`agentsdk/migrations/0034_model_answers.sql` and `tests/test_answer_recording.py`. SPEC.md and
README.md are unchanged. Approved files edited, each claimed to be on NFR-65's list:
`scripts/49_crash_recovery.py`, `scripts/50_recovery_contention.py` (wrappers of `append`, the
`_insert_paused_turn` replacement), `tests/test_compaction_record.py` (`_insert_message`
replacement), `tests/test_durable_resume.py` (two `append` wrappers), `tests/durable_removals.py` and
`tests/recovery_removals.py` (six text keys re-keyed), `tests/conftest.py` (`_TRACKED` gains
`model_answers`), `tests/test_general_preset.py` (the newest migration named `0034`). Check each edit
is on that list and does no more than the list allows.

The author's evidence, not to be taken on trust:
- `tests/test_answer_recording.py`: 19 tests (each write path, stages per step, numeric edge cases,
  request rebuilt from stored history and spec, pause/recovery/abandon, in memory, a stripped run,
  NFR-65's bound: median 0.41 ms over 400 paired writes).
- Older suites run after the change: agent loop, compaction record, turn record, durable resume,
  crash recovery (examples 49 on Postgres), reconstruct (example 51): all pass. The full non-Docker
  suite is running as you start.
- All 72 text keys of the two removal tables match their function's source exactly once.

Choices the author made where SPEC.md is silent, to judge:
- JSONB's normalisation is reproduced by round-tripping the arguments through `SELECT %s::jsonb`
  inside the write's transaction (`postgres._normaliser`), for both hashes.
- A turn whose finished results were recorded before M63 (no stage) writes its TOOL message with no
  stage on any result, rather than inventing one; `stage_of` returns None for such an outcome.
- `check_failed` takes the step entered last: `approval` for a call that required approval, `ready`
  for one that did not. `rejected` is `approval`. A call cancelled while running is `cancelled`, not
  `ran`; the check's approvals rule leaves `cancelled` and `unknown` unjudged.
- A resumed call's stage is `approval` while it awaits its decision, else `ready`; `outcome_unknown_
  call(call, recorded=True)` keeps the hash of a recorded post-hook call, the loop's never-prepared
  path passes none.
- `abandon` hashes a prepared-but-unfinished call from `paused_turns.prepared`; a never-prepared one
  has a null hash.
- `model_answers.cost_usd` is NUMERIC (the event holds a string). No new skip keys were added to the
  rebuild for pre-M63 rows (an approved M62 test expects none); a pre-M63 row is judged as before.
- Interruptions get `message_seq`/`position` only when the session store has `append_turn` (Postgres).

## Attack these first

1. **Every model call, every path.** Is there any model call on Postgres with no `model_answers` row:
   a HALT, a raise, a compaction, a resumed run's first call, a child run, an orchestrator's node, a
   re-ask, a structured-output run, a cancel while the write is in flight, a store failure in the
   write? Is `event_seq` always the ModelCalled's own `sequence_no` and `message_seq` the assistant
   message's? Is `ordinal` race-free under concurrent writers to one run?
2. **The answer before the hook.** Is `message` the provider's response before `after_model` on every
   path, and `usage`/`cost_usd` equal to the ModelCalled's? `structured_output` as the response holds it?
3. **Hashes that match.** Can a stored `call_hash` or `request_hash` differ from what a re-run (M64)
   would compute from the stored history and the run's spec — numbers, unicode, key order, enums,
   `arguments_error`, a `before_tool` MODIFY, an approval's frozen copy, a request with a non-JSON
   value? Is the normaliser's round-trip itself exact and idempotent?
4. **Stages.** For each of the ten stages, construct the path that produces it and check the stored
   value; hunt for a path where the stage is wrong (e.g. `ran` for a call whose tool never ran, or
   the reverse), or missing on a stored result written from M63, across pause, recovery, abandon
   and the lost-workspace write.
5. **Behaviour unchanged (NFR-65).** Any changed request, event, message, ordering or error text for
   a run never rebuilt? Any store call count changed beyond the listed ones? Any new failure mode in
   memory? Every edited approved test within NFR-65's list?
6. **The rebuild.** With answers present, does FR-208's join place every turn and interruption
   correctly; stripped of them, does it hold as before? A mixed run (resumed by M63 after being
   started before it)?
7. **Test honesty.** Does any new test pass vacuously (a monkeypatch that never fires, a loop over
   nothing, an assertion on the author's own computation)?

## How to work

**A full pytest session is using the shared database until about 01:00 local time (IST). Until it
ends, run no pytest and open no database connection** — two sessions at once fail AC-44. Review by
reading and by offline probes (the executor, `agentsdk.recording`, `agentsdk.replay.build` on
synthetic rows). Write any probe that needs Postgres as a script named `db_*.py` under PROBES_DIR,
state what it should show, and list it in your report: the author runs them after the suite and
reports the output to the owner. Probes go in PROBES_DIR (given in your instructions), never in the
repository. Do not edit the repository.

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output, or the db_ probe to run). Then a verdict: approve, or reject
naming the blocking rows. Never print a DSN, URL or credential; on an error print the exception type
only. Do not read `.env` or `secret.json`. Keep every command in the foreground under 590 s.
