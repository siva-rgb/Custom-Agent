You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M59, round 1. Use a fresh session: Fable 5.2.** M59 was implemented by Opus 5.5. Its
pre-review was one round by Sonnet 5.5 (reading and probing). If your session holds any memory of an
M59 review or pre-review, say so and ask for a fresh one.

M59 opens Phase 6 increment 2 (crash recovery). It builds the record a later milestone (M60) recovers
from, and nothing that recovers yet:
- **the turn record:** every tool turn of a recoverable run on Postgres writes its `paused_turns` row
  with its assistant message, then its prepared, started and finished marks as they happen; a pause
  now sets the row's new `paused` flag instead of creating the row;
- **the task with the run:** `start_run` writes the task's USER message in the run's transaction;
- **idempotency keys:** every tool call the loop drives carries a stable key, on `ToolScope`, on
  `ToolCalled`, and as MCP request metadata;
- **`idempotent` compared on resume:** the manifest records each tool's `idempotent` flag, and a
  resume that changes it is refused.

**What you are judging** is whether M59 builds FR-202 and FR-203 as approved, whether a run that is
never recovered behaves as before except for NFR-60's listed differences, and whether every older test
passes with only NFR-60's listed edits.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding.

## The requirements, verbatim

### Functional

- FR-202: **The turn record** (P6-D25). Amends FR-196, FR-193 and FR-191's list of owned writes. Migration `0032` adds `paused BOOLEAN NOT NULL DEFAULT false` to `paused_turns`, setting it true on the rows that exist.
  - **Whose:** a leased top-level run with neither a plan nor a caller's `budget_lease`, the runs FR-196 records. Children, in-memory runs, runs with a plan and runs given a caller's `budget_lease` write none, as today.
  - **The task with the run:** `start_run` writes the task's USER message in the transaction of the run's row and manifest, so no run exists without its task. This applies to every run on Postgres, and the loop no longer appends the task there; on the in-memory store the loop appends it as today.
  - **Written with the assistant message, in this order:** the model's response, its `after_model` hook, then one store call that appends the assistant message and, if it carries tool calls and its stop reason is finished, the turn's `paused_turns` row, in one transaction, which `ModelCalled` joins when the run's event sink is the SDK's own (as `append_with_event` does today; another sink gets the event in a separate write after it). A response with an unfinished stop reason (FR-26) writes no row, since none of its calls runs. A HALT from the hook, or a hook that raises, writes `ModelCalled` alone, as today's accounting does. If the combined write fails, the run fails as a store failure does, its usage in the `RunResult`, and that `ModelCalled` is not stored. Crash point (b) widens by the hook's duration, declared.
  - **Prepared:** when a batch is prepared, after its `before_tool` hooks and before any call of it reaches step 6, one owned write records each call's post-hook `ToolCall` in `prepared`, and each call refused at steps 1 to 5 in `finished`. From the first batch with a call awaiting approval onward, no batch gets such a write: the atomic pause write records every one of them, their interruptions, their prepared entries with interruption ids and `paused` in one transaction (FR-196), as `append_pause` records the batches after a pause today. So no prepared entry of a call that needs approval exists without its interruption, and no batch after it is prepared ahead of it. If a prepare write fails, every call of the batch is `check_failed` (NFR-30) and none runs; if the pause write fails, every call it would have recorded is `check_failed` and none runs (amends FR-196, whose failure left a mixed batch's other calls to run). A crash during a batch's preparation, before its write, runs that batch's hooks again on recovery, declared (crash point d).
  - **Started and finished:** as FR-196 states for a paused turn, now for every turn of a recoverable run: `started`, a list of positions as today, once a call has its slot and before its step 6, its key recomputed from the position on read (FR-203); `finished` with its result once it ends, merged into the row's `finished` under its position. A failed `started` write leaves the call unrun; a failed `finished` write leaves it started, so a recovery reports it `OutcomeUnknown` (FR-198). These now apply to runs that are never recovered too.
  - **A pause** sets `paused` true in the transaction that writes its interruptions and the prepared entries of every batch from the first one awaiting approval, an update of the row (FR-196's atomic pause write). The flag stays true until the TOOL message removes the row.
  - **Removed** in the transaction that appends the turn's TOOL message, as today. A turn that ends without one, by a crash, a lost lease or a detach, leaves its row, which is what recovery reads. Every write here is owned (FR-191).
  - **Planned stops** (amends FR-193): `aclose()` detaches a run only while its row is `paused`; a running run is cancelled as FR-50 states. `RunControl.paused` follows the row's flag, set by a pause and by a resume of a paused row, and the marks are written whenever the run has a row, not only while paused.
  - **Readers:** `Runner.interruptions`, `resume` and reaping read `paused_turns`; a pause is a row with `paused` true. `paused_turn` keeps its contract and returns `paused`.

- FR-203: **Idempotency keys** (P6-D23). A tool call driven by a run's loop has an `idempotency_key`, a `str`: `str(uuid.uuid5(NAMESPACE, f"{run_id}/{n}/{position}"))`, where `NAMESPACE` is `uuid.uuid5(uuid.NAMESPACE_URL, "agentsdk:idempotency-key:v1")`, `n` is the assistant message's `sequence_no` on Postgres and its 1-based index in the run's history on the in-memory store, and `position` the call's 0-based index among that message's tool calls. It is stable across a pause, a resume and a recovery (on Postgres `sequence_no` is assigned once per insert and history is never rewritten, compaction included), distinct for every call, and the same for a call run again. The model's `tool_call_id` is not used, since a model may repeat one.
  - **None:** under a custom `SessionStore` whose `append` returns no position, and for a `ToolExecutor` driven without the loop, declared.
  - **Delivered:** `ToolScope.idempotency_key`, set with `tool_call_id`; the call's `ToolCalled` payload, so a call run again writes a second `ToolCalled` with the same key. An MCP call sends it as request metadata, `meta={"agentsdk/idempotency_key": key}`, which the pinned `mcp` 2.3.0's `ClientSession.call_tool` accepts. A workspace command carries none, declared.
  - **Not** part of any hash or of the manifest.
  - **`idempotent` compared on resume** (amends FR-198 and FR-197's comparison): each manifest's `tools_sent` entry gains `idempotent`, and a resume re-supplying a tool whose `idempotent` differs is refused `mismatch: tools_sent`, so a declaration changed between crash and recovery cannot turn a call unknown into a call run again. MCP tools are compared through their servers (NFR-36), not here: their entries also record `idempotent`, and a started MCP call whose connected tool's `idempotent` differs from the stored one, or whose server or tool is not connected on resume, is `OutcomeUnknown`. A manifest written before M59 has none, and is compared as today, declared.

### Non-functional

- NFR-60: A run that is never recovered behaves as it did before M59, with the same requests, events and messages. On Postgres the differences are:
  - its task is written with its run's row;
  - `ModelCalled` is written after the `after_model` hook, with the assistant message;
  - each tool turn of a recoverable run writes its `paused_turns` row and marks, and a failed prepare or `started` write fails those calls (FR-202);
  - `ToolCalled` carries `idempotency_key`, and an MCP call sends it as metadata;
  - each manifest's `tools_sent` entry carries `idempotent`;
  - a paused run resumed with a started call that has no result now has an unknown cost (FR-204). The existing tests pass, with only the edits listed in the review prompts, each made by the milestone that names it, as NFR-55 states. The edits expected:
  - `tests/conftest.py`'s tracked tables and the last-migration assertion, for `0032`;
  - `EXPECTED_EXAMPLES`, for examples 49 and 50;
  - tests asserting `not paused`, a paused-only `paused_turns` row, or the separate task write;
  - FR-151's reaping test of a killed `Runner`'s workspace (P6-D28);
  - tests comparing whole `ToolCalled` payloads, manifests' `tools_sent`, or the order of `ModelCalled` and the `after_model` hook;
  - M58's atomic-pause-write removal, now of an update;
  - AC-115's checks of a resumed paused run's cost, where a call was started.

- NFR-61: The turn record's writes are counted and bounded. A tool turn writes one combined write for its assistant message, one per batch before the first awaiting approval, two per call, one per pause and one TOOL message, gated exactly by example 49's count. The time spent inside those store calls is measured over at least 200 calls and reported as a median by example 49, gated under 50 ms on the gate machine. A `finished` merge rewrites the row's `finished` value, so its cost grows with the turn's results, bounded by the tool output cap (FR-30), declared.

- NFR-64: Phase 6's second increment adds no runtime dependency (NFR-6). Keys use the standard library's `uuid`. Migration `0032` only adds a column. A `Runner` of the previous version reads every row as paused, so it must not list, decide or resume on a migrated store; every process sharing the store runs this version, declared.

### Acceptance

- AC-117: FR-202 and FR-203, on Postgres and in memory:
  - a run's task is written with its row;
  - each tool turn of a recoverable run writes its turn record in one transaction with its assistant message, and with its `ModelCalled` under the SDK's event sink, after the `after_model` hook, and a response with an unfinished stop reason writes none;
  - each call's prepared, started and finished marks are written as stated, each an owned write, and a failed prepare write fails its batch `check_failed` with no call run;
  - every batch from the first with a call awaiting approval is recorded only by the atomic pause write, and a failed pause write runs none of its calls;
  - the row is removed with the TOOL message, a pause sets it paused, and `aclose()` detaches only a paused row's run;
  - every call's key is a `str` matching FR-203's formula on Postgres and in memory, stable across pause, resume and recovery, distinct per call, the same for a call run again, and present in `ToolScope` and `ToolCalled`;
  - an MCP test server receives the key in the request's metadata;
  - a resume re-supplying a tool with a different `idempotent` is refused `mismatch: tools_sent`;
  - increment 1's tests pass with only NFR-60's listed edits.

**Split across milestones (P6-D29):** NFR-61's count and timing are gated by example 49, which is
M60's. M59 builds the writes NFR-61 counts; check that their number per turn matches NFR-61's
formula, but the example and its 50 ms gate are not M59's. Likewise "stable across recovery" and
FR-204's unknown cost need M60's recovery; M59 shows stability across pause and resume, and that the
key is recomputed from the stored position.

## The records

All are in `.genesis/project.json`; read each in full there.

- **DECISION-62c766a6 (owner):** Phase 6 finishes in three increments; increment 2 is crash recovery
  with idempotency keys.
- **DECISION-bf585ac4 (owner):** increment 2's choices: explicit resume, from the last stored step,
  the key passed to the tool, top-level runs only.
- **DECISION-d560656e (owner):** proof before gates; gates run once, at the end.
- **DECISION-c697f36c:** the review stopping rule (above).
- **KNOWLEDGE-a35e3b4a (M59 pre-flight):** mcp 2.3.0 delivers `call_tool(..., meta=...)` to the
  server as `ctx.request_context.meta`.
- **KNOWLEDGE-a39f780d:** the MCP fixture servers run on the base interpreter, whose older user-site
  pydantic drops extra `_meta` keys. `tests/fixtures/mcp_servers.py`'s new `meta` kind puts the
  venv's site first. Judge whether the MCP key test can pass without the key really arriving.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `06b7e94` (increment 2 specified and planned). M59 is uncommitted. The gates ran
on source hash `c4a46c8e7a49…` and passed: unit 30, regression (full suite), docker.

- **New, untracked:**
  - `agentsdk/migrations/0032_turn_record.sql` (17 lines);
  - `tests/test_turn_record.py` (436 lines) and `tests/test_idempotency_keys.py` (406 lines): the
    unit gate, 30 tests, all on Postgres where a store is needed.
- **Changed SDK files:** `agentsdk/loop.py` (+177/-), `agentsdk/postgres.py` (+151/-),
  `agentsdk/api.py`, `agentsdk/executor.py`, `agentsdk/mcp/__init__.py`, `agentsdk/scope.py`.
  `git diff HEAD -- agentsdk/` shows them. **No new dependency. SPEC.md is unchanged.**
- **Changed test files:** listed below under "Edits to approved tests".

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL is in `.env`.
  - **Never print credentials or a connection string, and never read `.env` or `secret.json`.**
  - On a database error print the exception type only.
  - M59 makes no gateway call; its tests' models are scripted.
- **Host:** Windows 11 Home, Python 3.11.
  - **This laptop sleeps when idle, and on battery even a guarded run sleeps.** Run anything longer
    than a few minutes under a wrapper that holds
    `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`, after
    checking `(Get-CimInstance Win32_Battery).BatteryStatus` is 2 (mains).
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running.
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running.** Never pull, build, prune, stop or restart anything; touch only your
  own containers, volumes and networks; the owner's redis containers stay.
- **Line endings vary by file,** and a scripted edit can change them. A mutant whose edit silently
  never applies looks exactly like a surviving one: assert the file changed before you run its test,
  and restore it byte for byte, verified by SHA-256. Run mutants with `python -B` (stale `.pyc` can
  load a same-sized mutant written within the same second).
- **A mutant that survives** may mean the code is redundant, or that the test never reaches the state
  it guards. Show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m59r1-...`) and remove every row you write by
  their exact ids. A row left in a table `tests/conftest.py` tracks (including `paused_turns`) fails
  the next test session (AC-44).

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44). Check first that no other
  python or node process of yours is running. The owner's Jupyter kernels run as
  `ipykernel_launcher` processes; leave them alone.
- Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
- **Do not kill a gate or a test session mid-run;** a killed session leaves rows that fail the next.
- **Durations:** the unit gate file takes a few minutes; the full suite about 1 h 45 min; the Docker
  gate over 2 h. Do not rerun the gates; their evidence is current. Run what you need to probe.

## Task under review

### What M59 builds

- **Migration 0032:** adds `paused` (existing rows true, then default false), only if missing.
- **`PostgresRunStore.start_run(..., task=None)`:** the task's USER message in the run's transaction;
  `writes_task = True` tells the Runner, which then passes `task_stored=True` to the loop so it skips
  its own append. `task` is now checked with the other written values (`cannot be stored`).
- **`PostgresSessionStore.append_turn(run_id, message, record, sink, event_type, payload) -> int`:**
  one transaction: the assistant message, the turn row when `record` (`_insert_paused_turn(...,
  paused=False, merge=False)`), and `ModelCalled` through `sink.write(conn, ...)` when the sink is the
  SDK's own; otherwise the event is emitted after the transaction.
- **`turn_prepared(run_id, prepared, finished, *, owner)`:** the owned prepare write, an UPDATE that
  raises if the row is missing.
- **The pause write** merges into the existing row: `prepared` gains the new entries less every key
  already in `finished`, and `paused = old OR new`.
- **Readers** (`resume_state`, `claim`, `resumable_runs`) read only rows with `paused` true.
- **`_write_terminal_row`** (a run's final status) now also deletes the run's `paused_turns` row in
  the same transaction (pre-review finding F4).
- **The loop (`agentsdk/loop.py`):**
  - on a store with `append_turn`, the `after_model` hook runs **before** the message and
    `ModelCalled` are written; HALT or a raising hook writes `ModelCalled` alone (the hook's own
    exception is re-raised even if that write fails);
  - `_record_prepared` before `_run_ready` for each batch not awaiting approval; a failed prepare
    write marks every ready call `check_failed` (a lost lease becomes a cancel);
  - a failed pause write marks every call it would have recorded `check_failed`;
  - the started and finished marks are keyed on `_recorded` (the run has a row), not only on paused;
  - every executor call is wrapped in `_keyed_call(index, ...)`, which sets the `CALL_KEY`
    contextvar for that call; `_turn_number` is the message's `sequence_no` or history index.
- **The executor:** `idempotency_key(run_id, number, position)`; `_invoke` sets
  `scope.idempotency_key`; `ToolCalled` carries it when set; `resumed(..., started=False)` returns
  `OutcomeUnknown` instead of resolving a started call whose tool is gone (pre-review F1).
- **MCP:** the server tool's `call` reads the key from `ToolScope` (the contextvar does not cross to
  the MCP loop thread) and sends `meta={"agentsdk/idempotency_key": key}` on `call_tool` and on the
  resource-read tool's `read_resource`.
- **`api.py`:** the manifest's `tools_sent` entries gain `idempotent` and `mcp`; a resume compares
  `idempotent` for non-MCP tools (refusing `mismatch: tools_sent`); a pre-M59 manifest (no such
  keys) is compared as before; `_rebuilt` hands the stored `idempotent` and the MCP names to the
  loop, which treats a started MCP call whose flag changed, or whose tool is gone, as `OutcomeUnknown`.

### How the author checked it

- 30 tests in the two gate files, written to fail on the code before each fix.
- 9 mutants (appendix), each undoing one fix: all 9 killed, sources restored by content.
- The full non-Docker suite (4,277 tests): 29 older tests failed on M59's intended changes and one
  real gap (`task` not checked); all fixed (below), then the 10 affected files rerun: 780 passed.
- The Docker tests of the four files touching changed code: 30 passed. Then the three gates, once.

## The pre-review and its repairs

| Finding | What it was | Disposition |
|---|---|---|
| F1 (blocking) | A started MCP call whose server is gone on resume wrote `ToolNotFound`, then `OutcomeUnknown`: two events | Fixed: `resumed(..., started=True)` decides before any write. Test: `test_a_started_mcp_call_whose_server_is_gone_on_resume_is_outcome_unknown_once` |
| F2 | MCP tools recognised by `__` in the name, so a user tool `my__tool` was misjudged | Fixed: `mcp` recorded in the manifest entry; `_is_mcp_entry` uses it, falling back to the name only for a pre-M59 manifest. Tests: the changed-MCP-idempotent test and its control |
| F3 | A failing `ModelCalled` write could replace the `after_model` hook's own exception | Fixed: the hook's exception is re-raised. Test: `test_turn_record.py`'s raising-hook test |
| F4 | A run cancelled or failed between its message and its calls kept a turn row | Fixed: the terminal write deletes it. Test: `test_a_run_cancelled_between_its_message_and_its_calls_keeps_no_turn_record` |
| F5 | The hook-first order applied only to recorded turns; `read_resource` carried no key | Fixed: hook-first for every run on a store with `append_turn` (FR-202 says every Postgres run); `read_resource` sends `meta`. Tests: the hook-order test, the MCP key test |
| F6 (disputed) | "The combined write is not owner-checked" | Not a defect: its message insert is the owned one (`owner` condition, raises `RunLeaseLost`). Check this yourself |
| Suite | `start_run` wrote `task` without the unfit-value check every other written value has | Fixed: `("task", task, "TEXT")` in the check list; `test_persistence.py`'s unfit cases gain `task` |

A missing or false row in this table is itself a finding.

### Edits to approved tests (NFR-60's M59 entries, and nothing else)

Check each by content (`git diff HEAD -- tests/`), not by timestamp. For each, say whether it falls
under an NFR-60 bullet and whether it weakens what the test checked.

- `tests/test_general_preset.py`: the last-migration assertion names `0032_turn_record.sql`
  (NFR-60: "the last-migration assertion, for `0032`").
- `tests/conftest.py`: **not edited.** `0032` adds a column, not a table; `paused_turns` is already
  tracked. Say if you think it needed an edit.
- `tests/test_telemetry.py`: `ADDED_BY_M59 = {"ToolCalled": {"idempotency_key"}}` in the per-event
  field check, and `idempotency_key` dropped in `summary`'s two-run comparison ("whole `ToolCalled`
  payloads").
- `tests/test_concurrency.py`, `tests/test_run_handles.py` (`shape`),
  `tests/test_interruption_record.py` (`_VARYING`): `idempotency_key` excluded from two-run
  comparisons, since it is derived from the run id ("whole `ToolCalled` payloads").
- `tests/test_context_policy.py`: the expected `tools_sent` entries gain `idempotent` and `mcp`
  ("manifests' `tools_sent`"). **`mcp` is not named by FR-203;** it is the F2 repair. Judge whether
  recording it is within FR-203's "their entries also record `idempotent`" and NFR-60's bullet.
- `tests/test_run_handles.py`'s held-store-write test and `tests/test_run_leases.py`'s takeover test:
  patch `append_turn` / `PostgresEventStore.write` instead of `append` / `emit` ("the order of
  `ModelCalled` and the `after_model` hook", "the separate task write").
- `tests/test_durable_resume.py`: the pause-write-failure test breaks only the merging call of
  `_insert_paused_turn` and asserts it was reached ("a paused-only `paused_turns` row"); a stub of
  `ToolExecutor.resumed` takes the new `started` argument.
- `tests/durable_removals.py` (M58's removals): the atomic-pause-write cover gains the `prepared`
  partial; the outcome-unknown removal's anchor quotes the `_keyed_call` form ("M58's
  atomic-pause-write removal, now of an update").
- `tests/test_mcp_client.py`: the bounds inventory's three keys quote the calls with their new `key`
  / `**meta` arguments; the bounds are unchanged. **Not named by NFR-60.** NFR-55 names this
  inventory's edits for M55; judge whether this is a listed edit or an unlisted one.
- `tests/test_persistence.py`: the unfit-value table gains `task`. **Not named by NFR-60;** the
  test requires an unfit case for every value `start_run` writes, by construction.
- `tests/fixtures/mcp_servers.py`: a new `meta` kind (a fixture, not a test).

Edits NFR-60 lists that M59 did **not** make, as not M59's: `EXPECTED_EXAMPLES` (examples 49 and 50,
M60 and M61), FR-151's reaping test (P6-D28, M60), AC-115's cost checks (FR-204, M60).

## Attack these first

Give an explicit result for each item: "probed: ..." with what you ran, or "not probed".

1. **The combined write.** Is the assistant message, the turn row and `ModelCalled` really one
   transaction under the SDK sink? What happens under another sink, a custom `SessionStore`, the
   in-memory store? Is it owned? Is the hook really first, and does HALT or a raising hook write
   `ModelCalled` once and no message?
2. **Prepared versus the pause.** Can any call that needs approval get a prepared entry without its
   interruption? Can a batch after the first awaiting approval get a prepare write? On a failed
   prepare or pause write, can any call run? Does the pause merge drop finished keys correctly, and
   can it lose a prepared entry it should keep?
3. **Readers and the flag.** Can a running (unpaused) row be listed, decided, resumed, claimed or
   spared from reaping as if paused? Does `aclose()` detach a running run? Does `RunControl.paused`
   follow the flag through a pause, a resume and the TOOL message?
4. **Row lifetime.** After every ending (completed, failed, cancelled, max turns, budget, a lost
   lease, a detach, a raising hook), is the row present exactly when FR-202 says it is?
5. **The key.** Is it FR-203's formula on both stores? Stable across pause and resume, distinct per
   call (including a model that repeats a `tool_call_id`), the same on a rerun, None where declared?
   Is it in `ToolScope` and `ToolCalled` for parallel calls (does the contextvar leak between
   concurrent calls)? Is it absent from every hash and the manifest?
6. **MCP.** Does the server really receive the key (not a fixture artefact; KNOWLEDGE-a39f780d)? For
   `read_resource` too? A started MCP call on resume: flag changed, server gone, tool gone: exactly
   one `OutcomeUnknown` event and no run? And the idempotent control runs again with the same key?
7. **The resume comparison.** A changed `idempotent` refused `mismatch: tools_sent`; a pre-M59
   manifest compared as before; can `mcp` in the entry be forged or misread so a non-MCP tool skips
   the comparison?
8. **NFR-60.** For a run never recovered, are requests, events and messages the same as before
   except for the listed differences? Compare against HEAD (`git stash` is not allowed; use a
   `git worktree` of HEAD in your own temp folder, and remove it after). Do the write counts per
   turn match NFR-61's formula?
9. **The migration.** Idempotent? Existing rows true, new rows false? NFR-64's "only adds a column"?
10. **The test edits** above: each listed, each not weakening its test.

## Declared limitations: known, recorded, NOT findings

- **Crash point (b)** widens by the `after_model` hook's duration (FR-202).
- **Crash point (d):** a crash during a batch's preparation runs its `before_tool` hooks again on
  recovery (FR-202).
- **No key** under a custom `SessionStore` whose `append` returns no position, for a `ToolExecutor`
  driven without the loop, and for workspace commands (FR-203).
- **A pre-M59 manifest** has no `idempotent`; it is compared as before (FR-203).
- **A previous-version `Runner`** on a migrated store reads every row as paused; every process must
  run this version (NFR-64).
- **`finished` merges** rewrite the row's value, growing with the turn's results (NFR-61).
- **Recovery itself**, the recoverable listing, abandon, example 49 and FR-204's unknown cost are
  M60's (P6-D29).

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

`mutants.py` (in the author's scratchpad): each undoes one fix, asserts the anchor occurs once, runs
its killing test with `python -B`, and restores the file. All 9 killed:

1. F1: `unknown = False` in `_continue_paused` → the gone-server test.
2. F4: the terminal write's `DELETE FROM paused_turns` removed → the cancelled-between test.
3. FR-203: `changed = False` for MCP → the changed-MCP-idempotent test.
4. FR-203: `"idempotent"` dropped from `tools_sent` → the changed-idempotent refusal test.
5. FR-202: a failed pause write marks only the staged calls → the failed-pause-write test.
6. FR-202: a failed prepare write marks none → the failed-prepare-write test.
7. FR-202: the task not passed to `start_run` → the task-once test.
8. FR-202: `combined = False` (event before the hook) → the hook-order test.
9. FR-203: the MCP key not read from the scope → the MCP metadata test.

The `task` unfit check, added after the mutant run, is pinned by `test_persistence.py`'s unfit-value
test, which failed without it.
