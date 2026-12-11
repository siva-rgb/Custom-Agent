You are the independent L4 reviewer for M64 in a Genesis-governed repository. You did not write this
code and you must not trust its author's claims about it.

**This is M64, its one review round. Use a fresh session: Sonnet 5.5.** M64 was implemented by an Opus
5.5 session; the last review (M63) was Fable 5.2's. If your session holds any memory of an M64
review or implementation, say so.

## What M64 must do

Read SPEC.md yourself: P6-D33 to P6-D37 and P6-D40 (around line 1690 to 1800), **FR-212** (around
line 1744, every sub-bullet), FR-213 (line 1752), NFR-66, NFR-67 (around line 2143) and AC-122. M64 is
the **model side** of FR-212 and the example's runs whose calls all ran; M65 adds the tool side. In
short, for M64:

- `await Runner.replay(run_id, spec, config)` re-drives a recorded run in memory with the caller's
  spec and config and returns a `ReplayResult` (status, reason, output, events, `divergence`, None
  when every turn matched). Nothing is written to any store; no model, tool, MCP server, workspace
  provider or child run is called; compaction writes to an in-memory artifact store; no telemetry
  is exported.
- Each model call is served from `model_answers`: its purpose and its `request_hash` (recomputed
  from the re-run's own request) are compared; the `after_model` result is compared with the stored
  assistant message. Tool calls run steps 1 to 5 and are served their stored results. Budgets are
  charged from the recorded costs.
- A divergence names the turn and subject; the result is `failed` with reason `diverged`.
- Refusals, in FR-212's order, raise before anything runs, naming nothing of another tenancy.

## The change

`git diff HEAD -- agentsdk README.md` plus the new `agentsdk/rerun.py`, `tests/test_replay.py`,
`scripts/52_replay.py`. SPEC.md is unchanged. **No approved test or example is edited**: verify by
content (`git diff --stat HEAD -- tests scripts` shows nothing tracked), not by mtime.

The author's evidence, not to be taken on trust:
- `tests/test_replay.py`: 33 tests plus one Docker test (`-m docker`): each recorded kind, each
  change at its turn and subject, damaged records refused, refusal order, a store that refuses
  writes, example 52 offline/Postgres/Docker.
- Example 52: 27 checks pass on FakeProvider and on Docker.
- Older suites touching `api.py` (durable_resume, crash_recovery, reconstruct, answer_recording,
  agent_loop, telemetry, vm_snapshots_mcp, run_leases, turn_record): 501 pass.
- 12 hand mutants of `rerun.py` each killed (hash, purpose, cost, command cost, loop-decided end,
  record left at end, HALT, raise, message compare, ToolCalled fallback, in-memory refusal, stage
  refusal).

Choices the author made where SPEC.md is silent, to judge:
- **Declared for M65**, not done here: the stage, `call_hash` and `needs_approval` comparisons;
  standing decisions served; tools are registered with `describe=None` in the replay registry.
  Judge only whether M64's runs (all calls ran) are re-run correctly and whether anything M65
  owns is silently wrong rather than absent.
- The end: loop-decided ends (completed, `max_turns_exceeded`, failed by `max_tokens`,
  `content_filter`, `budget_exceeded`, `output_contract_violation`, or a last turn with no message)
  are compared; any other end (a model error, cancelled) is taken as recorded. A re-run that ends
  while the record still has model calls diverges at subject `end`; one that asks for more
  diverges at `model call`.
- `_Sessions` substitutes the stored assistant message after comparison; with hashing already
  normalised, the author expects a mutant removing it to survive, and kept it for FR-212's "as the
  store returns it".
- A ToolCalled event missing from the record falls back to `{tool_call_id, name, is_error}`.
- A spec with a workspace on a `Runner` with no workspaces raises `WorkspaceUnavailable`, as a live
  run fails.

## Attack these first

1. **Nothing written, nothing called (NFR-66).** Any path in `rerun.py`/`api.py` where a replay
   reaches a real store, sink, provider, tool function, MCP client, subagent pool, plan driver or
   exporter: an error path, a compaction, a budget stop, a cancel, a hook that raises, the
   `_open(in_memory=True)` path, `_budgeted`. Does the read of `model_answers` and the normaliser
   run read-only?
2. **Divergence exactness.** For each change FR-212/FR-213 lists that M64 covers (instructions, a
   tool schema, `before_model`, `after_model`, budget lowered/raised, max turns), is the reported
   turn and subject the first place the change reaches? Hunt a change that is reported late, at
   the wrong subject, or not at all (silently `completed`), and a no-change re-run that diverges.
3. **The end and the budget.** Is every recorded end reproduced or compared correctly: completed,
   failed by each reason, cancelled, `max_turns_exceeded`, a model error, a budget stop on model
   cost, one on a workspace command's cost? Is spend charged exactly once per call, in order?
4. **Refusals (FR-212 order, NFR-67).** Each refusal's condition and exact reason; the order; a
   caller's `budget_lease` and a caller's spec naming an MCP alias; a run of another tenancy or
   project raises `RunNotFound` naming nothing of it; any refusal raised only after something ran.
5. **Damaged records.** Each `not recorded` condition (a missing answer row, a null `event_seq`, a
   null `request_hash`, a stored result without `stage`, the terminal event missing, a still-running
   run): refused, never silently replayed?
6. **Behaviour unchanged.** The `api.py` refactors (`model_settings()`, `_sent_tools`, `_sent_specs`,
   `_open(in_memory=)`): any change for a live run's request, events or errors?
7. **Test honesty.** Any test passing vacuously (a counter that is never wired in, a monkeypatch
   that never fires, a change that never reaches the model, an assertion on the author's own
   computation)? Does example 52's control run really make every count rise?

## How to work

No other pytest session is running; you may run pytest and example 52, **one session at a time**
(two at once fail AC-44 at teardown). Never run the full suite. Probes go in PROBES_DIR (given in
your instructions), never in the repository; use tenancy ids starting `SYN-m64r1` and remove only
the rows your probes created, by recorded ids. Do not edit the repository.

## Report

For every "Attack these first" item, state "probed: ..." with the result, or "not probed" and why.
Then a table of findings: id, severity (blocking / should-fix / nit), file:line, the claim, and the
probe that shows it (command and output). Then a verdict: approve, or reject naming the blocking
rows. Never print a DSN, URL or credential; on an error print the exception type only. Do not read
`.env` or `secret.json`. Keep every command in the foreground under 590 s.
