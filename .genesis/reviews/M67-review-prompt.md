You are the independent L4 reviewer for M67 in a Genesis-governed repository. You did not write this
code and you must not trust its author's claims about it.

**This is M67, its one review round. Use a fresh session: Fable 5.2.** M67 was implemented by an Opus
5.5 session; the last review (M66) was Sonnet 5.5's. If your session holds any memory of an M67
review or implementation, say so.

## What M67 must do

Read SPEC.md yourself: **FR-215** (around line 1765, every sub-bullet), **AC-124** (around line 2628,
all 40 removals and the sentence after them), FR-212 and FR-214 (the re-run and its refusals, around
lines 1744 and 1756), FR-210 (the rebuild and its snapshot), NFR-65 (around line 2142, its list of
the edits approved tests and examples may get), NFR-66 and NFR-67. M63 to M66 built the recording, the
rebuild and the re-run, and are committed. M67 adds no SDK code: it is Phase 6 increment 3's exit
signal, an example and a test.

## The change

`git diff HEAD` plus the untracked files (all of it is M67's):
- new `scripts/53_replay_contention.py` (about 940 lines): `--offline`, `--postgres [--docker]`, and the
  split modes `--build MANIFEST`, `--check MANIFEST`, `--remove MANIFEST`, with hidden child modes
  (`--owner`, `--recoverer`, `--doomed` for example 50's processes, `--holder`, `--writer`, a schema
  owner);
- new `tests/replay_removals.py` (AC-124's 40 removals as text-keyed rewrites, plus a launcher that
  applies one removal and then runs the example as `__main__`);
- new `tests/test_replay_contention.py`;
- `scripts/50_recovery_contention.py`: `_postgres` takes an optional `project` (one line);
- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `52_replay.py` (missing since M64) and
  `53_replay_contention.py`;
- `SPEC.md`: one clause added to NFR-65 admitting example 50's `project` parameter (the owner's
  decision, DECISION-c795e503; the spec and plan are re-approved after M67 closes);
- `.genesis` records.

No SDK module (`agentsdk/`) changes. Verify by content that no other tracked file under `tests/`,
`scripts/` or `agentsdk/` changed (`git diff --stat HEAD`), and that the two approved-file edits are
exactly the ones NFR-65 now admits.

The author's evidence, not to be taken on trust:
- `--build` (seed 7, about 5 min) then `--check` (about 3.5 min): 146 checks pass, none fail; repeated
  checks on the same build also 146/0. `tests/test_replay_contention.py`'s comment gives the
  breakdown of the 146.
- All 40 removals, each run as `--check` under the launcher against one build: each made the check it
  guards fail (the first pass had 3 misses, routing, in-memory and terminal-event, where the removal
  raised out of the check instead of failing it; each re-run catch was widened to record the error as
  a failure, and the three re-run all hit).
- Example 53 ten times on `DockerProvider` via `pytest tests/test_replay_contention.py -m docker`:
  10 passed, about 11 min each. `tests/test_recovery_contention.py` (example 50's suite): 41 passed.

Choices the author made where SPEC.md is silent, to judge:
- **Build once, check per removal.** The test builds the runs once (module fixture) and runs each
  removal's `--check` against that build, because every AC-124 subject lives in the rebuild/re-run
  code the check process runs, not in what the build writes. Is any subject exercised only during the
  build, so that removing it in the check process proves nothing?
- **Runs the check creates** (the control run, its child, the snapshot's plain run, the writer's runs)
  are deleted at the check's end; any it cannot delete are kept under `leftover` in the manifest for
  `--remove`. The manifest's `ids` never change.
- **The run held running at a pending approval and the delegating run held while its child runs** are
  made by a `--holder` subprocess that starts the run and kills itself (`os._exit(17)`) once the child
  row exists, so both stay `running` with no process alive.
- **A removal that makes the re-run raise** is recorded as the failure of the check it reaches, not
  allowed to crash the check process.
- **The routing removal** (`in_memory=True` to `False`) is guarded by "every re-run left every
  stand-in's count unchanged", because example 52's stand-in stores refuse every call during a re-run.
- **Random runs:** each is refused with a reason FR-212 states or re-runs with no divergence, counted.
  How their spec and config are rebuilt for the re-run (`_unnamed`) is the author's own.
- **Row counts** are scoped to the two re-run tenancies (`scoped_counts`), with `claim_leases` by
  example 50's key prefix, because the writer writes a third tenancy at the same time.

## Attack these first

1. **FR-215's run list.** Does each tenancy really get every named run FR-215 lists, each with a
   witness from the store that it is what it is named (the compaction really stored, the re-ask on
   both sides of the kill, crash point (h) really cut off, the workspace really lost, each stop
   really dependent on its named cost, the plan and lease runs built as example 51 builds them, the
   rewrite really recorded, the pending approval really pending)? Does every run but the MCP run name
   no MCP server in its spec or config?
2. **AC-124's removals.** For each of the 40, does the rewrite remove the subject AC-124 names (not a
   neighbour), and is the check that fails the one guarding it, at the turn and subject AC-124 says?
   Run as many as your time allows (about 3.5 min each against one build), choosing the ones you
   trust least; the full list in the gates takes about 2.5 h. Can a removal "hit" only because the
   check crashed or because an unrelated check failed?
3. **Vacuous checks.** Any of the 146 checks that would pass with its property false: a count that
   is zero because nothing ran, a divergence check that never reaches the changed subject, a refusal
   asserted by class but not exact reason, a tenancy check that names nothing because nothing was
   asked.
4. **NFR-66 (nothing written, nothing called).** Are the row counts and stand-in counts read around
   every re-run and rebuild, every table included? Does the control run really make each count rise?
5. **NFR-67 (nothing crossed).** Rebuild and re-run of the other tenancy's run, a refusal naming
   another tenancy's run, the writer's third tenancy.
6. **The build/check split.** Can a check pass against a stale or partial manifest? What does a
   crashed check leave in the store, and does `--remove` remove exactly the recorded ids and nothing
   else (the owner's other rows share this database)?
7. **The approved-file edits.** Example 50's `project` parameter changes nothing when None;
   `test_distribution.py`'s additions are exactly NFR-65's.
8. **Test honesty.** Does `tests/test_replay_contention.py` assert the count of passes, no FAIL lines
   and the exit code, and does each removal test assert the guarded check's name, not just a failure?

## How to work

No other pytest session is running; you may run pytest and example 53, **one session at a time**
(two at once fail AC-44 at teardown). Never run the full suite or the Docker tests. Build your own
runs with `--build PROBES_DIR/m.json` (about 5 min, in the background, polled with commands under
590 s), check against them, and run `--remove PROBES_DIR/m.json` when done. A removal runs as
`.venv/Scripts/python tests/replay_removals.py SUBJECT scripts/53_replay_contention.py --check
PROBES_DIR/m.json`. Probes go in PROBES_DIR (given in your instructions), never in the repository; use
tenancy ids starting `SYN-m67r1` for any rows of your own and remove only the rows your probes created,
by recorded ids. Do not edit the repository, and record nothing through the Genesis CLI: the owner
approves the independent-review gate.

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Never print a DSN, URL or credential; on an error print the exception type only. Do not read
`.env` or `secret.json`. Keep every command in the foreground under 590 s.
