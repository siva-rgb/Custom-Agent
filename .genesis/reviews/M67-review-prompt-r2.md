You are the independent L4 reviewer for M67, round 2, in a Genesis-governed repository. You did not
write this code and you must not trust its author's claims about it.

**Use a fresh session: Sonnet 5.5.** M67 was implemented by an Opus 5.5 session; round 1 was Fable
5.2's and rejected (F1 blocking, F2-F13 should-fix or nit). If your session holds any memory of an M67
review or implementation, say so.

## What M67 must do

Read SPEC.md yourself: **FR-215** (every sub-bullet), **AC-124** (all 40 removals and the sentence
after them), FR-212 and FR-214 (the re-run and its refusals), FR-210 (the rebuild and its snapshot),
NFR-65 (its list of the edits approved tests and examples may get), NFR-66 and NFR-67. M63 to M66 are
committed. M67 adds no SDK code: it is Phase 6 increment 3's exit signal, an example and a test.

## The change

`git diff HEAD` plus the untracked files (all of it is M67's):
- new `scripts/53_replay_contention.py` (about 1,075 lines): `--offline`, `--postgres [--docker]`, and
  the split modes `--build MANIFEST --seed N`, `--check MANIFEST`, `--remove MANIFEST`, with hidden
  child modes (example 50's processes, `--holder`, `--writer`, a schema owner);
- new `tests/replay_removals.py`: AC-124's 40 removals as text-keyed rewrites, plus `HALVES` (six
  half-removals, below), plus a launcher applying one removal and running the example as `__main__`;
- new `tests/test_replay_contention.py`: `CHECKS = 158` with its breakdown in a comment;
- `scripts/50_recovery_contention.py`: `_postgres` takes an optional `project`;
- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `52_replay.py` and `53_replay_contention.py`;
- `SPEC.md`: two clauses, both the owner's decisions (2026-12-20; spec and plan re-approved after M67
  closes): NFR-65 admits example 50's `project` parameter (DECISION-c795e503); FR-215 says the
  `budget_lease` run is built as example 52 builds it, the plan run as example 51 does
  (DECISION-07ff2851);
- `.genesis` records.

Verify by content that no `agentsdk/` file and no other tracked file under `tests/` or `scripts/`
changed (`git diff --stat HEAD`), and that the two approved-file edits are exactly what NFR-65 admits.

## Round 1's ledger: check every row first-hand

| id | round 1's finding (as the author recorded it) | repair | pinned by |
|---|---|---|---|
| F1 (blocking) | the MCP tool was accepted by an `EX49._accept` probe run, an extra run outside FR-215's list; "mcp" was a refusal reason | `build_tenancy` accepts the tool with no run: `EX49.runner(...)`, `mcp_blocked(tenant, PROJECT, EX49.SERVER)`, `accept_tools(..., principal=EX49.APPROVER)`; `REASONS` has no "mcp"; `_unnamed`'s fallback is `EX52.agent66()` | `_every_named` (first check) and the random-run count |
| F2 | rules AC-124 names as one subject had halves no removal tested alone | six `HALVES` in `tests/replay_removals.py`, each with a change only its half catches (below) | the parametrized removal test covers `[*AC_124, *HALVES]` |
| F3 | example 50's own checks, run inside the build, were dropped | `_random_checks`: False fails the build; None prints `[SKIP]` except the two `KILLED_CHECKS`, which must pass; a missing killed check fails | the build's exit |
| F4 | refusal checks asserted class, not the exact reason | each asserts `ok and said == n["expect"]` from its witness | the 12 refusal checks |
| F5/F10 | NFR-66's control did not show every count can rise; example 50's tools were not in it | `_control`: example 52's control run (every stand-in rises), an example 50 compaction control run (its tool count rises), rows grow (runs >= 2, messages > 0) | 3 control checks |
| F6 | the rewrite run's witness did not show the rewrite mattered | re-run with a plain `EX52.runner`; expects a divergence at (1, "call") | its named check |
| F7 | no check that every named run exists per tenancy; FR-215's "an approval rejected, then one approved" missing | `NAMED` (42 kinds per tenancy with expected outcomes); `_every_named` first; the new run (task ex52-approvals, witness errors `["ToolApprovalRejected", None]`) | `_every_named` |
| F8 | `--remove` left the writer's third tenancy; a `leftover` list was fragile | `_third(tenants)`; `remove()` clears all three tenancies (example 50's and 51's removers, Docker for all three), returns `EX51._left`; the check deletes its own runs by id, failing loudly | "every row of the build's three tenancies removed" |
| F9 | row counts missed whole tables | `scoped_counts` also counts `claim_citations`, `model_registry`, `schema_migrations` whole | NFR-66 checks |
| F11 | comments/docstring wrong about the lease run | corrected; and FR-215 amended (owner) | text |
| F12 | the MCP run's refusal did not come from the record | stored with `EX52.spec_of()`, so the refusal is the record's | its refusal check |
| F13 | the held run's process could leave a pending task | after the Runner closes, `wait_for(handle.result(), 10)` under `suppress(Exception)` | build exit, no warnings |
| F13 (declared) | manifest pickles name `__main__._proxy` | not fixed: only example 53 decodes its own manifest | -- |

Also changed since round 1: the tenancy checks are four (rebuilt and re-run, each direction: "from X,
Y's run is not {rebuilt,re-run}, refused as an unknown id is, named nowhere").

## The six halves (F2)

| half | the change that only it catches |
|---|---|
| needs-approval, for a call that passed | (unchanged from AC-124's two patterns) |
| needs-approval, for a call interrupted | "a tool whose approval check now fails, where the record has its rejection, diverges at its approval": `approval_policy=AUTO, needs_approval=EX52._check_down` on "an approval rejected, then one approved", expects (1, "approval") |
| end, of a re-run ending early | "a budget lowered under a model-cost stop's turn 3 ends as recorded, before the record ends": ceiling call_cost*1.5, same `budget_exceeded` end, expects (3, "end") |
| end, of the end itself | "a budget raised over a model-cost stop, its turns capped at the record's, ends otherwise than recorded": budget 10, max_turns 3, expects (3, "end") |
| not recorded, no row | (AC-124's) |
| not recorded, null event_seq | "a null event_seq beside every turn's own answer": copies the run's `model_answers` with ordinal+1000 and NULL event_seq |

## The author's evidence (not to be taken on trust)

- `--build` seed 7 (294 s) then `--check` (197 s): **158 pass, 0 fail.**
- Half "end, of a re-run ending early": exactly one FAIL, the "lowered" check. The whole end
  comparison removed: three FAILs, the old turn-3 check, "lowered" and "capped".
- The earlier full file run: all 40 AC-124 removals and five halves hit; the sixth (early end) missed,
  because the only early-ending change also ended differently, so the end-itself test caught it. Hence
  the "lowered" change, made after that run.
- `--remove`: PASS. Docker, `pytest tests/test_replay_contention.py -m docker`: 10 passed (1:41:25),
  on the final code.

## Attack these first

1. **The ledger.** Does each row's repair hold, and does its pinning check reach the state it guards?
   Is F1 really gone: does any tenancy have a run FR-215 does not list?
2. **The halves.** For each, does its change reach only its half? Run the half removals you trust
   least (about 3.5 min each against one build) and read every FAIL line: does each hit by its guarded
   check, not by a crash or an unrelated check?
3. **Vacuous checks among the 158,** especially the new ones: `_every_named`, the control run's rises,
   the four tenancy checks, the refusal reasons, the three end changes, the null-event_seq row.
4. **NFR-66/NFR-67:** counts around every re-run and rebuild; the control run (note: it uses example
   49's MCP-naming spec so the MCP stand-in can rise, in tenants[0], deleted by id at the check's end);
   the third tenancy.
5. **`--remove` after F8:** exactly the build's three tenancies and its Docker resources, nothing of
   the owner's (other rows share this database). Does a crashed check leave rows `--remove` misses?
6. **F3:** can the build pass while example 50's killed checks did not run?
7. **The SPEC edits:** do FR-215 and NFR-65 now say what the code does, and nothing more?

## How to work

No other pytest session is running; you may run pytest and example 53, **one session at a time**. Never
run the full suite or the Docker tests. Build with `--build PROBES_DIR/m.json --seed 11` (about 5 min,
in the background, polled with commands under 590 s), check against it, run `--remove PROBES_DIR/m.json`
when done. A removal runs as `.venv/Scripts/python tests/replay_removals.py SUBJECT
scripts/53_replay_contention.py --check PROBES_DIR/m.json`. Probes go in PROBES_DIR, never in the
repository; use tenancy ids starting `SYN-m67r2` for rows of your own and remove only those, by
recorded ids. Do not edit the repository, and record nothing through the Genesis CLI: the owner
approves the independent-review gate.

## Report

For each ledger row and each "Attack these first" item, state "probed: ..." with the result, or "not
probed" and why. Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the
claim, and the probe that shows it (command and output). Then a verdict: approve, or reject naming the
blocking rows. A finding must be reachable and must matter. Never print a DSN, URL or credential; on an
error print the exception type only. Do not read `.env` or `secret.json`. Keep every foreground command
under 590 s. Stop every process you started and say what you removed.
