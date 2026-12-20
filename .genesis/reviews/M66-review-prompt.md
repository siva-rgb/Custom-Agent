You are the independent L4 reviewer for M66 in a Genesis-governed repository. You did not write this
code and you must not trust its author's claims about it.

**This is M66, its one review round. Use a fresh session: Sonnet 5.5.** M66 was implemented by an Opus
5.5 session; the last review (M65) was Fable 5.2's. If your session holds any memory of an M66
review or implementation, say so.

## What M66 must do

Read SPEC.md yourself: P6-D33, P6-D40 (around line 1697 to 1704), **FR-212** (around line 1744, for
the re-run it extends), **FR-214** (around line 1756, every sub-bullet), FR-197's rebuild of a resumed
run's budget (`Runner._rebuilt` in `agentsdk/api.py`), FR-204's lost-workspace notice
(`AgentLoop._record_lost` in `agentsdk/loop.py`), AC-123 (around line 2627), NFR-66 and NFR-67. M64
and M65 built the re-run and are committed (47b2be8, aeb6ee4). In short, M66 re-runs a compacted,
recovered, abandoned or delegating run as one continuous run:

- At each stored `RunResumed` the re-run resets what a resume resets: the compactor and its counters,
  and the schema re-ask count. The lost-workspace notice is appended once at its stored position in
  its gap, after the gap's TOOL message or re-ask, before the next model call. Whether a re-ask follows
  a `RunResumed` is taken from the record, declared. No recovery logic runs: recovered results are
  served as stored.
- A compaction answer with no `ContextCompacted` between its `ModelCalled` and the next `RunResumed`
  was cut off (crash point (h)): it is skipped in `ordinal` order, its spend charged as FR-204 charged
  it.
- Compaction runs as live against the in-memory artifact store; its summary is the recorded answer.
- A delegating run: `delegate_task`'s result is served as stored; each child's recorded spend (its
  `ModelCalled` usage and cost, its `WorkspaceCommandEnded` costs), its descendants' with it, is
  charged to the parent's budget at the call whose stored result names the child, as FR-197's rebuild
  charges descendants; a child no stored result names is charged at the next stored `RunResumed` or at
  the end of its turn. A null child cost makes the USD spend unknown.
- Example 52 adds the runs and the three changes FR-214's last bullet lists.

## The change

`git diff HEAD` (all of it is M66's): `agentsdk/rerun.py`, `scripts/52_replay.py`,
`tests/test_replay.py` (the example's check count, 36 to 60, and its timeout), the new
`tests/test_replay_recovered.py`, `README.md`, and the `.genesis` records. SPEC.md is unchanged.
`agentsdk/loop.py`, `api.py`, `postgres.py` and `replay.py` are unchanged. **No approved test or
example is edited**: `tests/test_replay.py` and `scripts/52_replay.py` are M64/M65's own files,
reopened by this task (both run in its gates); `scripts/49_crash_recovery.py` and
`scripts/51_reconstruct.py` are reused, not edited. Verify every other tracked file under `tests/`
and `scripts/` is unchanged by content (`git diff --stat HEAD -- tests scripts`), not by mtime.

The author's evidence, not to be taken on trust:
- `tests/test_replay_recovered.py`, 10 tests, about 15 s: a run killed in a model call, and a hook
  seen only after its resume diverging there; the re-ask count reset at a resume (a re-ask on both
  sides of a kill); a re-ask written after the resume (the run's end decided again by its resume);
  a compacted run and its raised threshold; crash point (h), its cut-off answer skipped and charged (a
  ceiling the run reaches only with that answer's cost stops the re-run before its last call); a run
  killed after its compaction compacting again; the lost-workspace notice; a stop that depends on a
  child's spend, and the budget raised; a child no stored result names charged at the end of its turn;
  a descendant below a child read with it, and another tenancy reading nothing.
- Example 52: 60 checks on Postgres with FakeProvider (36 at M65, + 21 M66 runs re-run unchanged,
  + 3 changes). Its M66 runs are built by example 49's own processes, killed at its crash points.
- 16 hand mutants of the new code (each reset, the notice, the skip and its charge, both crossing
  points, each child charge, the descendant read, the tenancy filter), each killed by the test aimed
  at it, run against `tests/test_replay_recovered.py` alone.

Choices the author made where SPEC.md is silent, to judge:
- **Where a `RunResumed` is crossed.** At the start of each loop turn (through the loop's
  `tools_refresh` hook, which runs before the compaction check), and after a compaction; after a
  crossing there, the re-run checks the reset compactor again and compacts if it is due, as the
  resumed run's turn did. The compactor is reset in place (`__init__` on the same object), since the
  loop holds it in a local.
- **Whether a re-ask follows the `RunResumed`** is read from the record's clocks: the gap's re-ask
  `messages.created_at` against the `RunResumed`'s `run_events.timestamp`. A re-ask written after it
  counts (the resume re-asked); one written before it does not (the count is reset). After a turn a
  `RunResumed` follows, with an output schema, whether the loop re-asks is taken from the record: it
  re-asks if the gap holds a re-ask, and otherwise decides as with its one re-ask spent.
- **The notice** is placed by position: at a crossing, each stored USER message equal to FR-204's
  notice at the next position of the re-run's history is appended. The re-run's history is taken to
  mirror the stored messages one for one.
- **A child no stored result names** is paired, in the children's start order, with the
  `delegate_task` calls whose stored result names no child, in record order; extra children go to the
  last such call, and with none to the first turn. It is charged at the end of that call's turn, before
  the next model call, which the author holds equal to "the next stored `RunResumed`" since no budget
  check falls between them.
- **What is read beside the record** (`_beside`): the children's tree and spend, the messages' write
  times and the `RunResumed` times, in one `REPEATABLE READ, READ ONLY` transaction of its own, scoped
  to the caller's tenancy, after `run_record`'s.
- **Example 52's M66 runs** are built on FakeProvider even under `--docker`; example 49's `input` and
  `mcp` points are left out (their runs offer an MCP tool and are refused `mcp`); `before-task` leaves
  no run. Its owner processes are example 52 itself in a hidden `--owner` mode that sets example 49's
  agent, Runner, config and kill points to offer no MCP tool, then runs example 49's `owner`.
- **AC-123's example evidence** runs in `tests/test_replay.py`'s example tests (regression and Docker
  gates), not in the unit gate's file, which builds the same kinds in-process.

## Attack these first

1. **Reset placement.** For each crash point example 49 has and each way a run can be resumed (a
   paused turn, a stored last message decided again, the next model call, a compaction cut off or
   stored), does the re-run cross the `RunResumed` exactly where the resumed run's state was rebuilt,
   with no request built from un-reset state and none from state reset too early? Two `RunResumed` in
   one gap (a recovery itself killed), one before the first model call.
2. **The re-ask rule.** Every order of re-ask, kill and resume an output-schema run can reach; clock
   ties; a re-ask whose gap also holds the notice; a run with no output schema. Is "taken from the
   record" FR-214's, and can it accept a record the loop would not have produced?
3. **The notice.** A notice in a paused turn's gap (with its TOOL message), in a gap with no turn
   record, after a re-ask, after a compaction's summary, before the first model call, and a second
   recovery that wrote none. Is the mirror assumption (one stored message per re-run message) true on
   every path, the cut-off compaction's summary included?
4. **The cut-off answer.** Is "no `ContextCompacted` between its `ModelCalled` and the next
   `RunResumed`" computed exactly, and charged exactly as `_rebuilt` charged it (meter and budget,
   usage and cost)? A compaction that failed and ended the run; a compaction followed by no resume.
5. **Children's spend (P6-D40).** Charged as `_rebuilt` charges descendants (budget only, never the
   run's meter; usage and cost; a priced command's cost; a null cost)? The pairing of unnamed children:
   a rewritten result, a cancelled call, two delegate calls in one turn, a child of a call whose result
   names another child. Is the spend of a run beneath a child included, and nothing of another tenancy?
6. **Nothing written, nothing called (NFR-66), nothing crossed (NFR-67)** on the new paths: `_beside`,
   the crossing, the skip, the charges. Does any path reach a store write, a sink, a model, a tool, a
   provider or a child-run driver?
7. **Example 52 (AC-123).** Does it build every run FR-214's last bullet lists and make each change?
   Is each witness real (a `RunResumed` where claimed, the cut-off compaction really cut off, the
   notice really stored, the approval really decided, the stop really dependent on the child's spend)?
   Does the hidden `--owner` mode change what example 49's processes do beyond dropping MCP?
8. **Test honesty.** Any M66 test passing vacuously; any mutant of the new code surviving the full
   `tests/test_replay_recovered.py` (not a `-k` subset).

## How to work

No other pytest session is running; you may run pytest and example 52, **one session at a time**
(two at once fail AC-44 at teardown). Example 52 takes about 25 minutes, so run it in the background
and poll it with commands under 590 s each. Never run the full suite. Probes go in PROBES_DIR (given
in your instructions), never in the repository; use tenancy ids starting `SYN-m66r1` and remove only
the rows your probes created, by recorded ids. Do not edit the repository, and record nothing through
the Genesis CLI: the owner approves the independent-review gate.

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Never print a DSN, URL or credential; on an error print the exception type only. Do not read
`.env` or `secret.json`. Keep every command in the foreground under 590 s.
