You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M56, round 1. Use a fresh session: Opus 5, falling back to Sonnet 5.5** if Opus 5 fails to
start. M56 was implemented by Opus 5.5; its pre-review was run by Fable 5.2. If your session holds any
memory of an M56 review, say so and ask for a fresh one.

M56 is Phase 6 increment 1's claim leases. Until now a claim-lock (FR-95: one holder per fetched page
or claimed statement, across the tasks of a process and the processes on one database) held a
session-level advisory lock on a pooled connection for its holder's whole operation. That connection
was kept while the operation drew on the same pool (C6), and a hung or dead holder kept its key. M56
replaces the advisory lock with a lease row per held key. The Runner's one renewer thread renews the
lease, never past the operation's own bound (the calling tool's timeout). The writes made under a key
check its lease in their own transaction, so a holder whose lease lapsed or was retaken writes
nothing.

**The owner's rules.** Every issue is fixed in the milestone that found it; nothing carries to the
next. And the review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is
the last; its findings are fixed without another round. So report everything you find, and say
clearly which you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. M56 does not edit SPEC.md.

## The requirements, verbatim

### From the decisions table

| Decision | P6-D1 to P6-D19, 2026-11-12 |
|---|---|
| P6-D8 Claim-locks | Claim-locks move onto leases: no lock holds a pooled connection (C6), and a dead holder's lock lapses (FR-95) |
| P6-D14 The renewer | One daemon thread per `Runner`, started with its first leased run, holding no reference to the `Runner` (NFR-39), renews every lease it holds in one statement on a connection of its own |
| P6-D17 Claim leases | A `claim_leases` row per held key with a holder token unique to the acquisition and an expiry; released by deleting it; a holder's writes under the key check its token in their transaction |
| P6-D19 Milestones | M55 run leases and deciding across `Runner`s (example 46); M56 claim leases; M57 the paused turn, planned stops and `Runner.resume` (example 47; FR-193 moved here from M55 on 2026-11-13, since it needs the paused turn's record; `RunNotResumable`'s offline proof and AC-113's resume clause on 2026-11-14, M55 round 1, since only a resume can reach them); M58 the exit signal (example 48) |

### "#### M56: claim leases"

- FR-195: **Claim-locks on leases** (P6-D8, P6-D17), settling C6 and FR-95's dead holder. Amends FR-95's lock mechanism and FR-98 C1's wording. Migration `0030` adds `claim_leases(lock_key TEXT PRIMARY KEY, holder UUID, expires_at TIMESTAMPTZ)`.
  - **Taking:** `INSERT ... ON CONFLICT (lock_key) DO UPDATE ... WHERE claim_leases.expires_at < now()` takes a free or lapsed key under a fresh holder token; a waiter polls as today, with no connection held between polls.
  - **Holding:** the renewer (P6-D14) renews the holder's lease while its operation runs, never past the operation's own bound (its tool timeout, FR-95; a tool with no timeout is renewed while its operation runs). No pooled connection is held for the hold (C6).
  - **Releasing:** the row is deleted `WHERE holder = mine` when the operation ends.
  - **Writes under the key** (`record_claim`, a fetch's cache write) check, in their own transaction, `SELECT ... FROM claim_leases WHERE lock_key = ... AND holder = mine AND expires_at > now() FOR SHARE`, so a lapsed holder fails even before its key is retaken, and a taker waits for the write in progress. The token reaches them through the `LedgerStore` and `EvidenceStore` calls the claim-lock makes. A stale holder's write is refused with `ClaimLeaseLost`, keeps nothing, and counts as one of FR-98's attempts.
  - **A dead holder's row** stays until its key is taken again; tests that kill holders delete their rows by recorded key (AC-44).
  - **Unchanged:** FR-95's keys, which already carry the tenancy (NFR-25), the in-process asyncio lock per key, FR-98's attempts and budget, and what a waiter takes from the holder.

### The claim-lock it amends

- FR-95: Claim-lock (ADR-08, P3-D10). A lock key is the resource key plus the reach being written -- the tenant and project, and for `SESSION` the run -- for a fetch, and the claim key plus its `ledger_run_id` for a claim, so no wait, and no result passed to a waiter, ever crosses a tenant (NFR-25). At most one holder per key at a time, across the processes sharing a database and the tasks of one process: within a process an asyncio lock per key admits one task to the database, which holds a session-level Postgres advisory lock in a lock space of its own for the holder's operation and polls `pg_try_advisory_lock` to wait, so no waiter blocks a worker thread, holds a connection, or ignores cancellation; a holder's connection drop releases its lock. A fetch that finds its key held waits and then takes the holder's version from the cache; a `record_claim` that finds its key held waits and then contributes to the claim the holder stored. When the holder fails, exactly one waiter becomes the holder and retries, waiting before each attempt a random delay between 0 and 0.2 x 2^k seconds for its k-th attempt (full jitter), for at most 3 attempts; if they all fail, it and every other waiter on that key fail naming the key, and no other waiter retries. Waiting counts against the calling tool's own timeout, and a wait cut off by it is reported as that timeout. Cancelling a waiter does not cancel the holder. A hung holder keeps its key until its own tool timeout; leases with expiry are Phase 6's. A call that waited records the wait, its duration and whether it took another's result, in its `SourceServed` or `ClaimRecorded` event.
- FR-98: M24's review caveats C1 to C4 (KNOWLEDGE-4301be95) are settled before increment 2 is specified. The claim-lock's database lock is always unlocked and its pooled connection always returned, however many times the call is cancelled while it acquires, holds or releases them (C1). After a holder fails, the key has three attempts in all until no call is left on it: an attempt cut off by cancellation counts as one, and a waiter whose own operation fails draws on the same three rather than starting three more, so at most three attempts is absolute (C3, C4). A lock key encodes each of its parts so that no two reaches -- tenants, projects, ledgers, scopes or resources -- can produce the same key, whatever characters their names hold (C2).

### Non-functional

- NFR-55: A run that never pauses behaves as it did before M55: the same requests, events, messages and manifest. On Postgres its `runs` row also carries `owner` and `lease_expires_at`, and FR-191's owned writes are conditioned on its owner; on the in-memory store nothing changes. Claim-locks keep FR-95's keys, waits and results. The existing tests pass, with only these edits, each listed in the review prompts and each made by the milestone it names, which makes no edit named for another:
  - `tests/conftest.py`'s `_TRACKED` gains `claim_leases` (by `lock_key`, M56) and `paused_turns` (by `run_id`, M57) (AC-44, NFR-16);
  - `tests/test_general_preset.py`'s last-migration assertion, by each milestone that adds a migration (M55's `0029`);
  - `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains three entries, example 46 (M55), 47 (M57) and 48 (M58), whose `--offline` modes its offline-run test runs as FR-194 states;
  - FR-195's claim-lock tests coupled to the advisory lock or to holding a pooled connection (M56): `tests/test_claim_lock.py`'s two-process tests, `tests/test_gate_carried.py`'s C6 and lock-space tests, `tests/test_claim_lock_followup.py` and `tests/test_w2_window.py`;
  - `tests/test_approvals.py`'s expired `decide`, which now records its `expiry` decision (FR-192, M55);
  - `tests/test_interruption_record.py`'s read-back interruption, compared with the item as stored (FR-192, M55);
  - `tests/test_telemetry.py`'s `_scrub`, which drops the `owner` column with the other ids (M55);
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, whose entries name the input wait's owned reads and its expiry (FR-191, FR-192, M55);
  - `tests/test_phase2_readiness.py`'s no-direct-connect test, which allows the one connection of the lease renewer's own, in `lease_connection` (P6-D14, M55).
- NFR-25: Evidence never crosses tenancy. No source version, cached content, claim or contribution is readable by another tenant or project, and nothing that names another tenant, project, run or artifact reaches a reader. The one exception is a cache hit on a `PUBLIC_GLOBAL` version, or a same-tenant `TENANT` version from another project, which is served by copying its content into the reader's own tenant and project (FR-90). No claim-lock wait or result crosses a tenant (FR-95). A ledger is readable only within its own tenant and project.
- NFR-58: Durability never crosses tenancy. Listing, deciding, resuming, reattaching a workspace and taking a claim lease are each confined to the caller's tenant and project, and a refusal never names another tenancy's run (NFR-2, NFR-25).
- NFR-59: Phase 6's first increment adds no runtime dependency (NFR-6). Leases, the renewer and holder tokens use PostgreSQL and the standard library.

### Acceptance

- AC-74: FR-95 and FR-96, the exit signal, on both stores: eight agents fetch four overlapping pages and record overlapping claims concurrently, each page fetched once and each statement one claim with every contributor, no source served to the second tenant, every claim at least as tainted as its sources, repeated 10 times with the agents' start order shuffled and random delays injected before each call, not fixing who reaches a key first (KNOWLEDGE-14f3ec8b); two Python processes on one database contend for one key and fetch it once; with the sleep injected, a holder that fails is retried by exactly one waiter whose delays lie within the stated bounds, for 3 attempts, after which every waiter fails naming the key; a cancelled waiter leaves the holder running and its result recorded; and no new runtime dependency appears in the package's requirements (NFR-24).
- AC-114: FR-195: a claim lease is taken by one holder at a time across processes, holds no pooled connection, lapses when its holder's process dies, and is never held past its operation's bound; a lapsed holder's write is refused `ClaimLeaseLost` whether or not its key was taken again, keeps nothing and counts as an attempt; 32 concurrent holders on a pool of fewer connections all complete (C6); FR-95's and FR-98's tests pass with only NFR-55's listed edits.

## The records

- **DECISION-9b3436d4, DECISION-83b1d80a, DECISION-a52cd804, DECISION-aad8d41c, DECISION-22344d9d:**
  the owner's Phase 6 decisions and the answers to the three read-only reviews of the specification.
- **DECISION-031b830c (M56 pre-flight, owner):**
  - **The renewer:** the Runner's one renewer (P6-D14) also renews its claim leases, at the
    Runner's `lease_seconds`. A `ClaimLock(dsn)` used without a Runner makes its own.
  - **The bound:** the executor hands the call's deadline down through a context variable, and no
    claim lease is renewed past it.
  - **A refused write:** when a fetch's version write is refused, the artifact it stored first is
    deleted. That path is M22's, already in `agentsdk/evidence.py`.
- **DECISION-66f9b517 (owner):** the pre-review's findings and their repairs, below.
- **DECISION-3c2fcaeb (owner):** a race in the Docker provider's `kill()` that M56's first docker
  gate found, repaired in M56. See "The docker gate repair" below.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `aca66f5` (M55). M56 is uncommitted.

- **New:** `agentsdk/migrations/0030_claim_leases.sql` and `tests/test_claim_leases.py`.
- **Changed:** `agentsdk/__init__.py`, `api.py`, `claimlock.py`, `errors.py`, `evidence.py`,
  `executor.py`, `leases.py`, `ledger.py`, `postgres.py`, `workspace/docker.py` and `README.md`,
  plus the approved tests listed below.
- **No new dependency.**

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL is in `.env`. **Never print credentials or a connection string.**
  On a database error print the exception type only. M56 makes no gateway call.
- **Host:** Windows 11 Home, Python 3.11.
  - **This laptop sleeps when idle.** Run anything longer than a few minutes under a wrapper that
    holds `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`.
    Before calling any delay real, compare wall time with monotonic time.
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running.
- **A synchronous tool runs inline on the run's event loop:** a probe tool that blocks freezes the
  loop. Use async tools that wait without blocking.
- **PostgreSQL `now()` is the transaction's start time.** Pooled connections are not autocommit;
  the renewer's own connection is.
- **Docker Desktop is running.** **Never pull, build, prune, stop or restart anything.** The Docker
  gate runs the existing workspace suites; M56 adds no Docker test, though it repairs the Docker
  provider's kill (below). Report how many containers,
  volumes and networks labelled `agentsdk.tenant` remain at the end: 0 of yours.
- **Line endings vary by file,** and a scripted edit can change them.
  - A mutant whose edit silently never applies looks exactly like a surviving one. Assert that the
    file changed before you run its test, and restore it byte for byte, verified by SHA-256.
  - **The same holds for a runtime patch:** count how often it fired, and treat zero as no result.
  - A mutant that survives may mean the code is redundant, or that the test never reaches the state
    it guards. Show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m56r1-...`) and keys you generate. Remove every
  row you write, by those tenants and keys:
  - runs (children first), messages, run_events and execution_manifests;
  - claims, claim_contributions and claim_citations;
  - source_versions and artifacts;
  - `claim_leases`, by `lock_key`.

  `claim_leases` is in `tests/conftest.py`'s `_TRACKED`, so a row left behind fails the next test
  session (AC-44). A dead holder's row stays until its key is taken again.

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44).
  - Check first that no other python or node process of yours is running.
  - The owner's Jupyter kernels run as `ipykernel_launcher` processes. Identify them by command line
    and leave them alone.
  - Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
  - **Do not kill a gate mid-run.**
- **Gates:** run `genesis gate . M56-claim-leases --timeout 7200000` in the background, kept awake:
  - unit: the five claim-lock files, about 2 minutes;
  - regression: the full suite, about 55 minutes;
  - docker: about 110 minutes.

## Task under review

### What M56 builds

- **The table:** migration `0030` adds `claim_leases(lock_key TEXT PRIMARY KEY, holder UUID NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL)`.
- **Taking (`claimlock._take`):** on a pooled connection, returned at once.
  - A free key is taken by `INSERT ... ON CONFLICT (lock_key) DO NOTHING`.
  - A lapsed key is taken by `UPDATE ... WHERE lock_key = ... AND expires_at < now()`.
  - Each take uses a fresh holder token (uuid4).
  - The first expiry is a lease from now, or the operation's bound if that is nearer. The time left
    is read after the connection is checked out.
  - The undo of a cancelled take is a release, run to the end (FR-98 C1, via the existing
    `_completed`).
- **The bound (`claimlock.within`, `deadline`):**
  - The executor wraps each tool call in `within(tool.spec.timeout_seconds)`, a `time.monotonic()`
    deadline in a context variable. The nearer bound wins, and `None` keeps the enclosing one.
  - A run's own task starts in a context with no bound and no lease (`unbound_context`, at
    `Runner.start`).
- **Holding:**
  - The holder's (key, token) goes in a context variable (`held()`) while its operation runs.
  - The lease is handed to the renewer as `hold_claim(key, holder, bound)`, the bound converted to a
    database time at the take.
  - The renewer (`agentsdk/leases.py`) renews runs first, then claims, each kind in its own try.
    Claims are renewed in one statement (`PostgresRunStore.renew_claims`): `expires_at =
    LEAST(now() + lease, bound)`, only while its holder still holds it unlapsed, and skipping
    (`FOR UPDATE SKIP LOCKED`) a row that a write holds.
  - A Runner's claim-lock reaches the Runner's own renewer through a weak reference. A standalone
    `ClaimLock(dsn, lease_seconds=...)` makes its own renewer, stopped when the lock is collected.
- **Releasing:** `DELETE ... WHERE lock_key AND holder = mine`, in the `finally`, with the hold's
  setup inside the `try`.
- **Writes under the key:** `PostgresLedgerStore.record` and `PostgresEvidenceStore.record` take
  `lease=(key, holder)`, which `ledger.py` and `evidence.py` pass from `held()`.
  - Each checks the lease first in its own transaction: `SELECT 1 ... AND holder = mine AND
    expires_at > now() FOR SHARE`.
  - A stale holder is refused with the new `ClaimLeaseLost(key)` (exported). It is an ordinary
    failure, one of FR-98's attempts.
  - A refused fetch deletes its artifact (M22's path).
- **The in-memory store:** no database, no lease, and no `lease` keyword is passed.
- **Tests:** `tests/test_claim_leases.py` (30 test functions, 34 tests with parameters).

### How the author checked it

- **Tests:** the unit gate's five claim-lock files 93 passed; the full suite 4016 passed; the Docker suites 218 passed; for the docker repair, 30 example-45 memory runs and the 38 Docker tests of test_workspace_tools.py and test_docker_provider.py passed.
- **Gates** on source hash `a92338f9beb9e0ae88633b00ffabbe0a7a635e7ad5329348c6a9dfee441a763d`: unit 93 passed in 88.86s (0:01:28); regression 4016 passed, 218 deselected in 3145.96s (0:52:25); docker 218 passed, 1406 deselected in 6426.64s (1:47:06), each exit 0 with empty stderr and no warnings, kept awake. Check `git status --untracked-files=all` yourself.
- **Mutation:** 36 mutants, one exact edit each, restored byte for byte, all killed. The
  tests run were the unit gate's five files. Two mutants survived the first run: the release that
  deletes another holder's row, and a release not run to the end. A test was added for each. Every
  pre-review repair below has a mutant that undoes it. The list is in the appendix.

## The pre-review and its repairs (DECISION-66f9b517)

Fable 5.2 ran runtime probes only, against the dev database. The author reproduced F1 to F3 by
rerunning its probes. The owner chose every repair. Each has a test that fails without it.

| Finding | What was found | The repair |
|---|---|---|
| F1 | One write holding its key's lease row `FOR SHARE` made the renewer's single claims `UPDATE` wait until its statement timed out. Runs were renewed after claims in the same `try`, so every other claim lease and every run lease of the Runner went unrenewed: another key lapsed by 7 s, and both runs for 3.5 s. | Runs first, each kind in its own `try`; claims `FOR UPDATE SKIP LOCKED`. Tests: a write held on one key while another is renewed; a failing claims statement while a run is renewed. |
| F2 | The time left was computed before the take queued for a thread and a pooled connection, so the bound was extended by the queueing: 3.02 s past it with the pool busy (AC-114). | `_take` receives the monotonic deadline and reads the time left after checkout. Test: a one-connection pool, busy while the key is taken. |
| F3 | A poll (`ON CONFLICT DO UPDATE ... WHERE expired`) locked the row before testing its expiry, so it blocked behind a write on a **live** lease, holding a pooled connection and a worker thread. A cancelled waiter returned 2.25 s late. | Insert-or-nothing, then a conditional update. Test: a poll during a write returns in under a second. |
| N1 | A failure between the take and the `try` (a collected Runner, a thread that failed to start) left the row until it lapsed. | The renewer lookup and `hold_claim` are inside the `try`. Test: a renewer factory that raises. |
| N2 | A task spawned inside an operation, or a run started inside a timed tool, inherited the lease and the bound. | `Runner.start` creates the run's task in `unbound_context()`. Test: a run started inside both sees neither. Tasks a tool itself spawns inside an operation still inherit them; nothing in the SDK does so. |
| N3 | The README still declared C6 and "leases with expiry are Phase 6's", and nothing said that processes across M56 do not exclude each other. | Rows updated and two declared rows added. |
| N4 | A lapsed lease row of the shape `tests/test_claim_lock_followup.py` makes was in the dev database, probably from an interrupted run of the author's. | Deleted by its exact key. |

## The docker gate repair (DECISION-3c2fcaeb)

M56's first docker gate failed 1 of 218: example 45 on the memory store recorded a cancelled
command's `kill_error` as `WorkspaceUnavailable`.

- **The cause, measured by a probe on the provider's docker calls:** `DockerProvider.kill()` sets
  the command's kill event. That wakes the command's own wait, which removes the container
  (`_rm`) while `kill()` runs its own `docker rm -fv`. One of the two always gets "removal ...
  is already in progress". `kill()` then took one `inspect` as final, so a container the daemon
  was still removing read as standing.
- **How often:** every kill hit the race (20 of 20 per ten runs, at the M55 commit too). It failed
  3 of 30 example-45 memory runs on M56 and 0 of 40 at M55, which the author reads as timing.
  Judge that reading.
- **The repair (`agentsdk/workspace/docker.py`):** on a failed `rm`, `kill()` polls `inspect` every
  `_GONE_POLL_SECONDS` (0.1 s) until the container is gone, for at most `_GONE_SECONDS` (5 s),
  inside the manager's 10 s kill bound. It raises only if the container still stands. This is by
  state, never by docker's message (DECISION-94bfee7c). The `docker version` check for a daemon
  that cannot answer is kept.
- **Checked:**
  - A scripted race (rm exit 1; inspect alive three times, then gone) returns with no error. It
    fails under a mutant with no wait.
  - Example 45 memory, 30 runs on Docker, all passed: 62 "already in progress" responses, no
    kill raised.
  - The Docker tests of `test_workspace_tools.py` and `test_docker_provider.py`: 38 passed.

### Edits to approved tests

These are all in NFR-55's list of M56 edits. Verify each by content (`git diff` against HEAD), not by
mtime:

- `tests/conftest.py`: `_TRACKED` gains `("claim_leases", "lock_key")`.
- `tests/test_general_preset.py`: the last-migration assertion now reads `0030_claim_leases.sql`.
- `tests/test_claim_lock_followup.py`: the C1 test counts lease rows, not advisory locks, and slows
  `_take` and `_release`, not `_try_lock` and `_release`.
- `tests/test_w2_window.py`: the same helpers in its database window test.
- `tests/test_gate_carried.py`, in three places:
  - `held_locks()` counts lease rows;
  - the C6 test, renamed from "declared" to "settled", asserts that a holder keeps **no** pooled
    connection (`before`, not `before + 1`);
  - **the W2 interrupt test**, whose `_try_lock` and `_release` calls became `_take` and
    `_release`. NFR-55 names this file's "C6 and lock-space tests"; the W2 test is neither by name,
    but it is coupled to the advisory lock's helpers. Judge whether NFR-55 licenses it.

- `tests/test_workspace_tools.py`, for the docker gate repair, which NFR-55's list predates:
  - `test_a_kill_that_leaves_the_container_standing_raises` now shortens `_GONE_SECONDS` to 0.5 s
    and also asserts that it polled more than once and raised inside the bound;
  - a new test for the race. Judge whether these keep the old test's intent.

`tests/test_claim_lock.py` is unedited: its two-process tests pass as they were.

## Attack these first

Report each as "probed: <result>" or "not probed: <why>".

1. **The pre-review's ledger.** Does each repair hold, and does each test reach the state it guards?
2. **One holder per key across processes (FR-95, AC-114):**
   - two processes, a killed holder, a holder stalled past its lease;
   - a key taken in the instant its lease lapses;
   - the insert-then-update take racing a release and another take.
3. **Never past the bound (AC-114):**
   - through a real Runner and the real executor;
   - nested bounds, waiting time and a busy pool;
   - a tool with no timeout;
   - the conversion between the monotonic and database clocks.
4. **Stale writes (FR-195):**
   - `record_claim`, a fetch's fresh record and its cross-tenancy copy, each lapsed and retaken;
   - nothing is kept, and the attempt counts (FR-98);
   - any write under a key that skips the check;
   - `held()` reaching a write it doesn't belong to.
5. **The renewer:**
   - one slow write, many keys, many Runners;
   - `aclose()` with a claim held;
   - collection (NFR-39), a standalone lock, and a restarted thread;
   - its connection when idle;
   - a database that hangs or drops connections.
6. **C6:** 32 concurrent holders on a pool of fewer connections. Is any pooled connection held for a
   hold or between polls?
7. **Cancellation (FR-98 C1):** repeated cancels while taking, undoing, holding and releasing. Is
   any row or connection left, and does a call return before its release?
8. **NFR-55 and NFR-58:**
   - FR-95's keys, waits and results unchanged;
   - the in-memory store unchanged;
   - no lease crossing a tenant or project;
   - are the test edits necessary, licensed, and do they keep their intent?

9. **The docker kill repair:**
   - Does a kill still raise when the container truly stands, and stay inside the manager's 10 s
     bound when `inspect` itself is slow?
   - Does anything else take a single state read after a failed removal as final?
   - Was M56 really not the cause of the race's failures?

## Declared limitations: known, recorded, NOT findings

- **Everything declared for M20 to M55,** and the README's rows, including M56's two new rows:
  - processes on either side of M56 do not exclude each other;
  - a lease can lapse while a write that already checked it is in progress, and that write still
    commits while a taker waits for it;
  - a crash between a fetch's artifact and its version write leaves the artifact.
- **A dead holder's row** stays until its key is taken again (FR-195).
- **A task that a tool spawns inside an operation** inherits that operation's lease and bound (N2's
  remainder).
- **M24's declared retries across processes:** a holder that fails is retried by one waiter in its
  own process; waiters in other processes each take their turn.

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
  control approve . M56-claim-leases --gate independent-review \
  --human '<your name>' --reason '<what you verified, and any caveat>'

# fail
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control reject . M56-claim-leases --human '<your name>' --reason '<the defect>'
```

Then report what you checked, what you ran, the result for each attack item (and each ledger row),
and your verdict. Do not commit or publish anything.

## Appendix: the author's mutants

- take ignores a live lease
- take never takes a lapsed lease
- F3 poll locks the live row
- F2 time left read before checkout
- N1 hold outside the try
- N2 run inherits its starter's context
- F1 claims renewal waits on a locked row
- F1 runs renewed only when no claim is held
- first expiry ignores the bound
- bound never reaches the renewer
- bound never read
- ClaimLock ignores lease_seconds
- token never set
- renewer never told of a hold
- within ignores the enclosing bound
- within(None) clears the bound
- release keeps the row
- release deletes another holder's
- cancelled take never undone
- release not run to the end
- claim renewal skipped
- renewer idles out while a claim is held
- renewer thread not started for a claim
- renewal past the bound
- renewal revives a lapsed lease
- renewal ignores the holder
- Runner's lock has a renewer of its own
- write check skipped
- write check ignores expiry
- write check ignores the holder
- write check takes no row lock
- evidence write not checked
- ledger write not checked
- evidence passes no lease
- ledger passes no lease
- executor sets no deadline
