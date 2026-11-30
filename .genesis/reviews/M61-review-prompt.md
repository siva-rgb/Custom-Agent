You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M61, round 1. Use a fresh session: Sonnet 5.5.** M61 was implemented by Opus 5.5. Its
pre-review was one round by Fable 5.2 (reading only). If your session holds any memory of an M61
review or pre-review, say so and ask for a fresh one.

M61 is Phase 6 increment 2's exit signal (P6-D29). M59 built the turn record and idempotency keys;
M60 built recovery, listing and abandoning (example 49). M61 adds:
- **example 50** (`scripts/50_recovery_contention.py`): general agents of two tenancies in several
  processes on one Postgres store, killed at random while running, paused, recovering and holding
  claim leases, recovered or abandoned by racing recoverer processes, with FR-207's eight checks;
- **AC-119's removal test**: each of its 25 subjects taken away in turn, and the check that guards it
  failing on the subject's own clause;
- **an SDK repair** of a race example 50 found on Docker: reaping could release the containers of a
  run another process had just claimed. SPEC.md's FR-205 "Workspaces kept" bullet was amended with
  the owner's approval, and `agentsdk/postgres.py` and `agentsdk/workspace/manager.py` changed.

**What you are judging** is whether M61 builds FR-207 and the amended FR-205 bullet as approved,
whether AC-119 holds (every check ten times on Docker, the gates on `FakeProvider`, each check failing
without its subject), whether NFR-60, NFR-62 and NFR-63 still hold, and whether every older test passes
with only NFR-60's listed edits.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. **SPEC.md changed once during M61**, with the owner's approval: FR-205's
"Workspaces kept" bullet replaced its declared sentence ("A run claimed between that query and its
release may lose a command container the recovering `Runner` just started, declared ...") with the
locked release quoted below (`git diff HEAD -- SPEC.md`). M61 was requeued first, and the spec and
plan were re-approved after it.

## The requirements, verbatim

- FR-207: **The exit signal** is a test and an example. `scripts/50_recovery_contention.py`, its `--offline` mode as example 46's, runs general agents of two tenancies in several processes on one Postgres store, their starts shuffled with random delays; processes are killed at random points while runs are running, while paused, while being recovered (a recovering process killed mid-recovery, recovered again), and while claim leases are held. The checks:
  - every run killed is recovered by exactly one process and completes once, or is abandoned once;
  - no call needing approval runs without its decision;
  - no call of a tool not idempotent runs twice, every call cut off is reported `OutcomeUnknown`, an idempotent call run again receives the key it had, and no two calls share a key;
  - no finished call runs again, no `before_tool` hook runs again once its batch's prepare record is written, and finished results survive in position;
  - a run with a live lease is never taken over;
  - spend continues from before, cost is unknown after a crash and known after a clean pause, and each budget holds within FR-204's declared overshoot;
  - nothing of one tenancy is listed, recovered or abandoned by the other;
  - no volume of a recoverable run was reaped, and after every process ends none of a run that ended remains.
  - **Checked against the store, the provider and each process's own output,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

FR-205's amended bullet (the rest of FR-205 is M60's, unchanged):

- **Workspaces kept** (P6-D28, amends FR-151 and FR-199): reaping spares the volume and snapshots of every `running` top-level run with a lease, whatever its owner's state, until it ends, and, only while the run's lease is lapsed by the database's clock and the run row's current `owner` names a process provably dead (`is_dead`), both read in the query that computes the spared set and never judged by the workspace's `agentsdk.owner` label, which keeps its creator's name after a reattach, releases its resources through a new provider operation, `release(handle)`, which removes the handle's command containers, egress proxy and network and keeps its volume and snapshots. A run whose lease is live, a recovered run's included, or whose owner's process may be alive (a suspended machine), has nothing released. Each release is made inside a transaction that first locks the run's row and reads both conditions again, waiting at most a few seconds for the lock: a run claimed since that query (its lease live or its owner another process) is not released, and a claim made while a release runs waits for it to commit, since FR-197's claim locks the row first. So a recovering `Runner` never loses a container, proxy or network it set up. `DockerProvider` implements it as reattach's cleanup does; `FakeProvider` marks the handle's commands ended and records the release. A provider without `release` gets nothing removed for a spared workspace, declared. A child's or an unleased run's workspace is reaped by the owner rule as today. A crash nobody recovers or abandons keeps its volume, declared. A dead process's stdio MCP servers are its OS's to end, declared (P4-D25).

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

- NFR-62: A recovered run never repeats a side effect it may already have caused (extending NFR-57 to running runs). The only work run again is a model call, which has no side effect, a started call of a tool declared idempotent, with its same key, and the `before_tool` hooks of a batch whose prepare record was not yet written (FR-202, declared).

- NFR-63: Recovery never crosses tenancy (NFR-58). `recoverable`, `resume` and `abandon` are each confined to the caller's tenant and project, and a refusal never names another tenancy's run.

- AC-119: FR-207, the exit signal: example 50 holds every check ten times on `DockerProvider`, its starts shuffled and its processes killed at random points, and the gates hold it on `FakeProvider`. Each check fails without its subject. A test removes, in turn:
  1. the task's write with the run;
  2. the single transaction of the assistant message and its turn record;
  3. the prepare record;
  4. the pause write's recording of a batch awaiting approval;
  5. the `started` record;
  6. the `finished` record;
  7. the row's removal with the TOOL message;
  8. the pause update's atomicity;
  9. the key's stability, recomputed from the stored position;
  10. the key's distinctness;
  11. the key's delivery to MCP calls;
  12. the `idempotent` comparison on resume;
  13. the outcome-unknown rule for a running turn;
  14. the terminal decision for a last assistant message;
  15. compaction's exclusion from turn counting;
  16. the claim without a pause;
  17. the `no lease` refusal and `abandon`'s null-lease claim;
  18. the lapsed-lease condition on `abandon`'s claim;
  19. `abandon`'s single transaction, its children's cancellation and its workspace removal;
  20. the `no turn record` refusal;
  21. `WorkspaceLost` for unprepared calls and the loss's durable record;
  22. the reaping exemption for a running run's volume, `release` only under a lapsed lease and a dead current owner, and `release` judged by the run row rather than the workspace's label;
  23. the unknown-cost rule;
  24. the budget charged from events only;
  25. the tenancy predicate on listing, recovering and abandoning.

  Each time, the check that the removed subject guards fails.

Read P6-D21 to P6-D29 (SPEC.md's Phase 6 decision table) as well.

## The records

All are in `.genesis/project.json`; read each in full there.

- **DECISION-2f856b08 (owner, M61):** two parts of AC-119's subjects no kill in example 50 can show
  are declared, each shown by an M60 test: item 19's single transaction of `abandon`
  (`test_abandon_killed_before_its_commit_leaves_the_run_as_it_was`), and item 22's release only
  under a lapsed lease and a dead current owner, judged by the run row
  (`test_reaping_spares_a_recoverable_runs_workspace_and_releases_a_dead_owners_containers`). A gate
  test asserts both tests exist.
- **DECISION-d560656e (owner):** proof before gates; gates run once, at the end.
- **DECISION-c697f36c:** the review stopping rule (above).
- **DECISION-a7d6a1f5:** no vacuous check; a check that was never exercised reports None and fails.
- **DECISION-a00773b0:** the checks hold under a model that quotes earlier results.
- **DECISION-feb09ec7:** each kill waits a seeded random delay inside its state, except declared
  instants.
- **DECISION-31fda5a4:** a removal whose subject has a cover declares it, and a control shows the
  check still holds without only the cover.
- **KNOWLEDGE-1afcf6b2:** each check's witness is independent of the property it checks.
- **KNOWLEDGE-a39f780d:** the MCP fixture servers run on the base interpreter; example 49's server,
  which example 50 uses, puts the venv's site first so request metadata (the key) arrives.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `83c8872` (M60 approved). M61 is uncommitted. The gates ran on source hash
`6799ed200caa062ac26d69fa894591277c6c17db359a5c1fc31a9c81cc4f49d6` and passed: unit, regression (full suite), docker.

- **New, untracked:**
  - `scripts/50_recovery_contention.py` (1582 lines): example 50;
  - `tests/recovery_removals.py` (279 lines): AC-119's 25 removals, each with the clause it fails;
    run as `python tests/recovery_removals.py SUBJECT SCRIPT ARGS`, it takes the subject away in that
    process and runs the script (example 50 starts its processes this way under a removal);
  - `tests/test_recovery_contention.py` (406 lines): the unit gate. Its Docker tests (`-m docker`):
    ten example runs, the Docker removals, and the race test below.
- **Changed SDK files:** `agentsdk/postgres.py` (+46: `_ReleaseHold`,
  `PostgresWorkspaceStore.release_hold`), `agentsdk/workspace/manager.py` (+28/-2: `_reap`, `_held`);
  and the second repair (below): `agentsdk/handle.py` (`RunControl.pausing`), `agentsdk/loop.py`
  (set around the pause's `append_pause` write), `agentsdk/api.py` (`Runner.aclose()` waits for it).
  `git diff HEAD -- agentsdk/` shows them. **No new dependency.**
- **Changed test files:** `tests/test_crash_recovery.py` (+63, additions only: the race test on
  `FakeProvider`); `tests/test_durable_resume.py` (additions only:
  `test_aclose_inside_a_committed_pause_write_still_detaches_the_run`); `tests/test_distribution.py`
  (`EXPECTED_EXAMPLES` gains example 50).

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis.**

- **Configuration:** DATABASE_URL is in `.env`.
  - **Never print credentials or a connection string, and never read `.env` or `secret.json`.**
  - On a database error print the exception type only.
  - M61 makes no gateway call; example 50's model is scripted.
- **Host:** Windows 11 Home, Python 3.11, 16 CPUs.
  - **This laptop sleeps when idle, and on battery even a guarded run sleeps.** Run anything longer
    than a few minutes under a wrapper that holds
    `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`, after
    checking `(Get-CimInstance Win32_Battery).BatteryStatus` is 2 (mains).
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running. Example 50 kills its own child processes; check that
    none is left after you run it (look for both `python.exe` and `python3.11.exe`, and read the
    command line before you stop one: `ipykernel_launcher` processes are the owner's Jupyter
    kernels, leave them alone).
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running.** Never pull, build, prune, stop or restart anything; touch only your
  own containers, volumes and networks; the owner's redis containers stay. In Git Bash, a path meant
  for inside a container is rewritten as a Windows path: use `MSYS_NO_PATHCONV=1`.
- **Line endings vary by file,** and a scripted edit can change them. A mutant whose edit silently
  never applies looks exactly like a surviving one: assert the file changed before you run its test,
  and restore it byte for byte, verified by SHA-256. Run mutants with `python -B`, each in its own
  file (stale `.pyc` can load a same-sized mutant written within the same second). A monkeypatch can
  silently never fire: count its hits.
- **A mutant that survives** may mean the code is redundant, or that the test never reaches the state
  it guards. Show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m61r1-...`) and remove every row you write by
  their exact ids. A row left in a table `tests/conftest.py` tracks (including `paused_turns`,
  `workspaces` and `claim_leases`) fails the next test session (AC-44). A database trigger forbids
  un-removing a `workspaces` row. Example 50 removes its own tenancies (`SYN-ex50-*`) when it ends,
  unless it is itself killed.

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44). Check first that no other
  python or node process of yours is running.
- Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
- **Do not kill a gate or a test session mid-run;** a killed session leaves rows that fail the next.
- **Durations:** one example-50 run takes about 1–2 minutes on `FakeProvider` and about 70 s on
  Docker; the unit gate file over an hour (the removals start example 50 once each); the full suite
  about 2 h; the Docker gate several hours. Do not rerun the gates; their evidence is current. Run
  what you need to probe.
- **A watchdog dump is not a failure:** `tests/conftest.py` prints the asyncio tasks of any test
  still running after 300 s.

## Task under review

### Example 50

- **Kinds**, one owner process each, in two tenancies:
  - recovered: `started`, `model`, `recorded`, `assistant`, `stamp`, `paused`, `command`, `between`,
    `answered`, `compaction`, `mcp`, `child`, `fetch`, `recovering` (its recovery killed by a doomed
    process, then recovered again), `runaway` (the budget);
  - abandoned: `abandoned` (has a child), `unleased` (lease nulled after the kill), `unrecorded`
    (turn record removed after the kill);
  - live: three owners that live, their leases renewed.
- **Plans:** turn 1 is `[read, stamp, stamp]` (two stamps in one batch, for key distinctness); turn 2
  is `run_command`, which needs approval; the `paused` kind's turn 2 is `ask`, a custom tool needing
  approval that logs its own read of the decision.
- **Kills:** in-process (`os._exit(17)`) at the instants the docstring declares, through wrappers of
  the store and sink the example installs (a wrapper of `_insert_paused_turn` is also set in the
  writers' `__globals__`); driver-side after a seeded delay for the slow model call, stamp, command,
  MCP call, child and fetch. Kinds whose rows are edited after the kill (`recovering`, `unleased`,
  `unrecorded`) are held from the recoverers until released by a stdin line.
- **Recoverers**, two per tenancy, race to list, resume or abandon. Every 2 s they probe: another
  tenancy's runs, their own tenant's runs in another project, and the live runs (resume and
  abandon). The live owners' approval waits until each same-tenancy recoverer has printed its probe.
  A probe resumes the `stamp` kind with a Runner declaring `stamp` not idempotent and expects
  `mismatch: tools_sent`. The unleased and unrecorded runs are resumed first and must be refused
  `no lease` and `no turn record`. On Docker each pass that lists new runs reaps once (`NOTED`).
- **Witnesses:** each process writes a jsonl log of its tools' runs with their keys and call ids,
  its hooks, its commands' reads of the decision, and its scripted model's answers; the MCP server
  logs each key it received; the page server logs requests; the store and Docker are read directly.
- **The eight checks** are FR-207's bullets, in order. A check that was not exercised is None, which
  fails the run.

### The SDK repair

- **The race (found by example 50 on Docker, reproduced by a probe):** `_reap` read the released set
  in `resumable_runs`' query, then released each run's containers. A run claimed in between lost the
  command container its new owner had just started (`WorkspaceUnavailable` after 120 s).
- **`PostgresWorkspaceStore.release_hold(run_id)`:** checks out a pooled connection, opens a
  transaction, `SET LOCAL lock_timeout = '5s'`, then `SELECT ... FOR UPDATE` on the run's row with
  `status='running'`, top-level and leased. It returns a hold (`_ReleaseHold`) only if the lease is
  lapsed by `now()` and `is_dead(owner)`; otherwise, or on any exception, it closes everything and
  returns None.
- **`WorkspaceManager._reap`:** for each released run it takes the hold (`_held`, a shielded
  `to_thread`; on cancellation a done-callback closes a hold that arrives late); no hold, no release;
  the release runs inside `try` with the hold closed in `finally`. A store without `release_hold`
  releases as before.
- **Tests:** `test_a_run_claimed_after_reaping_chose_to_release_it_keeps_its_command`
  (`tests/test_crash_recovery.py`, `FakeProvider`): the reaping's spared-set read is gated; another
  Runner claims the run and starts a command; the reaping goes on; the workspace must not be released
  and the command must succeed. It fails with `holder = None` in `_reap`. The Docker test of the same
  race is `test_on_docker_a_run_claimed_after_reaping_chose_to_release_it_keeps_its_command`.

### The second SDK repair: aclose() inside a pause write (DECISION-7b17c266)

- **Found by the first full Docker gate run (2026-11-29):** that Docker race test failed once in the
  full session (it passes alone). Its first Runner saw the run's interruption listed as pending and
  called `aclose()`. A pause's interruptions and `paused_turns` row commit in one store call on a
  worker thread, but `RunControl.paused` is set only when that call returns to the event loop. In
  between, `aclose()` judged the run not paused, so it did not detach it and removed its workspace:
  the run, durably paused, lost its workspace (FR-193 detaches a run whose turn has its row).
- **Repair:** `RunControl.pausing` is set before the `append_pause` write and cleared once `paused`
  is set, or when the write fails or is cancelled. `aclose()` first polls (every 10 ms, within
  `_DETACH_SECONDS`, 30 s) until no live run is `pausing`, then judges which runs are paused. Polled
  because a run may be on another loop.
- **Tests:** `test_aclose_inside_a_committed_pause_write_still_detaches_the_run`
  (`tests/test_durable_resume.py`) holds `append_pause` after it commits, checks the rows exist and
  the run is not yet `paused`, calls `aclose()` inside the hold, releases it, and requires
  `RunDetached`. With the wait in `aclose()` disabled it fails (the run is never detached). The
  Docker race test now waits until its first Runner's view is `waiting` (an exact pause), fails
  loudly if it never is, and checks the paused run's volume is kept after `aclose()`.

### How the author checked it

- Example 50 on `FakeProvider` (seeds 1 and 2, quote mode) and ten times on Docker.
- Every removal's clause matched by its own run of example 50, and each clause regex checked against
  the subject it names. The cover control for item 18.
- The race fix's mutant (`holder = None`) killed by the `FakeProvider` race test.
- The non-Docker tests of the 15 files touching the changed modules: 984 passed.
- The Docker tests of `tests/test_recovery_contention.py` and `tests/test_crash_recovery.py`:
  example 50 passed 10 of 10 on Docker after the example fixes in rows 26 and 27 below.
- A first full gate run: unit and regression passed except one distribution check (row 28); the
  Docker gate then failed only on the race test (row 29). After the second SDK repair: its new test
  and its mutant, the Docker race test alone, and the non-Docker tests of the files touching pauses,
  leases and approvals. Then the three gates, once, on the hash above.

## The pre-review and its repairs

The pre-review's 25 findings, read against the code before the SDK repair. A missing or false row is
itself a finding.

| # | What it was | Disposition |
|---|---|---|
| 1 (blocking) | Removal 12 removed the outcome-unknown rule, not the `idempotent` comparison on resume | Fixed: removal 12 strips `idempotent` from both sides in `Runner._resume_mismatch`; a probe resumes the stamp kind declaring `stamp` not idempotent, expecting `mismatch: tools_sent`; clause `resumed with its stamp declared otherwise: resumed` |
| 2 (blocking) | Removal 22 showed only the exemption; the release's conditions and the label rule fail no check | The exemption fails on Docker (`DOCKER_ONLY`). The release's conditions are declared, shown by M60's test (DECISION-2f856b08). Probing the label rule led to the race, now fixed in the SDK (above) |
| 3 (blocking) | No removal mapped to check 2 (approval); removals 4 and 8 pinned the same clause | Fixed: removal 4 drops the paused calls' interruption ids, clause `paused: its ask ran with no approval decided` (check 2); removal 8 pins `cost None, its row's None, after a clean pause` |
| 4 | The `resume` refusals of removals 17 and 20 never exercised | Fixed: recoverers resume the unleased and unrecorded runs before abandoning; clauses require the refusal |
| 5 | Removal 19 showed one of three subjects | The workspace removal runs on Docker too (`ON_DOCKER_TOO`, `a workspace of ended run ... remains`); the single transaction is declared (DECISION-2f856b08) |
| 6 | Three clause regexes matched something other than their subject | Fixed: removal 7's names the `live` kind; removal 21's requires both `WorkspaceLost False` and `the loss recorded 0`; removal 25's also requires `listed another tenancy's runs` |
| 7 | Removal 9 used `id(self)` | Fixed: `os.getpid()` |
| 8 | Check 5 weak and timing-dependent | Fixed: probes repeat every 2 s; the live owners' approval waits for each recoverer's probe; a live run listed recoverable is a problem |
| 9 | Tenancy probes made once, before most kills | Fixed: repeated every pass |
| 10 | Check 8 vacuous on `FakeProvider`; its Docker witness the SDK's own row | Check 8 now says "(on Docker)" and is judged on Docker; on Docker one reaping per pass that lists new runs. Judge the witness |
| 11 | Clauses resting on `ModelCalled` events alone | Partly: the scripted model logs each answer, and "answered makes no call again" and the model-turn clause read that log. The budget clause still reads `ModelCalled` events, since FR-204 defines spend by them. Judge it |
| 12 | Reader threads could saturate the default executor | Fixed: one daemon thread per process |
| 13 | Recoverer errors swallowed into a pass | Fixed: `FAILED-RECOVER` and `DECIDE-FAILED` lines are check 1's problems |
| 14 | The timeouts test missed limits | Fixed: the stamp tool's timeout, example 49's 30 s hang and `call_timeout` |
| 15 | The unrecorded kind's calls not checked `OutcomeUnknown` | Fixed: in `CUT` |
| 16 | The unleased and unrecorded row edits raced the recoverers | Fixed: held until released |
| 17 | `INSTANT` unused; declared instants incomplete | Fixed: removed; the docstring declares every instant, `started` included |
| 18 | `pages` unused; no check of the fetch kind's fetch again | Fixed: the page server's requests are counted |
| 19 | Key distinctness only across runs | Fixed: two stamps in one batch |
| 20 | Budget limit one call loose; removal 24's regex matched a token mismatch | Not changed: the limit is FR-204's declared overshoot (a call per running agent plus one unrecorded per crash); the clause names `spent ... over`. Judge it |
| 21 | `rmtree(ignore_errors=True)`; killed owners' stdio servers orphaned | Not changed: the folder is the example's own temp folder; orphaned stdio servers are declared (FR-205, P4-D25). Judge it |
| 22 | `docker version` with no timeout in teardown | Fixed: timeout, and no CLI treated as no Docker |
| 23 | `left == 0` read straight after killing owners | Fixed: retried before asserting |
| 24 | Self-killed exit code never asserted | Fixed: an exit other than 17 is a problem |
| 25 | Check 6 read `RunResult` cost only | Fixed: the terminal row's `cost_usd` too |

Found by the author after the pre-review, on Docker and in the gates:

| # | What it was | Disposition |
|---|---|---|
| 26 | Docker runs failed `WorkspaceUnavailable` after 120 s: one recoverer resumed six runs under the default four workspace slots (timing ruled out reaping and the release hold: reap at most 16 s, hold at most 0.25 s) | Fixed: the example's Runners take `max_concurrent_workspaces=2 * len(KILLED_KINDS)` |
| 27 | A live owner's approval never asked within 60 s: Docker creating every owner's workspace at once took 24–76 s | Fixed: every wait for an owner's point past its first workspace is `REACH = SETUP_SECONDS + 60`, and `RECOVERING = REACH + LEASE * 16 + 2 * SLOW`; the timeouts test asserts both |
| 28 | The work folder passed to children as `EX50_WORK`, a variable `.env.example` does not name (the distribution test failed in the regression gate) | Fixed: a hidden `--work` argument instead |
| 29 | The Docker race test failed in the full Docker gate: `aclose()` inside a committed pause write removed the paused run's workspace | The second SDK repair (above), its own test, and the race test's exact pause wait |

### Edits to approved tests (NFR-60's entries, and nothing else)

Check each by content (`git diff HEAD -- tests/`).

- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `50_recovery_contention.py` ("`EXPECTED_EXAMPLES`,
  for examples 49 and 50").
- `tests/test_crash_recovery.py`: one test added, nothing edited. Say if it should live elsewhere.
- `tests/test_durable_resume.py`: one test added (the second repair's), nothing edited.

## Attack these first

Give an explicit result for each item: "probed: ..." with what you ran, or "not probed".

1. **The race repair.** Can a claim and a release still interleave so that a claimed run loses a
   container, proxy or network (read `_claim`'s locking in `agentsdk/postgres.py` against
   `release_hold`)? Is anything released with no hold? Is a hold ever leaked (a connection not
   returned, a transaction left open) on cancellation, timeout or exception? What happens when the
   lock wait times out, and when the run ends between the query and the hold? Does the repair change
   anything for a store without `release_hold`, or for a run that is not released?
2. **Vacuity (DECISION-a7d6a1f5).** Can any of the eight checks report True with nothing exercised?
   Run example 50 once with a removal of your choosing and once clean.
3. **Witnesses (KNOWLEDGE-1afcf6b2).** For each check, is its witness independent of the property?
   Findings 10, 11 and 20 above.
4. **FR-207 coverage.** Is every bullet checked as written: recovered by exactly one process and
   completed once or abandoned once; approval; keys; finished calls and hooks; live leases; spend;
   tenancy; volumes?
5. **AC-119.** Does each of the 25 removals take away what it names (read each against the SDK), and
   is its clause the subject's own (not satisfied by another part of the removal or another check)?
   Are the declared parts (DECISION-2f856b08) the only ones not shown, and do the M60 tests named
   really show them? Is item 18's cover and control as DECISION-31fda5a4 states?
6. **Kill points.** Does each kind die where it says (running, paused, recovering, claim lease
   held), not before or after? Are the instants exactly those the docstring declares
   (DECISION-feb09ec7)?
7. **Robustness and cleanup.** Leaked processes, rows, temp folders or Docker objects after a run,
   including a run that fails. Connection headroom with every process on one database.
8. **The aclose() pause wait (DECISION-7b17c266).** Can `pausing` be left set (any exit from the
   write: exception, cancel, takeover, detach, a store that has no `append_pause` path), so that
   every later `aclose()` waits its 30 s? Is there still an order in which a committed pause is
   judged not paused, including a run on another loop? Can the wait detach a run that is not paused,
   or delay a run that is not pausing? Is the new test exact, and does its mutant fail for the reason
   claimed? Do the older detach tests that wait only for a pending interruption rest on this now?
9. **NFR-60, NFR-62, NFR-63.** Do the SDK repairs change anything for a run never recovered? Can any
   side effect be repeated, or any tenancy crossed, in example 50's runs?
10. **The test edits** above.

## Declared limitations: known, recorded, NOT findings

- **DECISION-2f856b08:** abandon's single transaction, and reaping's release only under a lapsed
  lease and a dead owner judged by the run row, are not shown by example 50; M60's tests show them.
- **The instants** example 50's docstring declares (each killed as it happens, not after a delay).
- **Everything FR-204 and FR-205 declare** (M60's review prompt lists them): unknown spend and the
  budget overshoot, the lease window by suspension, a provider without `release`, a crash nobody
  recovers, a dead process's stdio MCP servers, a plan's rows on abandon.
- **A release whose lock wait exceeds the bound** is skipped until a later reaping (FR-205's "waiting
  at most a few seconds").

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
