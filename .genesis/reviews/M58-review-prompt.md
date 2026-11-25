You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M58, round 1. Use a fresh session: Fable 5.2.** M58 was implemented by Opus 5.5. Its
pre-review ran three rounds: round 1 by Opus 5.5 and Sonnet 5.5, round 2 by Sonnet 5.5 (running
tests) and Opus 5.5 (reading), and round 3 by Sonnet 5.5 (reading). If your session holds any memory
of an M58 review or pre-review, say so and ask for a fresh one.

M58 is Phase 6 increment 1's exit signal (FR-201, AC-116). M55 to M57 built leases, claim-lock
leases and durable pauses: a paused run whose process dies is resumed by another process once its
lease lapses. M58 adds **no SDK code**. It adds an example, `scripts/48_durable_contention.py`, that
runs general agents of two tenancies in many processes on one Postgres store, kills processes at
chosen points, and judges eight checks against the store, the page server it runs and each process's
own output. It also adds a test file that shows each check holds, that each fails without its subject
(21 removals, AC-116), and that each clause of each check can fail.

**What you are judging** is whether example 48 is a true exit signal:
- each check witnesses what FR-201 says it does;
- no check can pass when its subject did not happen;
- each removal fails the check that names it, for its own reason;
- the example is free of races that would let it pass or fail by luck.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding.

## The requirements, verbatim

### "#### M58: the exit signal"

- FR-201: **The exit signal** is a test and an example. `scripts/48_durable_contention.py`, its `--offline` mode as example 46's, runs general agents of two tenancies in several processes on one Postgres store, their starts shuffled with random delays; processes are killed at random points while runs are paused, while prepared calls run, while a claim lease is held, and while leases are renewed. The checks:
  - every pause killed with its process is decided and resumed by exactly one other process, and each resumed run completes once;
  - no call of a tool not idempotent runs twice, and every call cut off is reported `OutcomeUnknown`;
  - the results of a paused turn's earlier calls survive, in position;
  - a live owner's run is never taken over, and a run whose owner the example replaces in the store writes nothing after;
  - a killed claim holder's key is taken after its lease lapses, and its stale write is refused;
  - spend after resume continues from before, within one call per running agent of its ceiling;
  - nothing of one tenancy is listed, decided or resumed by the other;
  - after every process ends, no workspace of a run that ended remains, and, on Docker, no workspace of a paused run was reaped.
  - **Checked against the store, the provider and each process's own output,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Non-functional

- NFR-55: A run that never pauses behaves as it did before M55: the same requests, events, messages and manifest. On Postgres its `runs` row also carries `owner` and `lease_expires_at`, and FR-191's owned writes are conditioned on its owner; on the in-memory store nothing changes. Claim-locks keep FR-95's keys, waits and results. The existing tests pass, with only these edits, each listed in the review prompts and each made by the milestone it names, which makes no edit named for another:
  - `tests/conftest.py`'s `_TRACKED` gains `claim_leases` (by `lock_key`, M56) and `paused_turns` (by `run_id`, M57) (AC-44, NFR-16);
  - `tests/test_general_preset.py`'s last-migration assertion, by each milestone that adds a migration (M55's `0029`);
  - `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains three entries, example 46 (M55), 47 (M57) and 48 (M58), whose `--offline` modes its offline-run test runs as FR-194 states;
  - FR-195's claim-lock tests coupled to the advisory lock or to holding a pooled connection (M56): `tests/test_claim_lock.py`'s two-process tests, `tests/test_gate_carried.py`'s C6 and lock-space tests and its W2 interrupt test, which calls the advisory lock's helpers, `tests/test_claim_lock_followup.py` and `tests/test_w2_window.py`;
  - `tests/test_workspace_tools.py`'s kill test of a container left standing, which shortens the Docker provider's kill deadline and asserts the kill waited for the container and raised within it (DECISION-3c2fcaeb, DECISION-01b88fa4, M56);
  - `tests/test_approvals.py`'s expired `decide`, which now records its `expiry` decision (FR-192, M55);
  - `tests/test_interruption_record.py`'s read-back interruption, compared with the item as stored (FR-192, M55);
  - `tests/test_telemetry.py`'s `_scrub`, which drops the `owner` column with the other ids (M55);
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, whose entries name the input wait's owned reads and its expiry (FR-191, FR-192, M55);
  - `tests/test_phase2_readiness.py`'s no-direct-connect test, which allows the one connection of the lease renewer's own, in `lease_connection` (P6-D14, M55);
  - `tests/test_run_leases.py`'s `test_the_runs_own_approval_writes_each_carry_its_owner`, whose spy also counts each interruption a paused turn writes through `append_pause` as an `interruption` write carrying `append_pause`'s owner (FR-196, M57);
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, which gains `RunLeaseLost`, now imported at the module's top (FR-193, M57);
  - `tests/test_mcp_client.py`'s untrusted-results test, whose `call_timeout` is 3 s instead of 1 s: the error's rich traceback, measured at 0.6 to 0.9 s, raced the 1 s bound and failed the test at M56's commit too (M57);
  - `scripts/36_sandbox_contention.py`'s fake "a Runner killed mid-command" path, whose stand-in Runner holds its lease as the gone process it plays, so reaping by the lease holder's process still takes its workspace (FR-199, M57).
- NFR-56: At most one process drives a run. A run is taken over only by FR-197's single claim after its lease lapsed, FR-191's owned writes are conditioned on its owner, and an owner that finds itself taken over stops its work and writes nothing more; proved under contention, with processes killed, on Postgres. The window between a lease check and a call's step 6, and the writes FR-191 leaves unconditioned, are declared.
- NFR-57: A resumed run never repeats a side effect it may already have caused: no finished call and no `before_tool` hook runs again, and a started call of a tool not idempotent is reported `OutcomeUnknown`, never re-run (P6-D3).
- NFR-58: Durability never crosses tenancy. Listing, deciding, resuming, reattaching a workspace and taking a claim lease are each confined to the caller's tenant and project, and a refusal never names another tenancy's run (NFR-2, NFR-25).

### Acceptance

- AC-116: FR-201, the exit signal: example 48 holds every check ten times on `DockerProvider`, its starts shuffled and its processes killed at random points, and the gates hold it on `FakeProvider`. Each check fails without its subject: a test removes, in turn, the lease check on resume, the claim, the renewer, the owner condition on writes, the lease check before a call's step 6, the `started` record, the atomic pause write, the holder check on claim writes, the claim lease's renewal, the paused turn's record, the outcome-unknown rule, the spec and configuration comparison, the `WorkspaceLost` rule, the orphans' cancellation, expiry by the database's clock, `aclose()`'s detach and its write suppression, the renewer dropping a detached run, `aclose()`'s workspace exemption, the reaping exemption, and the tenancy predicate on listing and resuming, and the check it guards fails.

## The records

All are in `.genesis/project.json`; read each in full there.

- **DECISION-a00773b0 and DECISION-a7d6a1f5 (pre-flight rules for every exit signal):**
  - every check holds under a model that quotes earlier tool results verbatim;
  - no check is vacuous: a result it cannot judge is a failure, not an omission;
  - every timeout a check relies on is compared against those in force.
  FR-201 names both.
- **DECISION-77da1713 (M58 pre-flight, owner):** the claim lease comes from the built-in `fetch_url`,
  pointed at a slow page server the example runs on 127.0.0.1.
- **DECISION-31fda5a4 (owner):** three of the 21 removals never fail their check alone, because another
  safeguard always catches the fault first. Each is removed together with its cover. A cover-only
  control shows that the subject alone keeps the clause its removal fails.
- **DECISION-ed7b1128 (owner):** mutation found clauses no removal exercises. Every clause gets a
  fast test that feeds the checks a recorded witness broken in that clause alone. The started-record
  removal also runs on Docker.
- **DECISION-1450acad (owner, pre-review round 1):**
  - a waiting fetcher: a run of the same tenancy and project fetches the dead holder's page while its
    lease holds;
  - a runaway: the `paused` kind keeps calling once resumed, under a 0.009 USD ceiling, and must end
    `budget_exceeded`.
- **DECISION-a8136b39 (owner, pre-review round 2):** the runaway's total spend is at most the ceiling
  plus one call. Its check-5 half is amended by DECISION-00df59c9.
- **DECISION-00df59c9 (owner):** check 5 attributes the page's second request from the waiter's FR-95
  record (`took_result`) and requires that request after the dead lease's expiry, by the page
  server's database-clock stamp. `run_events.timestamp` is written from the app's clock, so it is not
  used.
- **DECISION-c697f36c:** the review stopping rule (above).
- **The SPEC amendment (owner-approved at M58's start; spec and plan re-approved):** NFR-55 gained
  three entries for edits M57 made (the MCP inventory, the MCP `call_timeout`, example 36's fake
  path). `git diff HEAD -- SPEC.md` shows exactly them.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `51cbfe0` (M57). M58 is uncommitted.

- **New, untracked:**
  - `scripts/48_durable_contention.py` (1210 lines);
  - `tests/test_durable_contention.py` (754 lines; the gate file: 107 tests, 95 without Docker, 12
    marked `docker`);
  - `tests/durable_removals.py` (264 lines: the 21 removals, as exact-source rewrites).
- **Changed:** `SPEC.md` (above) and `tests/test_distribution.py` (below). **No SDK file changes; no
  new dependency.**

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL is in `.env`.
  - **Never print credentials or a connection string, and never read `.env` or `secret.json`.**
  - On a database error print the exception type only.
  - M58 makes no gateway call; its model is scripted.
- **Host:** Windows 11 Home, Python 3.11.
  - **This laptop sleeps when idle, and on battery even a guarded run sleeps.**
    - Run anything longer than a few minutes under a wrapper that holds
      `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`.
    - Check `(Get-CimInstance Win32_Battery).BatteryStatus` is 2 (mains) first.
    - Before calling any delay real, compare wall time with monotonic time.
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running.
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running**, with the workspace image present.
  - **Never pull, build, prune, stop or restart anything.** Touch only containers, volumes and
    networks your own probes create; the owner's own containers (redis among them) stay.
  - At the end, report how many `agentsdk.run`-labelled containers and volumes remain: 0 of yours.
- **Line endings vary by file,** and a scripted edit can change them.
  - A mutant whose edit silently never applies looks exactly like a surviving one. Assert that the
    file changed before you run its test, and restore it byte for byte, verified by SHA-256.
  - **Example 48's workers re-read the script each time one is spawned.** An edit made while any
    example run is under way changes the code its later processes run.
  - A mutant that survives may mean the code is redundant, or that the test never reaches the state
    it guards. Show which before you report it.
- **Rows:**
  - The gate file's tenants are `SYN-m58-<hex>` and `SYN-m58-<hex>-other`, removed by its fixture.
  - Use tenants of your own (for example `SYN-m58r1-...`).
  - Remove every row you write, by your tenants' exact ids, through example 48's own `_remove(dsn,
    tenants, docker)`, which also deletes their `claim_leases` by exact key prefix.
  - A row left in a table `tests/conftest.py` tracks fails the next test session (AC-44).

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44).
  - Check first that no other python or node process of yours is running.
  - The owner's Jupyter kernels run as `ipykernel_launcher` processes. Identify them by command line
    and leave them alone.
  - Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
  - **Do not kill a gate mid-run.**
- **Test names contain spaces** (they are the removals' and clauses' names).
  - Select them by full node id in quotes, e.g.
    `"tests/test_durable_contention.py::test_without_its_subject_the_check_that_names_it_fails[the renewer]"`.
  - A `-k` expression does not match the spaces, and silently selects fewer tests.
- **Gates:** run `genesis gate . M58-durable-contention --timeout 10800000` in the background, kept
  awake:
  - unit: the gate file without Docker;
  - regression: the full suite;
  - docker: the Docker-marked workspace suites and the gate file's 12.
  Durations are below.
- **Example 48:** `python scripts/48_durable_contention.py --offline`, `--postgres [--seed N]`, and
  `--postgres --docker`.
  - One `--postgres` run takes about 2 to 2.5 minutes.
  - A removal test takes about 2 minutes, since its resumers try for their full time.

## Task under review

### What M58 builds

**Example 48's processes.** Each `--postgres` run starts the following, all with real `Runner`s on one
store:
- **Owner processes**, one per kind:
  - `paused`: killed while paused on its approvals. It is also the runaway: resumed, it reads on until
    its budget stops it.
  - `command`: killed while its prepared command runs.
  - `fetch`: killed while its `fetch_url` holds the page's claim lease, its request at the page
    server.
  - `child`: killed while its spawned child runs.
  - `closed`: its Runner's `aclose()` detaches it while its command runs.
  - `replaced`: the example takes its run's lease in the store, as another owner would.
- **Three `live` owners**, never killed. Two of them in one tenancy fetch the same `shared` page at
  once.
- **Two resumers per tenancy.** Each tries the other tenancy's runs and interruptions first, then
  decides and resumes its own until each has ended or been taken.
- **A `wait48` run in the parent:** right after the fetch owner is killed, it fetches the dead
  holder's page while the dead lease holds.
- **On Docker only, a `note48` run:** a resumer meeting its first pause whose owner is gone runs one
  of its own first, so that its Runner's reaping (which runs before a Runner's first workspace) meets
  that paused run's workspace.

The tenants, kinds and stop timings come from a seeded random draw.

**The eight checks** (`CHECKS`, judged in `_checks`) read three things:
- the store;
- the page server's request stamps, taken with the database's `now()`;
- each process's own stdout lines: `RUN`, `RAN`, `DONE run status tokens error`, `LEASELOST`,
  `DETACHED`, `KEPT`, `RESUMED`, `REFUSED`, `MISMATCH`, `RESUMED-CHANGED`, `FOREIGN-*`, `LISTED`,
  `DECIDED`, `NOTED`, `QUOTED`, and the evidence-only `GAVE-UP` and `EVENTS`.

`check()` returns:
- **False** whenever a problem was found;
- **None** when no problem was found but the check's subject never happened (DECISION-a7d6a1f5);
- **True** only when the subject happened and nothing was wrong.

**The tests** (`tests/test_durable_contention.py`):
- **Example 48 holds every check:** for seeds 1, 2, 3, and for seed 7 under a model that quotes its
  paused turn's results (`--quote`, DECISION-a00773b0).
- **The removals (AC-116):**
  - 20 removals on FakeProvider, each failing the check it names;
  - where `durable_removals.CLAUSES` names it, failing on the subject's own clause;
  - 3 cover-only controls (DECISION-31fda5a4).
- **The do-nothing test:** a model that declines passes no check.
- **The timeouts test** (DECISION-a7d6a1f5).
- **The recorded-witness tests (DECISION-ed7b1128):**
  - a module fixture runs seed 7 once, recording every store read;
  - `Witness` replays them, so each of `CLAUSES_PINNED`'s 59 entries breaks one clause and must fail
    its check on that clause, or, for an exercised clause, leave it None;
  - the fixture also plants another tenancy's stray lapsed lease on the same page, for the
    dead-holder's-key test.
- **On Docker (12 tests):**
  - example 48 holds every check, ten times (seeds 480 to 489);
  - the reaping exemption's removal and the started record's removal, on their own clauses
    (`ON_DOCKER`).

### How the author checked it

- **Mutation:** five rounds on the checks' clauses (appendix).
- **Docker:** before review, 22 Docker tests in a row on the final resumer: the 12, then the ten
  example runs again. All passed.
- **Intermittent failures found and their causes:**
  - **2 in 25 Docker runs, before the last resumer fix.** The `EVENTS` line showed the cause: a resumer
    read a run's pauses with their owner still live, so did not decide them; the lease lapsed before
    its `resume()`, which succeeded; and the run waited on undecided approvals until the resumer's
    `aclose()` detached it. The resumer now decides what is still pending after a resume succeeds.
  - **1 in 32 FakeProvider runs, earlier, never reproduced.** Its message was cut short. The same race
    is a plausible cause (round-2 reviewer: consistent, not shown).
- **The gates, one source hash (`666123a3…bf21`), all exit 0, no Kernel-Power standby event during them** (`.genesis/evidence/M58-durable-contention-*.json`):
  - unit (`tests/test_durable_contention.py`, Docker deselected): 95 passed, 12 deselected in 57 min 37 s.
  - regression (the whole suite without Docker): 4206 passed, 235 deselected in 1 h 45 min.
  - docker (the Docker list plus this file's 12): 235 passed, 1591 deselected in 2 h 7 min.
  A first run of all three passed on the previous hash (`d4db41ec…0563`) before round 5's survivor; they were rerun after its four pins and the deleted condition.

## The pre-review and its repairs

**Round 1 (Opus 5.5 ran tests; Sonnet 5.5 read).**

| Finding | Severity | Repair | Pinned by |
|---|---|---|---|
| O-F1: check 5 found the dead holder's key by `LIKE %tag%`, so it judged another tenancy's stray lapsed lease (a real leftover) | blocking | the key is matched on `["fetch",tenant,project,` and the page URL | `test_the_dead_holders_key_is_its_own_runs_not_another_tenancys` (the fixture plants a stray) |
| O-F2: the claim wait on a dead holder's key was never shown (the resumed fetch starts only after the run lease lapses, the claim lease's tick) | should-fix | DECISION-1450acad's waiter; check 5 needs its FR-95 wait record | pins "the waiting run never waited", "the waiting run failed", "no run waiting on the dead key", "the page fetched before the lease lapsed" |
| O-F3 / S-2: a run failing part-way skipped `_remove` | should-fix | `postgres` wraps `_postgres` in try/finally | (by reading) |
| O-F4: on Docker, a missing `ran.txt` counted as one run | should-fix | count lines equal to `ran` | `test_on_docker_the_command_is_counted_by_the_lines_it_left` |
| O-F5: no test under a quoting model | should-fix | `--quote` | `test_example_48_holds_under_a_model_that_quotes_earlier_results` |
| O-F6 / S-6: lapse margin 1 s; unchecked waits | should-fix | `LAPSED = LEASE + 2`; the stops' waits are `_need` (a timeout names its moment and fails check 1) | timeouts test |
| O-F7 / S-1: clauses without pins | should-fix | pins for each | `CLAUSES_PINNED`; mutation round 5 |
| O-F8: the timeouts test compared too little | should-fix | `SLOW`/`STUBBORN` against `max_command_seconds` and `approval_timeout`, `LAPSED`, `CEILING` | timeouts test |
| S-3: check 8 on FakeProvider never asserted the live runs' workspace rows | should-fix | exercised needs each | pin "a live run's workspace never recorded" |
| S-4: check 6's ceiling half could never fail (ceiling 1 USD) | should-fix | DECISION-1450acad's runaway | pins "the runaway not stopped by its budget", "the runaway never ended" |
| S-5: check 5 never proved the shared key contended | should-fix | exercised needs a live SHARED owner's wait with `took_result` | pin "no live owner waited on the shared key" |
| S-11: deciders `{None}` passed | should-fix | superseded by round 2's N2 | (round 2) |
| O-F9 / S-10, S-7, S-8, S-9, S-12, S-13 | note | declared or verified (below) | |

**Round 2 (Sonnet 5.5 ran 86 FakeProvider tests on the code then current; Opus 5.5 read).** Sonnet
found nothing blocking.

| Finding | Severity | Repair | Pinned by |
|---|---|---|---|
| **Found by the full unit run:** `EX48_QUOTE`, read from the environment, failed NFR-10's `.env.example` test | — | a hidden `--quote` flag passed to every worker | `test_the_readme_license_and_env_example_are_honest_and_complete`, the quote test |
| **Found by the Docker runs:** the resumer race above | — | decide after a successful resume | 22 Docker runs |
| Opus S1: check 6's bound (ceiling + one call per agent = 0.012) passed a budget begun again at resume (0.012) as well as one carried (0.009) | should-fix | DECISION-a8136b39: the runaway's limit is ceiling + one call | pin "the runaway's budget begun again at its resume" |
| Opus S2: check 1 accepted the runaway `failed` for any reason | should-fix | DONE's status and error must be (`failed`, `budget_exceeded`) | pin "the runaway failed for another reason" |
| Opus S3: evidence predated the last changes | should-fix | the gates, on the final files | gates |
| Opus N2: the decider clause was existential and never read `decision` | note | every decision on the run is `approve` by a named principal | pins "one pause rejected", "one pause ended by its expiry", "decided with no person named" (a standing approval) |
| Opus N3: check 5 judged the page's second request, which may be the resumed fetch run's | note | DECISION-00df59c9 | pins "the page fetched before the lease lapsed", "the waiter took a result fetched before the lease lapsed" |
| Opus N4 / Sonnet 1: the `replaced` kind's waits were bare `_until` | note | `_need` | check-4 removals rerun: 5 of 5 fail check 4 |
| Opus N5: the parent waited 360 s per resumer; a resumer may run 120 s + 180 s per handle | note | `RESUMING + ENDING * own + 60` | (by reading) |
| Opus N6: the `EVENTS` read was unguarded inside an except | note | its own try | (by reading) |
| Sonnet 2: `_remove` deleted leases by `LIKE %tenant%` | note | `starts_with(lock_key, '["fetch","<tenant>",')` | (used to remove a stopped run's lease) |
| Opus N1, Sonnet 3, Sonnet 4 | note | declared (below) | |

**Round 3 (Sonnet 5.5, read-only):** it verified every round-2 row and found nothing blocking or
should-fix. Its open question was whether, under "the renewer" removal, check 4 is False and not
None; the rerun shows False. So pre-review stopped under DECISION-c697f36c.

### Edits to approved tests (NFR-55's M58 entry, and nothing else)

- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `48_durable_contention.py` (SPEC.md
  NFR-55: "gains three entries, example 46 (M55), 47 (M57) and 48 (M58)").

`git diff HEAD -- tests/ scripts/` shows exactly this.

## Attack these first

1. **Vacuous checks.** For each of the eight, find a run in which its subject did not happen and the
   check is True. Use the do-nothing model, a removal, or a perturbed recorded witness. Name the line
   you would change.
2. **Witness independence (KNOWLEDGE-1afcf6b2).** Does any check read the property it witnesses from
   the code under test rather than from the store, the page server or a process's own line? In
   particular:
   - check 5's claim wait (the waiter's FR-95 record is written by the code under test);
   - check 6's spend (summed from `ModelCalled` payloads);
   - check 8 on FakeProvider (workspace rows).
3. **The removals.**
   - Does each fail the check it names for its own reason, not the ceiling's, a `NeverCame`'s, or a
     crash's?
   - Are the three covered pairings and their controls sound?
   - Is any removal's text rewrite applied somewhere other than where its subject is enforced?
4. **The resumer's decide-after-resume.** Can it make check 1's "decided by another" true for a run
   no other process decided? Can it hide any removal?
5. **Races.**
   - Find an interleaving that makes a check pass or fail by luck: the kill points (`_need`, the
     0.5 s Docker sleep), `LAPSED`, the waiter against the resumed fetch, `HELD` against fetch_url's
     15 s, the runaway against `ENDING`.
   - Run example 48 yourself as often as you can afford, on FakeProvider and on Docker.
6. **Check 5 and DECISION-00df59c9:** the attribution, the DB-clock comparison, and the stale write.
7. **Check 6 and DECISION-a8136b39:** can a normal run exceed its limit, or a reset budget stay
   within it?
8. **Cleanup:** after a passing run, a failing run, a stopped run and a Docker run, does any row,
   claim lease, container or volume remain?
9. **FR-201 and AC-116:** anything they require that is not built or not tested, including FR-201's
   "while leases are renewed" and the `--offline` mode.

## Declared limitations: known, recorded, NOT findings

- **The FR-95 record and `run_events.timestamp` are the SDK's own.**
  - Check 5's "waited" reads the waiter's FR-95 `wait` record.
  - The page server's stamps (database clock) are the independent witness of when the page was
    requested.
  - Event timestamps (app clock) judge nothing.
- **`GAVE-UP`** is routine: the example holds the `replaced` run as its new owner until the resumers
  end, and a run resumed by one resumer stays "live lease" to the other.
- **"Killed while leases are renewed" (S-13):** the live owners' leases are renewed throughout while
  the others are killed. No process is killed inside a renewal's own transaction.
- **The `child` kind** is killed half a second after its child's row exists; the child's model call
  sleeps `SLOW`, so the child is still running.
- **The `replaced` kind** is replaced while its command runs on FakeProvider, and while paused on
  Docker.
- **NFR-57 and NFR-58** are witnessed by example 48 only as far as FR-201's checks go (checks 2 and 7).
  The rest is M55 to M57's tests (S-9).
- **The claim key** is matched by its JSON prefix, which assumes `claimlock.lock_key`'s separators. The
  dead-holder's-key test fails if they change.
- **Check 6's label** still says "within one call per running agent of its ceiling" (FR-201's words).
  For the runaway it is stricter: one call (DECISION-a8136b39).
- **`--quote`** runs on FakeProvider only. The quoting is in the scripted model, not the provider.
- **Timing (S-12):** a removal test takes about 2 minutes; the unit gate runs over an hour.
- **pytest's `faulthandler_timeout = 300`** prints every thread's stack once for a test over 5 minutes.
  It fails nothing; one removal test did so once (unit3), while waiting on its processes, not in a
  `_need`.

## Rules

- **Do not fix the code.** Report defects; the implementing session repairs them.
- **Gates are computed, never narrated.** Paste real command output for anything you assert.
- **Approve if it is sound.** A defect must be reachable and must matter. List every finding, and mark
  which you would block on.
- **Save every probe script** under a folder of your own in the system temp directory, and say where.
  Leave nothing in the repository, not even a scratch file at its root or a `__pycache__` it did not
  have.
- **Clean up** every folder, process, row and Docker resource you create, and say what you removed.
  Stop every process you started before you report.

## Recording your decision

Use **single quotes** around `--reason`, and keep apostrophes, backticks and `$` out of it.

```bash
# pass
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control approve . M58-durable-contention --gate independent-review \
  --human '<your name>' --reason '<what you verified, and any caveat>'

# fail
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control reject . M58-durable-contention --human '<your name>' --reason '<the defect>'
```

Then report what you checked, what you ran, the result for each attack item (and each ledger row),
and your verdict. Do not commit or publish anything.

## Appendix: the author's mutants

Each mutant weakens one clause of one check in `scripts/48_durable_contention.py`. The runner
asserts the edit applied once, runs the killing tests, and restores the file, verified by SHA-256.

- **Round 1 (`mutants.py`, killers: each check's removal tests):** 44 mutants, 12 killed, 32 survived.
  The survivors led to DECISION-ed7b1128: each clause gets a recorded-witness pin.
- **Round 2 (`mutants2.py`, killers: the removal tests, the do-nothing test, the first pins):** 44 mutants, 1 error, 35 killed, 8 survived.
  Its 8 survivors and 1 error (a check-8 pin that did not yet run) were pinned after pre-review round 1
  (O-F7 / S-1). Round 5 reruns them against those pins.
- **Round 3 (`mutants3.py`, the clauses pre-review round 1's repairs added or changed; killers:
  the pins, the dead-holder's-key test and the Docker replay tests):**
  - F1 key unscoped: KILLED by test_the_dead_holders_key_is_its_own_runs_not_another_tenancys
  - waiter waited: KILLED by test_each_clause_fails_its_check_alone[the waiting run never waited]
  - waiter status: KILLED by test_each_clause_fails_its_check_alone[the waiting run failed]
  - shared contended: KILLED by test_each_clause_fails_its_check_alone[no live owner waited on the shared key]
  - runaway stopped by budget: KILLED by test_each_clause_fails_its_check_alone[the runaway not stopped by its budget]
  - runaway exercised: KILLED by test_each_clause_fails_its_check_alone[nothing stopped]
  - live rows exercised: KILLED by test_each_clause_fails_its_check_alone[a live run's workspace never recorded]
  - deciders keep None: KILLED by test_each_clause_fails_its_check_alone[decided with no person named]
  - lapse threshold loose: KILLED by test_each_clause_fails_its_check_alone[the closed run's lease ran past its close]
  - docker ran substring: KILLED by test_on_docker_the_command_is_counted_by_the_lines_it_left
  - tokens unjudged: KILLED by test_each_clause_fails_its_check_alone[tokens not continued]
- **Round 4 (`mutants4.py`, the clauses pre-review round 2's repairs added or changed; same
  killers):**
  - waiter waited (moved): KILLED by test_each_clause_fails_its_check_alone[the waiting run never waited]
  - runaway one call over: KILLED by test_each_clause_fails_its_check_alone[the runaway's budget begun again at its resume]
  - check 1 ignores the error: KILLED by test_each_clause_fails_its_check_alone[the runaway failed for another reason]
  - a rejection accepted: KILLED by test_each_clause_fails_its_check_alone[one pause rejected]
  - no person accepted: KILLED by test_each_clause_fails_its_check_alone[decided with no person named]
  - second request unattributed: KILLED by test_each_clause_fails_its_check_alone[the waiter took a result fetched before the lease lapsed]
- **Round 5 (`mutants5.py`, round 2's nine survivors; same killers plus the do-nothing test):**
  - 1 closed lapse: KILLED by test_each_clause_fails_its_check_alone[the closed run's lease ran past its close]
  - 1 closed first event: KILLED by test_each_clause_fails_its_check_alone[the closed run wrote after its close]
  - 2 orphan cancelled: KILLED by test_each_clause_fails_its_check_alone[the orphan completed]
  - 3 workspace lost: KILLED by test_each_clause_fails_its_check_alone[the model not told of the lost workspace]
  - 4 replaced wrote: TIMEOUT
  - 4 exercised: TIMEOUT
  - 5 stale write: KILLED by test_each_clause_fails_its_check_alone[the stale write kept]
  - 5 shared at once: KILLED by test_each_clause_fails_its_check_alone[the shared page fetched twice at once]
  - 8 kept by aclose: KILLED by test_each_clause_fails_its_check_alone[aclose() kept no workspace]
  Its two TIMEOUTs are not verdicts: the laptop entered Modern Standby at 03:03 IST on display-off
  (Kernel-Power 506, SC_MONITORPOWER) until 08:30, because the run's keep-awake wrapper held
  ES_SYSTEM_REQUIRED without ES_DISPLAY_REQUIRED. Rerun alone, the wrapper fixed (`mutants5b.py`):
  - 4 replaced wrote: KILLED by test_each_clause_fails_its_check_alone[the replaced run wrote after]
  - 4 exercised: SURVIVED
  The survivor: no pin left check 4 (index 3) unexercised, so its `exercised` clause was never
  tested (the do-nothing test fails check 4 False, on its live owners, before `exercised` counts).
  Four pins were added, one per condition: "no resumer tried a live owner's run", "a live
  owner's run refused for another reason", "no run replaced", "two live owners watched". Round 5c
  (`mutants5c.py`) drops each condition alone, and the whole clause:
  - 4 exercised: KILLED by test_each_clause_fails_its_check_alone[a live owner's run refused for another reason]
  - 4 exercised: tried: SURVIVED
  - 4 exercised: replaced: KILLED by test_each_clause_fails_its_check_alone[no run replaced]
  - 4 exercised: three lives: KILLED by test_each_clause_fails_its_check_alone[two live owners watched]
  - 4 exercised: refused: KILLED by test_each_clause_fails_its_check_alone[a live owner's run refused for another reason]
  "tried" survived because it is implied: `refused` is `tried` filtered, so `bool(refused)` holds
  only if `bool(tried)` does. The condition was deleted from the example (check 4's `exercised` is now
  `bool(replaced) and len(lives) == 3 and bool(refused)`); the gates (above) ran after that edit.
