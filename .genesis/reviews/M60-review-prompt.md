You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M60, round 1. Use a fresh session: Fable 5.2.** M60 was implemented by Opus 5.5. Its
pre-review was one round by Sonnet 5.5 (reading and probing). If your session holds any memory of an
M60 review or pre-review, say so and ask for a fresh one.

M60 is Phase 6 increment 2's recovery. M59 built the record (the turn record, the task with the run,
idempotency keys); M60 recovers from it:
- **recovery of a running run** from its last stored step, whatever its turn record says (FR-204);
- **`Runner.recoverable`** (the listing) and **`Runner.abandon`** (FR-205);
- **workspaces kept** for every running top-level leased run, and a dead owner's containers released
  (P6-D28);
- **example 49**, which kills its own processes at 18 named points and recovers each (FR-206).

**What you are judging** is whether M60 builds FR-204 to FR-206 as approved, whether NFR-60 to NFR-63
and AC-118 hold, and whether every older test passes with only NFR-60's listed edits.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. **SPEC.md changed once during M60**, with the owner's approval: NFR-60's
first listed edit gained "and for M60's `0033`, which adds `lost` to the workspace removal reasons
(FR-204)" (`git diff HEAD -- SPEC.md`). The spec and plan were re-approved after it.

## The requirements, verbatim

- FR-204: **Recovering a running run** (P6-D21, P6-D22, P6-D26). Amends FR-197, and FR-198 and NFR-57, which now hold for every turn of a recoverable run.
  - **Refusals:** `not paused` is removed, and the claim no longer requires a `paused_turns` row. Added, after `budget_lease` and before `live lease`, before any row is written: `no lease`, a row whose lease is null (written before M55); then `no turn record`, a run whose last message is an assistant message with tool calls and a finished stop reason and no `paused_turns` row (written before M59). FR-197's other refusals keep their order.
  - **The loop's resume branch** is restructured for four entries: a paused row, an unpaused row, a last message that ends the run, and a last message that leads to a model call. A run that ends from a stored message ends through the normal terminal path, its `RunCompleted` or `RunFailed` and terminal row as a run that never stopped writes them.
  - **A paused row** (`paused` true) continues as FR-197 states.
  - **An unpaused row** continues the same way: finished results kept in position; each started call of a tool not idempotent `OutcomeUnknown`, with `ToolOutcomeUnknown`; each started call of an idempotent tool run again with its key and its `after_tool` hook, unless it asked for input (FR-198); each prepared call run without its `before_tool` hook, none of which needs approval (FR-202); each call of the assistant message not yet prepared prepared now, its hooks run once; a started position with no prepared entry `OutcomeUnknown`. A call prepared now that needs approval pauses the turn as P4-D13 states, by the atomic pause write. Calls run in issue order, batch by batch, none after a call still awaiting its decision. Then the TOOL message.
  - **A stored assistant message with no `ModelCalled`** (possible only with a sink that is not the SDK's, FR-202): its turn is counted from the assistant messages instead, its stop reason taken as finished if it carries tool calls and otherwise as `stop`, declared.
  - **No row, the last message an assistant message without tool calls, or with an unfinished stop reason:** the loop's decision after that message is made again from the stored message and its `ModelCalled.stop_reason`: an unfinished stop reason fails the run as FR-26 states; an output schema is checked, and a mismatch is re-asked once or fails `output_contract_violation` (FR-71); otherwise the run ends `completed` with that message as its output, making no model call. A stop reason changed by an `after_model` hook is not stored, so recovery uses the model's, declared; a re-ask made before the crash is not counted, so a recovered run may re-ask once more, declared; a `control.failure` set before the crash is lost, declared.
  - **Otherwise** the next turn's model call is made, its turn the maximum `turn` of the run's `ModelCalled` events whose `purpose` is not `compaction`, plus one. A compaction cut off before its summary was written is made again, its first call billed and counted, and an artifact it wrote may stay unreferenced, declared; one whose summary was written is not.
  - **Spend** (P6-D26, amends FR-197's spend rule for a paused row with a started call without a result): rebuilt and charged to the budget from the events as FR-197 states, an event of an unpriced model charged as the live path charges it; the governor is never charged for spend the crash may have left unrecorded. A run recovered from anything but a clean pause records `cost_usd` None in its `RunResult` and terminal write, and its usage is what its events hold, an undercount. Its budget may overshoot its ceiling by the spend the crash left unrecorded, at most one model call and `max_concurrent_tools` commands per running agent per crash, declared.
  - **Emits `RunResumed`**, which gains `recovered: bool`, true exactly when the cost became unknown.
  - **A lost workspace** (FR-199): each started call of a tool not idempotent is `OutcomeUnknown`; each other started, prepared or unprepared workspace call fails `WorkspaceLost`. The loss is recorded durably by one store call that marks the old workspace's `workspaces` row removed with reason `lost` and appends the notice to the model, in the transaction of the turn's TOOL message, or, with no turn record, on its own before the next model call. A second recovery finds the loss recorded and writes no second notice.
  - **Orphans, tenancy and the claim** as FR-197 states. The window between a lease check and a call's step 6 (FR-191) now applies to every turn: a run whose lease lapses by suspension may be recovered while its owner's call runs, declared.

- FR-205: **Listing and abandoning** (P6-D21, P6-D27).
  - **`Runner.recoverable(tenant_id, project_id, limit=100)`** returns, newest lapse first, null leases last, ties by `run_id`, from one query that also computes each refusal, for each top-level `running` run of that tenancy whose lease has lapsed by the database's clock or is null, a `RecoverableRun`: `run_id`, the previous `owner`, `lapsed_at` (None for a null lease), `paused` (a row with `paused` true), and `refusal`, the reason `resume` would refuse it before comparing a spec (`plan`, `budget_lease`, `no lease`, `no turn record`), or None. It writes nothing, and names no other tenancy's run. On the in-memory store it raises `RunNotResumable('in-memory store')`. `limit` is an `int` from 1 to 1000, else `ValueError`.
  - **`Runner.abandon(run_id, tenant_id, project_id, reason=None)`** takes any listed run, whatever its `refusal`, and ends it `cancelled` as FR-50 states, all in one transaction that begins with FR-197's claim, accepting a null lease, and is written as its new owner:
    - each pending interruption is decided `cancel`;
    - each call of a turn record without a result gets one: `OutcomeUnknown` for a started call (abandon has no spec, so every started call is treated as possibly run), `ToolCancelled` for the rest. A last assistant message with tool calls and no turn record (written before M59) gives each of its calls `OutcomeUnknown`. These go in one TOOL message, with their `ToolCalled` events;
    - `RunCancelled` is written with the reason, or `abandoned`, then the terminal row with `cost_usd` None;
    - its running children are cancelled as FR-197's orphans.

    A plan's and its nodes' rows are left as they stand, declared. Its workspace is then removed if this `Runner`'s provider holds it; otherwise reaping removes it once the run has ended. `abandon` returns the `RunResult`. It refuses `unknown`, `ended`, `child`, `live lease`, `claimed` and the in-memory store as `resume` does. Killed before its transaction commits, it leaves the run as it was, its claim included.
  - **Workspaces kept** (P6-D28, amends FR-151 and FR-199): reaping spares the volume and snapshots of every `running` top-level run with a lease, whatever its owner's state, until it ends, and, only while the run's lease is lapsed by the database's clock and the run row's current `owner` names a process provably dead (`is_dead`), both read in the query that computes the spared set and never judged by the workspace's `agentsdk.owner` label, which keeps its creator's name after a reattach, releases its resources through a new provider operation, `release(handle)`, which removes the handle's command containers, egress proxy and network and keeps its volume and snapshots. A run whose lease is live, a recovered run's included, or whose owner's process may be alive (a suspended machine), has nothing released. A run claimed between that query and its release may lose a command container the recovering `Runner` just started, declared as the window FR-191 declares between a lease check and a call's step 6. `DockerProvider` implements it as reattach's cleanup does; `FakeProvider` marks the handle's commands ended and records the release. A provider without `release` gets nothing removed for a spared workspace, declared. A child's or an unleased run's workspace is reaped by the owner rule as today. A crash nobody recovers or abandons keeps its volume, declared. A dead process's stdio MCP servers are its OS's to end, declared (P4-D25).

- FR-206: **Example 49** (`scripts/49_crash_recovery.py`), its `--offline` mode as example 46's, and on Postgres with `FakeProvider` and with Docker. Its processes kill themselves at named boundaries through a store and event sink the example wraps around the SDK's, with no seam in the SDK. A process drives a general agent and is killed at each crash point in turn:
  - before the task is written;
  - during a model call;
  - after the assistant message, before any call;
  - while a batch is prepared;
  - while a batch with a call awaiting approval is paused;
  - while a call of a tool not idempotent runs, and while an idempotent one runs;
  - in a parallel batch with some calls finished and others started;
  - between two batches;
  - after every call finished, before the TOOL message;
  - between turns;
  - during a compaction;
  - while a delegated child runs;
  - with an input request pending;
  - during an MCP call;
  - after a final answer, before the terminal write;
  - while being recovered.

  Each time another process lists the run recoverable, resumes it, and it completes; another run is abandoned, and a clean pause is resumed as the cost-known control. It checks:
  - the turn record's rows at each point;
  - that no finished call ran again, and no `before_tool` hook once its batch's prepare record was written;
  - that the idempotent call ran again with the same key and every key was distinct (its tool, and an MCP server's, record each key received);
  - that no call needing approval ran without its decision;
  - `OutcomeUnknown` for the other started calls;
  - `cost_usd` None after a crash and known after the clean pause;
  - on Docker, the workspace reattached with its files, and a spared workspace's dead containers released while its volume survives;
  - the abandoned run's complete record;
  - that every refusal wrote nothing.


- NFR-60: A run that is never recovered behaves as it did before M59, with the same requests, events and messages. The differences, on Postgres unless marked, are:
  - its task is written with its run's row;
  - `ModelCalled` is written after the `after_model` hook, with the assistant message;
  - each tool turn of a recoverable run writes its `paused_turns` row and marks, and a failed prepare or `started` write fails those calls (FR-202);
  - `ToolCalled` carries `idempotency_key` (on both stores), and an MCP call sends it as metadata;
  - each manifest's `tools_sent` entry carries `idempotent` and `mcp`;
  - a task that cannot be stored fails the run before its row is written, leaving no row and no events, where before it left a failed run with its events (FR-202's "no run exists without its task");
  - the order of a parallel batch's `ToolCalled` events, which follow the order its calls finish (FR-44), may differ from before (on both stores);
  - a paused run resumed with a started call that has no result now has an unknown cost (FR-204). The existing tests pass, with only the edits listed in the review prompts, each made by the milestone that names it, as NFR-55 states. The edits expected:
  - `tests/conftest.py`'s tracked tables and the last-migration assertion (`tests/test_general_preset.py`), for `0032`, and for M60's `0033`, which adds `lost` to the workspace removal reasons (FR-204);
  - `EXPECTED_EXAMPLES`, for examples 49 and 50;
  - tests asserting `not paused`, a paused-only `paused_turns` row, or the separate task write;
  - FR-151's reaping test of a killed `Runner`'s workspace (P6-D28);
  - tests comparing whole `ToolCalled` payloads, manifests' `tools_sent`, or the order of `ModelCalled` and the `after_model` hook;
  - M58's atomic-pause-write removal, now of an update;
  - the MCP module's inventory of waits, for the calls that now carry the key;
  - `tests/test_persistence.py`'s unfit values of `start_run`, for `task`;
  - AC-115's checks of a resumed paused run's cost, where a call was started.

- NFR-61: The turn record's writes are counted and bounded. A tool turn writes one combined write for its assistant message, one per batch before the first awaiting approval, two per call, one per pause and one TOOL message, gated exactly by example 49's count. The time spent inside those store calls is measured over at least 200 calls and reported as a median by example 49, gated under 50 ms on the gate machine. A `finished` merge rewrites the row's `finished` value, so its cost grows with the turn's results, bounded by the tool output cap (FR-30), declared.

- NFR-62: A recovered run never repeats a side effect it may already have caused (extending NFR-57 to running runs). The only work run again is a model call, which has no side effect, a started call of a tool declared idempotent, with its same key, and the `before_tool` hooks of a batch whose prepare record was not yet written (FR-202, declared).

- NFR-63: Recovery never crosses tenancy (NFR-58). `recoverable`, `resume` and `abandon` are each confined to the caller's tenant and project, and a refusal never names another tenancy's run.

- AC-118: FR-204 to FR-206, on Postgres, with `FakeProvider` and on Docker, at each of example 49's crash points:
  - a killed process's running run is listed recoverable, resumed by another with the same spec and configuration, and completes, or ends as the loop's decision on its last message makes it end;
  - no finished call runs again, and no `before_tool` hook once its batch's prepare record was written;
  - an idempotent started call runs again with its key, and any other is `OutcomeUnknown`;
  - its turns are counted without compaction calls, and its usage and budget are continuous from its events, the governor never charged an unknown;
  - its cost is unknown after the crash, and a clean pause's stays known;
  - no call needing approval runs without its decision, a kill between a batch's preparation and its pause write included;
  - on Docker its volume is reattached with its files, a spared workspace's dead containers are released while its volume survives, a recovered run's running command survives another `Runner`'s reaping, and a lost workspace is recorded once, its calls failed as FR-204 states;
  - `abandon` ends a lapsed or unleased run `cancelled` in one transaction, its claim included, with a complete record, a started call `OutcomeUnknown`, and its children cancelled;
  - no recoverable run's volume is reaped;
  - each refusal raises before anything is written;
  - NFR-61's write count holds, and its median is reported.

  Example 49 holds every check, and each fails without its subject.

Read P6-D21 to P6-D29 (SPEC.md's Phase 6 decision table) as well. P6-D28 ("Workspaces kept") is the
decision FR-205's last bullet builds.

## The records

All are in `.genesis/project.json`; read each in full there.

- **DECISION-62c766a6 (owner):** Phase 6 finishes in three increments; increment 2 is crash recovery
  with idempotency keys.
- **DECISION-bf585ac4 (owner):** increment 2's choices: explicit resume, from the last stored step,
  the key passed to the tool, top-level runs only.
- **DECISION-d560656e (owner):** proof before gates; gates run once, at the end.
- **DECISION-c697f36c:** the review stopping rule (above).
- **KNOWLEDGE-a39f780d:** the MCP fixture servers run on the base interpreter, whose older user-site
  packages drop request metadata. Example 49's MCP server puts the venv's site first for the same
  reason. Judge whether its MCP crash point can pass without the key really arriving.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `b3a74c7` (M59 approved). M60 is uncommitted. The gates ran on source hash
`d7617a6302019689…` and passed: unit, regression (full suite), docker.

- **New, untracked:**
  - `agentsdk/migrations/0033_workspace_lost.sql` (8 lines): `lost` added to the removal reasons;
  - `scripts/49_crash_recovery.py` (918 lines): example 49;
  - `tests/test_crash_recovery.py` (761 lines): the unit gate, 24 test functions (one
    parametrized), 3 of which run example 49 (offline; Postgres with `FakeProvider`; Docker, `-m
    docker`).
- **Changed SDK files:** `agentsdk/postgres.py` (+256/-), `agentsdk/loop.py` (+221/-),
  `agentsdk/api.py` (+127/-), `agentsdk/workspace/manager.py`, `agentsdk/workspace/docker.py`,
  `agentsdk/workspace/__init__.py`, `agentsdk/workspace/records.py`, `agentsdk/errors.py`,
  `agentsdk/__init__.py`. `git diff HEAD -- agentsdk/` shows them. **No new dependency.**
- **Changed test files and example 36:** listed below under "Edits to approved tests".

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL is in `.env`.
  - **Never print credentials or a connection string, and never read `.env` or `secret.json`.**
  - On a database error print the exception type only.
  - M60 makes no gateway call; its tests' and example 49's models are scripted.
- **Host:** Windows 11 Home, Python 3.11.
  - **This laptop sleeps when idle, and on battery even a guarded run sleeps.** Run anything longer
    than a few minutes under a wrapper that holds
    `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`, after
    checking `(Get-CimInstance Win32_Battery).BatteryStatus` is 2 (mains).
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running. Example 49 kills its own child processes; check that
    none is left after you run it.
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running.** Never pull, build, prune, stop or restart anything; touch only your
  own containers, volumes and networks; the owner's redis containers stay.
- **Line endings vary by file,** and a scripted edit can change them. A mutant whose edit silently
  never applies looks exactly like a surviving one: assert the file changed before you run its test,
  and restore it byte for byte, verified by SHA-256. Run mutants with `python -B` (stale `.pyc` can
  load a same-sized mutant written within the same second).
- **A mutant that survives** may mean the code is redundant, or that the test never reaches the state
  it guards. Show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m60r1-...`) and remove every row you write by
  their exact ids. A row left in a table `tests/conftest.py` tracks (including `paused_turns` and
  `workspaces`) fails the next test session (AC-44). A database trigger forbids un-removing a
  `workspaces` row.

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44). Check first that no other
  python or node process of yours is running. The owner's Jupyter kernels run as
  `ipykernel_launcher` processes; leave them alone.
- Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
- **Do not kill a gate or a test session mid-run;** a killed session leaves rows that fail the next.
- **Durations:** the unit gate file takes about 15 minutes (example 49 on Postgres is most of it);
  the full suite about 1 h 45 min; the Docker gate over 2 h. Do not rerun the gates; their evidence is
  current. Run what you need to probe.
- **A watchdog dump is not a failure:** `tests/conftest.py` prints the asyncio tasks of any test
  still running after 300 s. M58's example-48 mutant tests do so on every run and pass.

## Task under review

### What M60 builds

- **Migration 0033** drops and re-adds `workspaces_removed_reason_check` with `lost`;
  `records.py`'s `REMOVAL_REASONS` gains it.
- **`agentsdk/postgres.py`:**
  - `_last_step(columns)`, over LATERAL joins (`_LAST_STEP_COLUMNS` / `_LAST_STEP_JOINS`): the last
    message's role and whether it has calls, the last `ModelCalled` whose purpose is not compaction
    (turn, stop reason), and the assistant count. A message with no `ModelCalled` gets stop
    `tool_calls` if it has calls, else `end_turn`; its turn is `max(turn, assistants)`. `no_record`
    is true for a last assistant message with calls, a finished stop, and no `paused_turns` row.
  - `_claim(conn, ..., unleased)`, shared by `claim` (`unleased=False`) and `abandon`
    (`unleased=True`): `FOR UPDATE`, then an UPDATE with `lease_expires_at < now() OR (unleased AND
    lease_expires_at IS NULL)`. The `EXISTS` on a paused row is gone (FR-204).
  - `resume_state` adds `no_lease` and `last`.
  - `recoverable(tenant, project, limit)`: one query; refusal order `plan`, `budget_lease`, `no
    lease`, `no turn record`; `ORDER BY lease_expires_at DESC NULLS LAST, run_id`.
  - `abandon(...)`: one transaction: `_claim(unleased=True)`; pending interruptions decided cancel;
    results for the turn record's unfinished calls, or, only when `no_record`, for the last assistant
    message's calls; the TOOL message and `ToolCalled` events; `RunCancelled`; the terminal row with
    `cost_usd` NULL; `paused_turns` deleted; orphans ended (`_end_orphans`).
  - `recovered_before(run_id)`: whether any earlier `RunResumed` has `recovered` true.
  - `PostgresSessionStore.append_lost(run_id, messages, workspace_id)`: marks the workspace removed
    `lost` and appends the notice, in one transaction.
  - `PostgresWorkspaceStore.resumable_runs` is still the one reader the reaper calls; it now spares
    every running top-level leased run and returns a set (`_Spared`) whose `.released` holds the runs
    whose lease has lapsed and whose row's owner `is_dead`.
- **`agentsdk/api.py`:**
  - `resume`: the refusals `no lease` then `no turn record` after `budget_lease`; `not paused` is
    gone; `control.paused` follows the row.
  - `_rebuilt`: turns exclude compaction `ModelCalled`; `recovered` is true unless the row is a clean
    pause (paused, nothing started without a result), or once any earlier `RunResumed.recovered` is
    true (pre-review F1). Then `meter.record(Usage(), None)` makes the cost unknown. `RunResumed`
    carries `recovered`.
  - `recoverable()` and `abandon()`, with their refusals; `abandon` removes the workspace if this
    Runner's provider holds it, suppressing errors (F5 below). `RecoverableRun` is exported.
- **`agentsdk/loop.py`:** the resume branch for FR-204's four entries. A paused or unpaused row
  continues through `_execute_tool_calls` (`_continue_paused` returns whether the row was paused; an
  unpaused row prepares the rest). With no row, a stored final or unfinished last message is decided
  again by `_ended` (factored out of the live loop and used by both) **before** a lost workspace is
  recorded (F2); otherwise a lost workspace is recorded by `_record_lost` before the next model call.
  A recovery cancelled before a started call is settled gives that call `OutcomeUnknown` and its
  event (F3).
- **Workspaces:** `WorkspaceManager._reap` calls `provider.release(handle)` for the released runs;
  `DockerProvider.release` removes the workspace's containers and network and keeps its volume;
  `FakeProvider.release` records the release and ends the handle's commands. The provider protocol
  gains only a comment (a provider without `release` gets nothing released, as FR-205 declares).
  `remove_abandoned` removes an abandoned run's workspace.

### How the author checked it

- The unit gate file's tests, each written to fail on the code before it.
- 26 mutants (appendix), each removing one subject: all 26 killed, each by the test named for it,
  sources restored by content.
- Example 49: 22 checks on Postgres with `FakeProvider`, 24 on Docker, 2 offline, all passing.
- The full non-Docker suite: 5 failures, all M60's intended changes (below), fixed; then the 7 files
  touching changed code rerun: 318 passed.
- The Docker tests of the three changed files (`test_crash_recovery.py`, `test_sandbox_contention.py`,
  `test_durable_resume.py`). Then the three gates, once.

## The pre-review and its repairs

| Finding | What it was | Disposition |
|---|---|---|
| F1 (blocking) | A run recovered from a crash, later paused cleanly and resumed, got its cost known again | Fixed: `recovered_before`. Test: `test_a_cost_unknown_after_a_crash_stays_unknown_after_a_later_clean_pause` |
| F2 (blocking) | With no row, a lost workspace was recorded (and a notice appended) before the stored final answer was decided, so a finished run made a model call | Fixed: the stored message is decided first. Test: `test_a_stored_final_answer_ends_the_run_though_its_workspace_was_lost` |
| F3 | A recovery cancelled before a started call was settled left that call with no result | Fixed: `OutcomeUnknown` with its event. Test: `test_a_recovery_cancelled_before_a_started_call_is_settled_reports_it_unknown` |
| F4 | `abandon` gave results to the calls of a last message with an unfinished stop reason, calls that never ran | Fixed: only when `no_record`. Test: `test_abandon_writes_no_results_for_the_calls_of_an_unfinished_stop` |
| F5 (not fixed) | `abandon` suppresses errors removing the workspace | Left: the run has ended, so reaping removes it (FR-205: "otherwise reaping removes it once the run has ended"). Judge it |
| F6 (not fixed) | `abandon` decides `tool_approval` interruptions `reject` with source `cancel` | Left: FR-198's cancel does the same; FR-205 says "decided `cancel`". Judge it |
| F7 (not fixed) | `abandon` writes no `budget_spend` | Left: its usage comes from the events (FR-204's spend rule) and it makes no model call. Judge it |
| Nit | `recoverable` ties order by `run_id` (a uuid), not by creation | As FR-205 states ("ties by `run_id`") |
| Suite | 5 older tests failed (below) | Each fixed by an NFR-60 edit, or by restoring `resumable_runs` as the single reader so a test that patches it passes unedited |

A missing or false row in this table is itself a finding. The author also reverted a refactor of
M58's orphan handling in `settle_resumed`, so `tests/durable_removals.py`'s anchor there stays as
approved.

### Edits to approved tests and examples (NFR-60's M60 entries, and nothing else)

Check each by content (`git diff HEAD -- tests/ scripts/36_sandbox_contention.py`), not by
timestamp. For each, say whether it falls under an NFR-60 bullet and whether it weakens what the test
checked.

- `tests/test_general_preset.py`: the last migration is `0033_workspace_lost.sql` (NFR-60's first
  bullet as amended).
- `tests/conftest.py`: **not edited.** `0033` changes a check constraint, not a table. Say if you
  think it needed an edit.
- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `49_crash_recovery.py` ("`EXPECTED_EXAMPLES`,
  for examples 49 and 50").
- `tests/test_turn_record.py`: M59's unpaused-row test asserted `not paused` and no spared workspace;
  it now recovers the run, with the started call `OutcomeUnknown`, the cost unknown, and the workspace
  spared ("tests asserting `not paused`"). An unused import removed.
- `tests/test_durable_resume.py`:
  - the `not paused` refusal becomes a listing check: listed, no refusal, not paused ("tests asserting
    `not paused`");
  - `test_the_claim_takes_no_run_without_a_paused_turn` becomes
    `test_the_claim_takes_a_lapsed_running_run_without_a_paused_turn_and_no_live_one`: a live lease
    is not taken, a lapsed running run is ("a paused-only `paused_turns` row");
  - the killed holder's reaping test is renamed `..._spares_...`: the workspace kept and nothing
    released while the lease is live (FR-151's reaping test, P6-D28).
- `tests/durable_removals.py` (M58's removals): only the claim's three anchors, now quoting `_claim`.
  FR-204 removes the `EXISTS` they quoted. **Not named by NFR-60 as such;** judge whether it falls
  under "tests asserting ... a paused-only `paused_turns` row", and whether each removal still
  removes what it was written to remove.
- `scripts/36_sandbox_contention.py` (an approved example, run by `tests/test_sandbox_contention.py`):
  its killed run is abandoned once its lease lapses, by a Runner without the workspace provider, so
  the next Runner's reaping still removes the workspace with reason `reaped`. It marks the in-process
  run lost through a private attribute (`dead._live[...]`). FR-151's reaping test (P6-D28). Judge
  whether the example's checks keep their meaning.

## Attack these first

Give an explicit result for each item: "probed: ..." with what you ran, or "not probed".

1. **The claim and the refusals.** Can a live lease be claimed, by `resume` or `abandon`? Can an
   unleased row be claimed by `resume`? Do `no lease` and `no turn record` come in FR-204's order and
   before any write? Can a refusal or the listing name another tenancy's run (NFR-63)?
2. **The four entries.** For each (paused row, unpaused row, a last message that ends the run, one
   that leads to a model call): is FR-204's behaviour what runs? Can any finished call run again, any
   `before_tool` hook run again once its batch's prepare record was written, any started non-idempotent
   call run again (NFR-62)? Is a started position with no prepared entry `OutcomeUnknown`? Does a call
   prepared on recovery that needs approval pause by the atomic write, with no call after it run?
3. **The stored last message.** Unfinished stop → failed; output schema → re-asked once or
   `output_contract_violation`; else completed with no model call. Through the normal terminal path?
   A message with no `ModelCalled` (a non-SDK sink)?
4. **Turns and spend.** Turns excluding compaction calls? Cost unknown exactly when FR-204 says, and
   `recovered` true exactly then? Can it become known again (F1)? Is the governor ever charged an
   unknown? Usage continuous from the events?
5. **A lost workspace.** Recorded once, by one store call, in the TOOL message's transaction or on its
   own before the next model call? A second recovery writes no second notice? Calls failed as FR-204
   states?
6. **The listing.** One query, newest lapse first, null leases last, ties by `run_id`, refusals as
   `resume` computes them (check one of each against a real `resume`), `limit` validation, in-memory
   refusal, writes nothing.
7. **Abandon.** One transaction including the claim (killed before commit: unchanged)? Every listed
   run, whatever its refusal? Each pending interruption cancelled, each unresulted call of the turn
   record a result (started → `OutcomeUnknown`, else `ToolCancelled`), a pre-M59 message's calls
   `OutcomeUnknown`, the children cancelled, `cost_usd` None? F4, F5, F6, F7.
8. **Workspaces kept.** Is every running top-level leased run's workspace spared, whatever its
   owner's state? Is anything released while the lease is live or the owner may be alive? Is the
   owner judged from the run row, never the `agentsdk.owner` label? Does `DockerProvider.release` keep
   the volume? Does a recovered run's running command survive another Runner's reaping (AC-118)?
9. **Example 49.** Does each of FR-206's crash points really kill at that point (not before or
   after), through the example's wrappers with no SDK seam? Does each check test what it names?
   Is NFR-61's count exact and the median measured over at least 200 calls? Can the MCP crash point
   pass without the key arriving (KNOWLEDGE-a39f780d)?
10. **NFR-60.** For a run never recovered, are requests, events and messages the same as at HEAD
    except for the listed differences? Compare against HEAD (`git stash` is not allowed; use a
    `git worktree` of HEAD in your own temp folder, and remove it after).
11. **The test edits** above: each listed, each not weakening its test.

## Declared limitations: known, recorded, NOT findings

- **A stored assistant message with no `ModelCalled`:** turn counted from the assistant messages,
  stop taken as finished with calls, else `stop` (FR-204).
- **An `after_model` hook's changed stop reason** is not stored; recovery uses the model's. A re-ask
  made before the crash is not counted. A `control.failure` set before the crash is lost (FR-204).
- **A compaction cut off before its summary** is made again, its first call billed and counted; an
  artifact it wrote may stay unreferenced (FR-204).
- **Unknown spend:** usage an undercount; the budget may overshoot by one model call and
  `max_concurrent_tools` commands per running agent per crash (FR-204).
- **The lease window:** a run whose lease lapses by suspension may be recovered while its owner's call
  runs (FR-204, FR-191); a run claimed between the spared-set query and its release may lose a
  just-started command container (FR-205).
- **A provider without `release`** gets nothing removed for a spared workspace; a crash nobody
  recovers or abandons keeps its volume; a dead process's stdio MCP servers are its OS's to end
  (FR-205).
- **A plan's rows** are left as they stand by `abandon` (FR-205).
- **Crash point (d):** a batch's `before_tool` hooks run again if the crash came before its prepare
  write (FR-202, NFR-62).
- **The exit signal and example 50** are M61's (P6-D29).

## Rules

- **Do not fix the code.** Report defects; the implementing session repairs them.
- **Gates are computed, never narrated.** Paste real command output for anything you assert.
- **Approve if it is sound.** A defect must be reachable and must matter. List every finding, and mark
  which you would block on.
- **Save every probe script** under a folder of your own in the system temp directory, and say where.
  Leave nothing in the repository, not even a scratch file at its root or a `__pycache__` it did not
  have.
- **Clean up** every folder, worktree, process, row and Docker resource you create, and say what you
  removed. Stop every process you started before you report.

## Recording your decision

Do not record anything yourself. Report your verdict (APPROVE or REJECT), with the reason in one
paragraph; the owner records it.

Then report what you checked, what you ran, the result for each attack item and each ledger row, and
your verdict. Do not commit or publish anything.

## Appendix: the author's mutants

`mutants.py` (in the author's scratchpad): each removes one subject, asserts the anchor occurs once,
runs its killing test with `python -B`, counts only exit code 1 as a kill, and restores the file by
bytes, checked by SHA-256. All 26 killed:

1. `no lease` refusal removed → the refusals test.
2. `no turn record` refusal removed → the refusals test.
3. the claim requires a paused row again → the idempotent-started-call test.
4. an unpaused row returns as paused (prepares nothing) → the killed-running-run test.
5. a prepared call's `before_tool` hook run again → the prepared-not-started test.
6. a started position with no prepared entry not made unknown → its test.
7. the cost kept known after a crash → the killed-running-run test.
8. `recovered = True` always → the clean-pause cost-known test.
9. `RunResumed.recovered` always false → the killed-running-run test.
10. the stored last message not decided again → its test.
11. the loss not recorded → the lost-workspace-recorded-once test.
12. unprepared workspace calls not failed `WorkspaceLost` → its test.
13. a dead owner's run not spared → the reaping spares-and-releases test.
14. nothing released → the same test.
15. abandon's orphans not ended → the abandon test.
16. abandon's claim in a separate transaction → the killed-before-commit test.
17. abandon's started call not `OutcomeUnknown` → the abandon test.
18. the listing not confined to its tenancy → the refusals test.
19. the listing in `run_id` order only → the ordering test.
20. a recovered running run treated as paused by `aclose()` → the `aclose` test.
21. turns counted with compaction calls → example 49 on Postgres.
22. `DockerProvider.release` a no-op → example 49 on Docker.
23. F1: `recovered_before` dropped → its test.
24. F2: a lost workspace recorded before the stored message is decided → its test.
25. F3: a cancelled recovery's started call left unsettled → its test.
26. F4: abandon gives an unfinished stop's calls results → its test.
