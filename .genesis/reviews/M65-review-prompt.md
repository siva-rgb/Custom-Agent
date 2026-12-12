You are the independent L4 reviewer for M65 in a Genesis-governed repository. You did not write this
code and you must not trust its author's claims about it.

**This is M65, its one review round. Use a fresh session: Fable 5.2.** M65 was implemented by an Opus
5.5 session; the last review (M64) was Sonnet 5.5's. If your session holds any memory of an M65
review or implementation, say so.

## What M65 must do

Read SPEC.md yourself: P6-D33 to P6-D37 (around line 1690 to 1705), **FR-212** (around line 1744,
every sub-bullet, above all **Tool calls** and **Divergence**), FR-213 (line 1752), AC-122 (around
line 2626), NFR-66 and NFR-67. M64 built the model side and is committed (47b2be8); M65 is the
**tool side** and the rest of example 52's runs. In short:

- Each tool call goes through steps 1 to 5 as live (resolve, validate, permission, `before_tool`,
  then step 4: the tool's `needs_approval` runs, its `describe` does not). They decide only how far
  the call gets; no step 6 runs, no tool, MCP server, workspace or child run is touched.
- A stored stage of `cancelled`, `unknown` or `lost`: nothing of steps 1 to 5 is compared. A stored
  `ran` or `ready` requires the call to pass steps 1 to 5 and, if it needs approval, a recorded
  `approve`. A stored refusal stage requires the same stage. A stored `approval` with no
  interruption requires the call to need approval or its check to raise. A stored non-null
  `call_hash` is compared when the stored stage is `approval`, `ready` or `ran`.
- A call that needs approval is served its recorded decision, found by `message_seq` and position,
  standing decisions included, and **never waits**. The stored result enters history whatever the
  stage; `after_tool` does not run.
- Divergence, at the first of the subjects FR-212 lists, names the turn, the call's position and the
  subject; the result is `failed`, reason `diverged`.
- Example 52 records every FR-213 kind and re-runs each with no divergence and its recorded end,
  then makes each listed change one at a time.

## The change

`git diff HEAD` (all of it is M65's): `agentsdk/rerun.py`, `tests/test_replay.py`,
`scripts/52_replay.py`, `README.md`, and the `.genesis` records. SPEC.md is unchanged. **No approved
test or example is edited**: `tests/test_replay.py` and `scripts/52_replay.py` are M64's own files,
reopened by this task (both are in its gate); verify every other tracked file under `tests/` and
`scripts/` is unchanged by content (`git diff --stat HEAD -- tests scripts`), not by mtime.

The author's evidence, not to be taken on trust:
- `tests/test_replay.py`: 53 tests plus one Docker test. New in M65: calls refused at steps 1 to 3
  and by a hook; a changed permission (each way) or hook diverging at `stage`; a `before_tool`
  MODIFY diverging at `call`; approved/rejected and standing decisions served with no approval
  event and no wait; a tool that no longer needs approval, one that now needs it with no decision,
  a rejected call whose check now raises, and an interrupted call whose decision row was removed,
  each diverging at `approval`; a failed approval check served, and one that now passes diverging
  at `stage`; a run cancelled before a later call needing approval was prepared, ending as recorded
  with no hook run for that call.
- Example 52: 36 checks pass on Postgres with FakeProvider (27 at M64, +5 runs, +4 changes).
- `tests/test_replay.py`, `tests/test_reconstruct.py`, `tests/test_answer_recording.py`: 133 pass.
- 7 hand mutants of `compare_call` and `_UNJUDGED` each killed by a named test (stage check, hash
  check, approval on a passed call, approval on an interrupted call, every stage judged, a passed
  call may not need approval, no decision required on an interrupted call).

Choices the author made where SPEC.md is silent, to judge:
- **Unjudged stages run no step.** For a stored `cancelled`, `unknown` or `lost` call the re-run
  does not call `prepare` at all (M64 did), so no `before_tool` hook or `needs_approval` sees a call
  the live run may never have prepared. FR-212 says only that nothing is compared.
- **Subjects:** `stage`, `call` (the hash) and `approval`, checked in that order for one call.
- **A stored `ran`/`ready` whose call now reaches an approval check that raises** is accepted at
  the stage comparison and diverges at `approval` (it no longer needs approval cleanly).
- **The decision** is the last `tool_approval` interruption `build` placed on the call; any
  decision value other than `approve` on a passed call diverges; on a stored `approval` call any
  recorded decision (reject, expiry, cancel, standing) is served.
- No `ApprovalRequested`/`ApprovalDecided` event is emitted by a re-run.
- The order of steps 1 to 5 follows the record's calls in issue order, not batch by batch; the
  author holds this equal to live, since live prepares in issue order too.

## Attack these first

1. **Stage comparison exactness.** For each stored stage (`resolve`, `validate`, `permission`,
   `hook`, `approval` with and without an interruption, `ready`, `ran`, `cancelled`, `unknown`,
   `lost`) and each reachable outcome of `prepare`, is the result FR-212's? Hunt a mismatch accepted
   silently, or a match reported as a divergence.
2. **The hash.** Is `call_hash` recomputed from the same post-hook call the recording hashed
   (`state.call`, the approval copy, `_kept`), normalised as stored? A `before_tool` MODIFY, an
   unstorable argument, a call with `arguments_error`, a null stored hash.
3. **Decisions served, never waited for.** Approve, reject, expiry, cancel and standing decisions;
   a decision of another call (wrong position or message); an interruption with no decision; an
   input-request interruption (FR-133) on the same call. Can any re-run path wait, poll a store,
   or call `Runner.decide`?
4. **Nothing written, nothing called (NFR-66), on the new paths.** `prepare` on a replay registry
   (`describe=None`): can `needs_approval`, a hook's REQUIRE_APPROVAL, `_approval`, `_failed` or an
   event emission reach a real store, sink, tool, MCP client or provider?
5. **Divergence position and turn.** Is `Divergence.turn` the turn the call belongs to and
   `position` its index, for every new subject?
6. **Example 52 (FR-213, AC-122).** Does it record every kind FR-213 lists and make every change it
   lists? Is each witness real (the approvals really decided, the standing decision really the one
   that decided the second call, the step-2 refusal really a schema refusal)? Does the control run
   still make every count rise, and is the new tools' use counted?
7. **Test honesty.** Any M65 test passing vacuously; any mutant of `compare_call` that survives
   the full `tests/test_replay.py` (not a `-k` subset).

## How to work

No other pytest session is running; you may run pytest and example 52, **one session at a time**
(two at once fail AC-44 at teardown). Never run the full suite. Probes go in PROBES_DIR (given in
your instructions), never in the repository; use tenancy ids starting `SYN-m65r1` and remove only
the rows your probes created, by recorded ids. Do not edit the repository, and record nothing
through the Genesis CLI: the owner approves the independent-review gate.

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Never print a DSN, URL or credential; on an error print the exception type only. Do not read
`.env` or `secret.json`. Keep every command in the foreground under 590 s.
