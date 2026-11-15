You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M55, round 2. Use a fresh session: Opus 5, falling back to Fable 5.1** if Opus 5 fails to
start. M55 was implemented by Opus 5.5; its pre-reviews were run by Fable 5.2 (before round 1) and
Sonnet 5.5 (before this round). Round 1 was reviewed by Opus 5 (the recorded reject) and Fable 5.2.
**Bring no memory of round 1 into this one:** this brief carries its findings as claims to check, not
as conclusions. If your session holds any memory of an M55 review, say so and ask for a fresh one.

M55 opens Phase 6 increment 1, durable pauses. On PostgreSQL each run row carries an owner and a
lease its Runner renews from one daemon thread on a connection of its own; the run's own writes land
only while it still owns the run, and a run whose owner is replaced stops its work, writes nothing
more and raises `RunLeaseLost`. Any Runner in the run's tenancy may decide a pending interruption of
a top-level run that is still running, and expiry is judged and written by the database's clock.
Resume itself is M57.

**The owner's rules.** Every issue is fixed in the milestone that found it; nothing carries to the
next. And the review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is
the last; its findings are fixed without another round. So report everything you find, and say
clearly which you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. SPEC.md was amended and re-approved by the owner twice since round 1 (see
the records); the quotes are the current text.

## The requirements, verbatim

### From the decisions table

| Decision | P6-D1 to P6-D19, 2026-11-12 |
|---|---|
| P6-D1 Scope | Phase 6 is specified in increments. Increment 1 is durable pauses; crash recovery of a running run and idempotency keys are increment 2 |
| P6-D2 Resume | From the store: `Runner.resume(run_id, agent, config)` rebuilds the run from Postgres within the caller's tenancy. No serialized `RunState`. The in-memory store keeps today's limits |
| P6-D5 Ownership | A run row carries an owner and a lease its process renews. A paused run is taken over only once its lease has lapsed, by one atomic claim |
| P6-D13 Lease length | `Runner(lease_seconds=30)`, a finite number from 5 to 3600, renewed every third of it. A lease is judged by the database's clock |
| P6-D14 The renewer | One daemon thread per `Runner`, started with its first leased run, holding no reference to the `Runner` (NFR-39), renews every lease it holds in one statement on a connection of its own |
| P6-D15 Deciding | Any `Runner` on the store may decide a pending interruption of a top-level `running` run in its tenancy. A live owner finds the decision within 5 s; a lapsed run waits for `resume` |
| P6-D19 Milestones | M55 run leases and deciding across `Runner`s (example 46); M56 claim leases; M57 the paused turn, planned stops and `Runner.resume` (example 47; FR-193 moved here from M55 on 2026-11-13, since it needs the paused turn's record; `RunNotResumable`'s offline proof and AC-113's resume clause on 2026-11-14, M55 round 1, since only a resume can reach them); M58 the exit signal (example 48) |

### "#### M55: run leases and deciding across Runners"

- FR-191: **Run leases** (P6-D5, P6-D13, P6-D14). Migration `0029` adds `owner TEXT` and `lease_expires_at TIMESTAMPTZ` to `runs`, both null by default.
  - **Taken:** a `Runner` with a Postgres store writes its owner and `lease_expires_at = now() + lease_seconds` in the same transaction as the run's row (FR-11). An owner is `host:pid:start`, the `Runner`'s id and a token fresh for each acquisition, so a `Runner` that takes a run again, by resume, never shares an owner value with its earlier hold.
  - **Renewed:** the renewer (P6-D14) holds the ids of the runs it drives and, every third of `lease_seconds`, sets `lease_expires_at = now() + lease_seconds` in one statement `WHERE run_id = ANY(held) AND owner = it AND status = 'running'`; a held run its statement no longer returns has been taken over. A run's id leaves `held` when it ends, stops silently or detaches, before its task ends. A lease that lapsed while still owned is simply renewed: a database blip or a suspended machine does not end a run.
  - **Owned writes:** exactly these store writes of a leased run carry `AND runs.owner = me` in their statement, reading the run's row `FOR SHARE`, so none commits after a claim that replaced the owner: its events, its messages, its `paused_turns` row and updates, the interruptions it records, the decisions it writes as the run (`cancel`, `expiry`), its budget columns and its terminal row. A write that matches nothing means the run was taken over. Writes made by tools, the workspace manager, reapers, artifacts, the ledger and evidence stores, plan rows, the MCP subsystem's tool versions and acceptances, and telemetry are not conditioned, declared, and a principal's standing decisions are not the run's writes: a taken-over run is stopped before its next owned write, not before every write.
  - **Checked before acting:** the run confirms its lease (`UPDATE runs ... WHERE owner = me RETURNING`) after its approval wait ends and before each prepared call's step 6.
  - **Lease lost:** the renewer, an owned write matching nothing, or the check before acting sets a silent stop on the run's `RunControl`. The run's model call, tool calls, workspace commands, MCP calls and children are cancelled; nothing more is written: no `cancel` decisions, no TOOL message, no `RunCancelled`, no terminal row, no workspace removal. `RunHandle.result()` and `Runner.run()` raise `RunLeaseLost` naming the new owner; this amends FR-1's total boundary and NFR-17, since the run stays `running` under its new owner. The window between the check and a call's step 6 is declared.
  - **Cleared:** the terminal write sets `lease_expires_at` null. The renewer's statement matches only `status = 'running'` rows with a lease, so a renewal racing the terminal write never restores a lease.
  - **Stopped:** the renewer stops with `Runner.aclose()`, or when the `Runner` is collected (NFR-39).
  - **Refused:** `lease_seconds` not a finite `int` or `float` from 5 to 3600, or a `bool`, raises `ValueError` at construction.
  - **The in-memory store** takes no lease; its runs stay bound to their `Runner` as before.
- FR-192: **Deciding across `Runner`s** (P6-D15). Amends FR-115's refusals, FR-116's crash bullet and P4-D14's "cannot be decided".
  - **On Postgres,** `Runner.decide` and `respond` decide any pending interruption, in the caller's tenancy, of a `running` top-level run, whether or not a wait of their own `Runner` holds it. A live owner's wait finds the decision at its next re-read, at most 5 s on. An interruption of a child, or of a run that has ended, raises `InterruptionNotWaiting` unless a wait of this `Runner` holds it.
  - **On the in-memory store,** `InterruptionNotWaiting` stays as today.
  - **The order of checks** is FR-115's, with the waiting check replaced by these, and, for `respond`, the kind and the form's validation before any write.
  - **Expiry by the database's clock:** on Postgres, `expires_at` is computed by the database when the interruption is inserted and read back: the run's wait times itself by it, `ApprovalRequested`, `InputRequested` and `InputAnswered` carry it as `expires_at` (ISO 8601), and the database compares it. An interruption past it with no decision is decided from source `expiry`, `reject` for an approval and `cancel` for an input request (FR-133), by whichever of the run's wait, `decide`, `respond` or `resume` finds it first, in a statement that inserts only `WHERE expires_at <= now()`; the unique decision per interruption keeps it one row. `Runner.interruptions` only reads. A `decide` or `respond` that finds it expired writes that `expiry` decision and raises `InterruptionExpired`, on both stores, the in-memory one by the process's clock. This amends FR-115's "recording nothing" and FR-116's "decided by the waiting run". A resume does not restart an interruption's expiry.
  - **`InterruptionView`** gains `owner_live: bool`, true while the run's lease is unexpired; `waiting` keeps its meaning, a wait in this `Runner`.
- FR-194: **Example 46** (`scripts/46_leases.py`), with a scripted model and `FakeProvider`. Its `--offline` mode, which the distribution test runs without a database within 240 s, proves what stays in memory, another `Runner`'s `decide` refused `UnknownInterruption` and a paused run taking no lease, and prints that the rest needs Postgres; `RunNotResumable` is FR-196's and example 47 proves it (M57), and `InterruptionNotWaiting` in memory, reached only through the store since one `Runner`'s own waits hold every interruption it records, is proved by `tests/test_approvals.py`, declared; `--postgres`, given `DATABASE_URL`, runs the whole: two processes on one store; the second lists the first's pause with `owner_live` true, decides it, and the first, still alive, continues within 5 s; the first is stopped and its next pause is listed with `owner_live` false once its lease lapses; a run whose owner the example replaces in the store stops with `RunLeaseLost` and writes nothing after. Each check names its subject with a store witness (KNOWLEDGE-1afcf6b2).

FR-193 (planned stops) was moved to M57 by the owner on 2026-11-13 (DECISION-c144bd99): it needs
M57's `paused_turns` record. It is **not** under review here.

### Non-functional

- NFR-55: A run that never pauses behaves as it did before M55: the same requests, events, messages and manifest. On Postgres its `runs` row also carries `owner` and `lease_expires_at`, and FR-191's owned writes are conditioned on its owner; on the in-memory store nothing changes. Claim-locks keep FR-95's keys, waits and results. The existing tests pass, with only these edits, each listed in the review prompts:
  - `tests/conftest.py`'s `_TRACKED` gains `paused_turns` (by `run_id`) and `claim_leases` (by `lock_key`) (AC-44, NFR-16);
  - `tests/test_general_preset.py`'s last-migration assertion;
  - `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains three entries (examples 46 to 48), whose `--offline` modes its offline-run test runs as FR-194 states;
  - FR-195's claim-lock tests coupled to the advisory lock or to holding a pooled connection: `tests/test_claim_lock.py`'s two-process tests, `tests/test_gate_carried.py`'s C6 and lock-space tests, `tests/test_claim_lock_followup.py` and `tests/test_w2_window.py`;
  - `tests/test_approvals.py`'s expired `decide`, which now records its `expiry` decision (FR-192);
  - `tests/test_interruption_record.py`'s read-back interruption, compared with the item as stored (FR-192);
  - `tests/test_telemetry.py`'s `_scrub`, which drops the `owner` column with the other ids;
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, whose entries name the input wait's owned reads and its expiry (FR-191, FR-192);
  - `tests/test_phase2_readiness.py`'s no-direct-connect test, which allows the one connection of the lease renewer's own, in `lease_connection` (P6-D14).
- NFR-56: At most one process drives a run. A run is taken over only by FR-197's single claim after its lease lapsed, FR-191's owned writes are conditioned on its owner, and an owner that finds itself taken over stops its work and writes nothing more; proved under contention, with processes killed, on Postgres. The window between a lease check and a call's step 6, and the writes FR-191 leaves unconditioned, are declared.
- NFR-58: Durability never crosses tenancy. Listing, deciding, resuming, reattaching a workspace and taking a claim lease are each confined to the caller's tenant and project, and a refusal never names another tenancy's run (NFR-2, NFR-25).
- NFR-59: Phase 6's first increment adds no runtime dependency (NFR-6). Leases, the renewer and holder tokens use PostgreSQL and the standard library.

### Acceptance

- AC-113: FR-191, FR-192 and FR-194, on Postgres: a run's row carries its owner and a lease renewed while it lives, renewed again after lapsing while still owned, and cleared at its terminal write, never restored after it; a run whose owner is replaced stops its work with `RunLeaseLost` from `result()` and `Runner.run()`, and none of its owned writes lands after; any `Runner` in the tenancy decides a live owner's pause and the owner continues within 5 s; an overdue interruption is decided `expiry` once, by the database's clock, whoever finds it first, and `Runner.interruptions` writes nothing; each refusal raises before anything is written; example 46 holds every check, and each fails without its subject.

## The records

- **DECISION-9b3436d4, DECISION-83b1d80a, DECISION-a52cd804, DECISION-aad8d41c, DECISION-22344d9d:**
  the owner's Phase 6 decisions and the answers to the three read-only reviews of the specification.
- **DECISION-c144bd99:** FR-193 moved from M55 to M57.
- **DECISION-b80c553a:** M55's first pre-review (Fable 5.2), its repairs and the first mutation run.
- **DECISION-89f01f62:** the round-2 pre-review (Sonnet 5.5), its repairs and the final
  mutation run.
- **Two spec and plan re-approvals by the owner** (2026-11-14), recorded in `project.json` with their
  reasons: after the round-1 repairs (FR-191, FR-192, FR-194, FR-200, AC-113, AC-115, the P6-D19 row),
  and after the round-2 pre-review (NFR-55's list of licensed test edits).

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `a695222`. M55 is uncommitted. It adds `agentsdk/leases.py`,
`agentsdk/migrations/0029_run_leases.sql`, `scripts/46_leases.py` and `tests/test_run_leases.py`, and
changes `agentsdk/__init__.py`, `api.py`, `errors.py`, `handle.py`, `interruptions.py`, `loop.py`,
`persistence.py`, `postgres.py`, `mcp/__init__.py` and `SPEC.md`. No dependency.

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL in `.env`. **Never print credentials or a connection string;** on a
  database error print the exception type only. M55 makes no gateway call.
- **Host:** Windows 11 Home, Python 3.11. **This laptop sleeps when idle:** run anything over a few
  minutes under a wrapper holding `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED |
  ES_DISPLAY_REQUIRED)`. Before calling any delay real, compare wall time with monotonic time.
  `.venv\Scripts\python.exe` is a launcher that starts the real interpreter as a child: killing it
  alone leaves the child running.
- **A synchronous tool runs inline on the run's event loop** (`agentsdk/executor.py` `_invoke`): a
  probe tool that blocks freezes the loop, the renewer's effects and your probe with it. Use async
  tools that wait without blocking.
- **PostgreSQL `now()` is the transaction's start time;** M55 uses `clock_timestamp()` where a
  transaction may wait on a lock first.
- **Docker Desktop is running.** **Never pull, build, prune, stop or restart anything.** The Docker
  gate runs the existing workspace suites; M55 adds no Docker test. Report how many containers,
  volumes and networks labelled `agentsdk.tenant` remain at the end (0 of yours).
- **Line endings vary by file,** and a scripted edit can change them. A mutant whose edit silently
  never applies looks exactly like a surviving one: assert the file changed before running its test,
  and restore it byte for byte, verified by SHA-256. **The same holds for a runtime patch: count how
  often it fired, and treat zero as no result.** A mutant that survives may mean the code is
  redundant or that the test never reaches the state it guards: show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m55r2-...`) and remove every row you write by
  them: runs (children first), messages, run_events, execution_manifests, interruptions,
  interruption_decisions (before interruptions), standing_decisions, workspaces, workspace_commands,
  mcp_tool_versions and mcp_tool_acceptances.

**Running tests**
- **One test session at a time;** the suite refuses a second one (AC-44). Check that no other python
  or node process of yours is running first. The owner's Jupyter kernels run as `ipykernel_launcher`
  processes; identify them by command line and leave them. Run with `-p no:cacheprovider`;
  `pytest.ini` deselects Docker tests unless you pass `-m docker`. **Do not kill a gate mid-run.**
- **Gates:** `genesis gate . M55-run-leases --timeout 7200000` in the background, kept awake: unit
  (this milestone's file, about 3 minutes), regression (the full suite, about 45 minutes) and docker
  (about 110 minutes).
- `scripts/46_leases.py --offline` (no database, under a second) and `--postgres` (about 15 s; it
  starts and kills a second process of its own).

## Task under review

### What M55 builds

- **Leases (FR-191):** migration `0029` adds `runs.owner` and `runs.lease_expires_at`. A Runner on
  `PostgresRunStore` writes its owner (`this_owner()`, FR-151's host:pid:process-start, then the
  Runner's id and a token fresh per acquisition) and `now() + lease_seconds` with the run's row;
  `RunScope` carries `owner` and `lease_seconds` (both excluded from equality).
- **The renewer** (`agentsdk/leases.py`): one daemon thread per Runner, holding (run id, owner, a
  `weakref.WeakMethod` of the run's `RunControl.lose`). It renews on a connection of its own,
  `PostgresRunStore.lease_connection` (autocommit; connect and statement timeouts of a third of the
  lease), never the shared pool's (P6-D14); a failed renewal closes it and the next tick reconnects.
  It renews by `run_id = ANY(held) AND owner AND status = 'running' AND lease IS NOT NULL` and calls
  `lose` for a held run the statement no longer returns. A run whose control was collected is no
  longer renewed (NFR-39). It closes its connection while it holds no run; `close()`, `stop()` and the
  last `release()` wake it. `weakref.finalize` stops it when the Runner is collected; `aclose()` closes
  it softly (it ends once it holds no run).
- **Owned writes:** `_owned` reads the run's row `FOR SHARE` in the write's own transaction for
  events, messages, the run's interruptions and the decisions it writes as the run (`cancel`,
  `expiry`, standing, `unsupported`), budget columns; the terminal row carries `AND owner = me` and
  clears the lease. Only a row under **another** owner is a takeover; a missing row is left to the
  write. The loop and the MCP module pass the run's owner to every such write.
- **Lease lost:** `RunControl.lose` (thread-safe) and `RunControl.store` (when a store call raises
  `RunLeaseLost`) mark the run; `checkpoint()` stops it; the loop's cancellation handler writes
  nothing for it. `Runner._still_owned` runs first in all three terminal paths (success, failure,
  cancellation): a run already known lost is told at once without asking the store; otherwise it
  confirms, and checks again afterwards for a loss found meanwhile; it raises `RunLeaseLost` before
  anything is ended. The loop confirms the lease before each batch that runs after an approval wait.
- **Deciding across Runners (FR-192):** `Runner.decide` and `respond` check, after tenancy, kind and
  decided: `store.expire(...)` (an expired one is decided `expiry` once, by kind -- `reject` for an
  approval, `cancel` for an input request -- and refused `InterruptionExpired`), then a wait of this
  Runner, then `store.decidable(...)`. A person's decision is refused in the write's own transaction
  if the interruption expired meanwhile, unless it is already decided, which is told first.
  `append_interruption` stores `expires_at` as `clock_timestamp()` plus the timeout and returns the
  stored item, which times the wait and is carried, as `expires_at`, in ApprovalRequested,
  InputRequested and InputAnswered.
- **The waits** (the loop's approval wait and the MCP input wait): re-read at least every 4.5 s;
  expiry is decided when the store says so; once past the expiry by the process's clock but not the
  store's, they re-read after 0.05 s, doubling to once a second.
- **Example 46** (`scripts/46_leases.py`) and `tests/test_run_leases.py` (51 test functions, 62 tests with parameters).

### How the author checked it

- **Tests:** unit 62 passed; regression 3,972 passed, 218 deselected; docker 218 passed, 1,396 deselected.
- **Gates** on source hash `83265374235f2bcce7d44b79db50a6593a94f603942de142fdebf0bd85d633ea`: unit 62 passed in 148.78s (0:02:28); regression 3972 passed, 218 deselected in 2891.15s (0:48:11); docker 218 passed, 1396 deselected in 6672.09s (1:51:12), each exit 0 with empty stderr and no warnings, kept awake. Check `git status --untracked-files=all` yourself.
- **Mutation:** 68 mutants, one exact edit each, restored byte for byte; all killed. In
  the final run one older mutant survived ("known loss asked again"): the round-2 re-check after the
  confirm subsumes its outcome, so the test now asserts what the early check is for, that a run known
  lost does not ask the store again. It is killed by that assertion. The list is in the appendix.

## Round 1: every finding and its repair

Both round-1 reports are claims for you to verify, as are the repairs. Opus 5 numbered its findings
F1 to F13; Fable 5.2 numbered the same ground B1, B2 and N1 to N9 (aliases below), and its mutation
run named survivors M1 to M9. For each row, say whether the repair holds.

| Finding | Alias | What was found | The repair |
|---|---|---|---|
| F1 | B1 | The renewer renewed on the shared pool; a full pool lapsed a live owner's lease (P6-D14). | Its own connection, `lease_connection`, reconnecting after a failure. Tests: pool filled, renewal goes on; a failed connection replaced. |
| F2 | B2 | The MCP input wait judged expiry by the process clock, wrote it unowned, and did not use the stored item. | `store.expire` decides expiry when the store says expired, as the run; the stored item times the wait. Test runs the process clock an hour fast and an hour slow. |
| F3 | N1 | The success path removed the workspace of a run it had lost. | `_still_owned` before `control.requested` and `_end_workspace`. |
| F4 | N2 (M1-M4) | Four owned-write classes had no test that failed without their conditioning. | A store-level test for each; round 2 adds run-level tests (NB2 below). |
| F5 | N5 | Postgres told `InterruptionExpired` for one already decided; memory told `InterruptionAlreadyDecided`. | The expiry check in `append_decision` skips a decided interruption; both stores tested. |
| F6 | N4 | The renewer's callback kept an abandoned loop's Runner alive and its lease renewed. | `weakref.WeakMethod`; a run whose control is gone is dropped. |
| F7 | N6 | The owner's start was a random token, not the process's start (FR-151). | `this_owner()`. |
| F8 | N7 | FR-194's offline mode named `RunNotResumable`, which exists nowhere. | Owner: moved to M57 (FR-196, example 47; FR-200 proves it offline); FR-194 amended; in-memory `InterruptionNotWaiting` declared, proved by `tests/test_approvals.py`; AC-113's resume clause moved to AC-115. |
| F9 | N8 | Nothing named the newest migration. | `names[-1] == "0029_run_leases.sql"`. |
| F10 | N3 | The approval wait busy-polled across a clock skew. | No spin: a floor (round 2: the back-off). Tests bound re-reads and their gaps. |
| F11 | -- | Example 46's check 1 aborted instead of failing, and its witness could not tell approve from reject. | Its decide's refusal records a FAIL and the other checks run; the witness is the approved call's result in the store. |
| F12 | -- | FR-192's "read back for its event" not done. | The stored item is used and its `expires_at` carried in the three events; FR-192 amended. |
| F13 | N9 | FR-191's unconditioned list was incomplete. | It names the MCP tool versions and acceptances, and says a principal's standing decisions are not the run's writes. |
| -- | M5, M6 | The MCP expiry and input request were not owned in any test. | The MCP test spies the `owner` keyword. |
| -- | M9 | The 4.5 s re-read was unguarded (bounds of 5.5 s). | Gap assertions of 4.6 s; example 46 bounded at 5 s (round 2). |

## The round-2 pre-review and its repairs (DECISION-89f01f62)

Sonnet 5.5, read-only, runtime probes and mutants on a copy. It found every round-1 repair holding
functionally, and these, all repaired, each with a test that fails without it:

- **B1 (blocking):** the F1 connection broke `tests/test_phase2_readiness.py`'s test that
  `postgres.py` opens no direct connection. **Owner's choice:** amend the test to allow exactly the
  one in `PostgresRunStore.lease_connection` -- used only by the renewer's thread, never the event
  loop the checkout spy watches -- and list the edit in NFR-55.
- **NB1:** the waits slept a flat second once past the expiry by the process's clock; under a loaded
  loop this delayed in-memory expiry by up to 1.3 s. Now the back-off above.
- **NB2:** six caller-level owner keywords (the loop's request, standing, expiry and cancel; the MCP
  unsupported request and cancel) survived every test. Two run-level tests now check that every
  interruption write a run makes carries its owner.
- **NB3:** a loss found while the success path confirmed still removed the workspace. Now the
  re-check after the confirm. A takeover landing after the last check stays declared (NFR-56).
- **NB4:** the renewer kept its connection for the Runner's life, and `close()` did not wake it. Now
  closed while idle, and woken.
- **NB5:** NFR-55 did not list three edits the round-1 brief named; it does now. Example 46 check 1
  bounded at 5 s, as labelled.

### Edits to approved tests

All are in NFR-55's list as now approved; verify each by content with `git diff` against HEAD:
`tests/test_general_preset.py`, `tests/test_distribution.py`, `tests/test_approvals.py`,
`tests/test_interruption_record.py`, `tests/test_telemetry.py`, `tests/test_mcp_client.py`,
`tests/test_phase2_readiness.py`. `tests/conftest.py`'s `_TRACKED` is **not** edited: M55 adds no
table (`paused_turns` and `claim_leases` arrive with M57 and M56).

## Attack these first

Report each as "probed: <result>" or "not probed: <why>".

1. **Round 1's ledger.** Does each row's repair hold, and is each test reaching the state it guards?
2. **NFR-56, at most one process drives a run.** Take a run over during a model call, a tool call, an
   approval wait, a parallel batch, a compaction, an MCP input request, while a child runs, and in
   each terminal path including the success path's confirmation. Does it raise `RunLeaseLost` from
   both `result()` and `Runner.run()`, write nothing after, leave its row `running` under the new
   owner, and keep its workspace? What does the declared window admit in practice?
3. **The renewer's own connection:** a database that hangs or drops connections; a full pool; many
   Runners; idle and busy Runners; `aclose()` with a run in flight and a run started after it;
   collection (NFR-39) and a live run whose Runner nothing else references. Are connections ever
   leaked or left open?
4. **The waits:** clock skew in both directions, on both stores and on the MCP path; a loaded loop;
   re-read gaps within 4.5 s and no spin; expiry decided once, by kind, under races.
5. **FR-192:** decide and respond from another Runner for a live owner (continues within 5 s), a
   lapsed owner, a child, an ended run, across tenancies; already-decided before expired;
   `Runner.interruptions` writes nothing; the stored `expires_at` in the three events.
6. **NFR-55:** a run that never pauses sends the same requests and records the same events, messages
   and manifest as before M55; a custom `RunRecorder` and a Runner with no persistence take no lease.
   Are the seven test edits necessary, and do they keep their tests' intent?
7. **Example 46:** `--offline` and `--postgres`; does each check have a witness independent of its
   property, and does it fail without its subject? Rows or processes left behind?

## Declared limitations: known, recorded, NOT findings

- **Everything declared for M20 to M54,** and the README's rows.
- **FR-191's declared window:** between a lease check and a call's step 6, and after a terminal
  path's last check; and the writes it leaves unconditioned (tools, the workspace manager, reapers,
  artifacts, ledger and evidence stores, plan rows, telemetry, MCP tool versions and acceptances, a
  principal's standing decisions).
- **N3 (owner):** when a parent is taken over, its running child ends `cancelled` with its own writes;
  M57's resume handles orphans.
- **N4 (owner):** a takeover in the instant between a run's terminal event and its terminal row
  leaves a `RunCompleted` event on a run still `running` under its new owner.
- **In memory, `InterruptionNotWaiting`** is reachable only through the store (FR-194, declared).
- **A run that does not know it was taken over** (the renewer has not ticked) attempts its cancel
  writes when cancelled; the owner condition refuses them. A run that knows attempts none.

## Rules

- **Do not fix the code.** Report defects; the implementing session repairs them.
- **Gates are computed, never narrated.** Paste real command output for anything you assert.
- **Approve if it is sound.** A defect must be reachable and must matter. List every finding, and mark
  which you would block on.
- **Save every probe script** under a folder of your own in the system temp directory, and say where.
  Leave nothing in the repository, not even a scratch file at its root.
- **Clean up** every folder, process, row and lock you create, and say what you removed. Stop every
  process you started before you report.

## Recording your decision

Use **single quotes** around `--reason`, and keep apostrophes, backticks and `$` out of it.

```bash
# pass
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control approve . M55-run-leases --gate independent-review \
  --human '<your name>' --reason '<what you verified, and any caveat>'

# fail
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control reject . M55-run-leases --human '<your name>' --reason '<the defect>'
```

Then report: what you checked, what you ran, the result for each attack item (and each ledger row),
and your verdict. Do not commit or publish anything.

## Appendix: the author's mutants

- owned check never refuses
- events not owned
- messages not owned
- terminal row keeps the lease
- terminal row not owned
- start lease never taken
- renewal ignores the owner
- renewal of ended runs
- renewer never tells a run
- renewer outlives its Runner
- aclose leaves the renewer
- owner token not fresh
- lease_seconds unbounded
- lose never cancels
- checkpoint ignores lease loss
- loop writes its cancellation when taken over
- known loss asked again
- no lease check after the wait
- expiry from the process clock
- views by the process clock
- owner_live always false
- decide never records expiry
- any running interruption decidable
- an ended run's interruption decidable
- decidable never asked
- expire never expires
- B1 MCP cancel after takeover
- B2 failure path not confirmed
- B2 cancel path not confirmed
- B3 Postgres expiry always reject
- B3 memory expiry always reject
- S1 store never marks
- S2 aclose stops renewals
- S4 Postgres person after expiry
- S4 memory person after expiry
- F1 renewer on the shared pool
- F1 renewer never reconnects
- F6 renewer holds the control strongly
- F6 a run nothing drives renewed
- F7 start not the process's
- F3 success path not confirmed
- F4 interruptions not owned
- F4 run-written decisions not owned
- F4 expiry decision not owned
- F4 budget columns not owned
- F5 expired before decided
- F10 approval wait spins
- M9 approval wait every 5.0 s
- F12 approval stored item dropped
- F12 approval event no expiry
- F2 MCP expiry by the process clock
- F2 MCP wait every 5.0 s
- F10 MCP wait spins
- F12 MCP stored item dropped
- M5 MCP expiry not owned
- M6 MCP input request not owned
- NB1 approval wait a flat second late
- NB1 MCP wait a flat second late
- NB2 L1 loop expiry not owned
- NB2 L2 loop cancel not owned
- NB2 L3 loop request not owned
- NB2 L4 standing decision not owned
- NB2 M7 MCP cancel not owned
- NB2 M8 MCP unsupported not owned
- NB3 loss during the confirm ignored
- NB4 idle renewer keeps its connection
- NB4 close does not wake
- NB4 last release does not wake
