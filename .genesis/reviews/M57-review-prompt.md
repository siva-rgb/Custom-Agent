You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M57, round 1. Use a fresh session: Fable 5.2** (the owner's choice for this round,
DECISION-c7e1a9ee). M57 was implemented by Opus 5.5; its pre-review was run by Fable 5.2 and by
Sonnet 5.5, independently. If your session holds any memory of an M57 review or pre-review, say so
and ask for a fresh one.

M57 completes Phase 6 increment 1: durable pauses. A top-level run on PostgreSQL that pauses on tool
approval records its turn in `paused_turns`. When its process dies, any `Runner` on its store resumes
it with `Runner.resume(run_id, spec, config)`, the same spec and configuration, once its lease (M55)
has lapsed: finished calls are kept in position and never re-run, no `before_tool` hook runs twice, a
started call of a tool that is not idempotent is reported `OutcomeUnknown`, spend continues, and its
workspace is reattached or, when it is gone, replaced with the model told. `Runner.aclose()` detaches
a paused run, writing nothing and keeping its workspace, instead of cancelling it.

**The owner's rules.** Every issue is fixed in the milestone that found it; nothing carries to the
next. And the review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is
the last; its findings are fixed without another round. So report everything you find, and say
clearly which you would block on.

The requirements are quoted below **verbatim from SPEC.md as approved**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. M57 amended SPEC.md once, with the owner's approval (below).

## The requirements, verbatim

### From the decisions table

| Decision | P6-D1 to P6-D19, 2026-11-12 |
|---|---|
| P6-D2 Resume | From the store: `Runner.resume(run_id, agent, config)` rebuilds the run from Postgres within the caller's tenancy. No serialized `RunState`. The in-memory store keeps today's limits |
| P6-D3 Unknown calls | A tool call whose outcome is unknown is never re-run: it is recorded `OutcomeUnknown` and the model is told it may or may not have happened. A tool declared idempotent may be re-run |
| P6-D4 Workspaces | On resume, the run's workspace is found by its labels and reattached if the provider still has it; if not, the run resumes with a fresh workspace and the model is told what was lost |
| P6-D6 Spec on resume | The caller re-supplies the `AgentSpec` and `RunConfig`, checked against the stored hashes; any mismatch is refused |
| P6-D7 Pause kinds | Tool approvals of top-level runs, delegation spawn approvals included. An MCP input request cannot survive its server session; a child paused inside its parent's tool call is refused |
| P6-D9 Idempotent default | `ToolSpec.idempotent` defaults to `False` (amends FR-4). The SDK's read-only tools declare `True`, so their recorded values are unchanged |
| P6-D10 Planned stops | No release flag. A planned stop is `Runner.aclose()`: it detaches each run paused with a recorded turn, rather than cancelling it, lets its lease lapse and spares its workspace, so it can be reattached (amends FR-151, NFR-44). Every other stop (a cancelled caller, a timeout, a loop shut down without `aclose()`, a collaborator's `CancelledError`) cancels as FR-50 and P4-D14 state |
| P6-D11 Configuration on resume | Resume also refuses a changed workspace spec, budget policy, MCP servers, `max_output_tokens`, `reasoning_effort`, scheduler limits, `approval_timeout`, `max_turns` or principal |
| P6-D12 A lost workspace | When the workspace is gone at resume, approved calls that use it fail with a `WorkspaceLost` tool error rather than run in the fresh one |
| P6-D16 The paused turn | A pause writes one `paused_turns` row with its interruptions, atomically: the finished calls' results, the prepared calls still to run, and the calls started; a resumed turn never re-runs a hook or a finished call |
| P6-D18 Orphans | On resume, a child of the run still `running` ends `cancelled`, its pending interruptions decided `cancel`. A run with a plan, or given a caller's `budget_lease`, is not resumable in increment 1 |
| P6-D19 Milestones | M55 run leases and deciding across `Runner`s (example 46); M56 claim leases; M57 the paused turn, planned stops and `Runner.resume` (example 47; FR-193 moved here from M55 on 2026-11-13, since it needs the paused turn's record; `RunNotResumable`'s offline proof and AC-113's resume clause on 2026-11-14, M55 round 1, since only a resume can reach them); M58 the exit signal (example 48) |

### "#### M57: the paused turn and `Runner.resume`"

- FR-196: **The paused turn** (P6-D16). Migration `0031` adds `paused_turns(run_id, tenant_id, project_id, sequence_no, finished JSONB, prepared JSONB, started JSONB, created_at)`, its run key referencing `runs` with `ON DELETE CASCADE`; `sequence_no` is the paused assistant message's.
  - **Written atomically:** one store call writes the pause's interruptions and its `paused_turns` row in one transaction. If that call fails, every call of the turn awaiting approval is `check_failed` (NFR-30) and nothing of the pause is kept.
  - **`finished`:** each call of the turn with an outcome, by position, whether it ran or was refused at steps 1 to 5: its `ToolResult` with its provenance, as the TOOL message will hold it.
  - **`prepared`:** each call still to run, by position: its post-hook `ToolCall`, and the interruption that holds it, if any.
  - **`started`:** once a prepared call has its concurrency slot and before its step 6, its position is added; when it ends, its result moves to `finished`. Each update is an owned write (FR-191).
  - A turn whose approvals are all decided by standing decisions still writes its row. The row is removed in the transaction that appends the turn's TOOL message. Children, in-memory runs, runs with a plan and runs given a caller's `budget_lease` write none, so they keep today's cancellation and are never stranded unresumable (P6-D18). `PostgresSessionStore.append` returns the message's `sequence_no`.
- FR-197: **`Runner.resume(run_id, agent, config)`** (P6-D2, P6-D6, P6-D11). Returns a `RunHandle` of the resumed run.
  - **Refused, `RunNotResumable` naming the reason, before any row is written:** an in-memory store; an unknown run or one outside the caller's tenancy (`unknown`, naming no other tenant's run); a run that has ended; a child (P6-D7); a run with a plan (`plan_versions` rows) or given a caller's `budget_lease` (its manifest's `budget_reservations` naming a node other than the single run's) (P6-D18); a run with no `paused_turns` row; a live lease; and a mismatch with the run's manifest or row in `agent_spec_hash`, `instructions_hash`, `model_id`, the non-MCP entries of `tools_sent`, the workspace record (provider included, so another provider is refused), `budget_policy`, `gate_policy`, `mcp_servers`, `max_output_tokens`, `reasoning_effort`, `scheduler_limits`, `approval_timeout`, `role_turns`, `max_turns` or `principal_context`. A `RunConfig.context_policy` is not in the manifest and cannot be compared, declared. MCP tools are compared through `mcp_servers` and, per approved call, its `tool_hash` (NFR-36); no connection is opened before the claim.
  - **Claimed:** one `UPDATE runs SET owner = me, lease_expires_at = now() + lease_seconds WHERE run_id = ... AND status = 'running' AND lease_expires_at < now() RETURNING`, so of two `Runner`s resuming at once exactly one proceeds; the other gets `RunNotResumable('claimed')`. A row with no lease (written before M55) has no `paused_turns` row, so it is refused before the claim.
  - **Rebuilt:** history from `messages`; the event sequence continues (FR-18); usage and cost from the run's own `ModelCalled` and `WorkspaceCommandEnded` events, as a run that never stopped reports them, its children's staying on their own rows and events, an unknown cost staying unknown (NFR-11, NFR-23); the run's `BudgetGovernor` is built as `_budgeted` builds it and charged with that spend plus each descendant's, summed from the descendant's own events, so the budget resumes where it stood (FR-172, FR-184; DECISION-23552895); the delegation task count from its children's rows; turns as the highest `turn` in its `ModelCalled` events. The compactor starts afresh from the stored history, which holds any summary message; its counters restart, declared.
  - **Orphans** (P6-D18): the claim statement also takes the run's children still `running`, so the resumer owns them; each ends `cancelled`, its pending interruptions decided `cancel`, written as their owner. Their workspaces are reaped by the owner rule.
  - **New names:** `RunNotResumable`, `RunLeaseLost`, `RunDetached` and `ClaimLeaseLost` are `AgentSDKError`s; `OutcomeUnknown` and `WorkspaceLost` are tool error types; `RunResumed` and `ToolOutcomeUnknown` join `EventType`, their payloads documented with it.
  - **Emits `RunResumed`** with the previous owner, the new one, and the pending interruption ids. The resumed handle's stream starts there, and telemetry opens a new `invoke_agent` span for it. The manifest is not rewritten.
  - **The turn continues** from its `paused_turns` row: the pending decisions are awaited as today's wait does, standing decisions included, and overdue ones decided `expiry` (FR-192). Then the prepared calls run in issue order (P4-D13), no `before_tool` hook re-run, an approved MCP call's `tool_hash` re-checked (NFR-36), and the turn's TOOL message holds every result in position. An idempotent started call that runs again runs its `after_tool` hook again.
- FR-198: **Unknown outcomes** (P6-D3, P6-D9). `ToolSpec.idempotent` defaults to `False` (amends FR-4). The SDK's read-only tools that relied on the old default (the host file readers, `fetch_url`, web search) declare `True`; its writing tools that relied on it (`record_claim`, `supersede_claim`, the orchestrator's plan tool) become `False`. `idempotent` is not in a tool's `schema_hash`, so a resume re-supplying a tool declared differently is not refused, declared. A call in `started` of a tool not idempotent is never run again: its result is a tool error of type `OutcomeUnknown`, "this call was started before the run's process stopped; it may or may not have happened", and a `ToolOutcomeUnknown` event names it. An idempotent tool's started call runs again.
  - **Input requests** (P6-D7): an `additional_user_input` or `external_tool_input` interruption still pending when its run is resumed is decided `cancel`, source `cancel`, and its call is `OutcomeUnknown`.
- FR-199: **The workspace on resume** (P6-D4, P6-D12).
  - **Spared:** reaping skips a workspace whose run is `running` with a `paused_turns` row, as the run's store reads it. A `Runner` with no store, or another store, reaps as today; declared. A pause nobody resumes keeps its workspace until its run ends, declared; increment 2's recovery ends such runs.
  - **Reattached:** on resume the run's workspace is found by its `agentsdk.workspace` label from its `workspaces` row. If the provider still has it, it is adopted into this `Runner`'s workspaces, taking a slot, so its `aclose()` and leases cover it; an egress workspace's proxy is started again, and FR-162's records continue. Reaping skips it while the run's lease is live.
  - **Lost:** if the provider no longer has it, the run gets a fresh workspace from its spec. Each prepared call of a workspace tool (FR-146), approved or not, fails with a `WorkspaceLost` tool error, and the model's next turn is told, in a user message the SDK writes, that the workspace was lost and started again.
  - **Declared:** a resume on another host finds no workspace there and starts fresh; the original host's volume is reaped by that host's next `Runner` once the run has ended. Snapshots are restorable by the application as FR-169 states; resume restores none.
- FR-193: **Planned stops** (P6-D10). Amends FR-151 and NFR-44 for a leased top-level run with a `paused_turns` row. Every other stop, and every other run, is unchanged: cancelling `Runner.run`'s caller, a timeout around it, an event loop shut down without `aclose()`, and a collaborator's `CancelledError` still end a run `cancelled` (FR-50, NFR-17, P4-D14).
  - **Detached by `aclose()` only:** `aclose()` signals each such run, thread-safely, as `RunControl.request` is (it may run off the run's loop). The run takes FR-191's silent stop, its id leaves the renewer's `held`, and its task ends; its lease lapses within `lease_seconds`, during which it is listed `owner_live` and not resumable, declared. `RunHandle.result()` and `Runner.run()` raise `RunDetached`, an `AgentSDKError`; the run stays `running` and resumable. This amends NFR-17 for a detached run only.
  - **Writes nothing:** for a detached run each cancellation write is suppressed: `cancel` decisions, the cancelled TOOL message, `ToolCalled` events of calls cut off, `RunCancelled`, the terminal row, `WorkspaceCommandEnded` for the command `aclose()` kills, and the workspace's removal. Its children end `cancelled` on their own rows as today, with nothing written on the parent's stream.
  - **The workspace:** a command still running is killed, and that call stays in `started` (FR-196). The workspace, its volume and its snapshots are kept: the manager keeps the ids of spared workspaces and of their snapshots (its snapshot map gains the workspace id), and its closing sweep of the `Runner`'s labelled resources skips them. An egress workspace's proxy and network are removed through a new provider operation, `stop_egress(handle)`, to be started again on reattachment (FR-199). Every other workspace is removed as FR-151 states.
  - A run that loses its lease or ends releases its workspace slot; a detached run's space is forgotten without removal, freeing its slot.
- FR-200: **Example 47** (`scripts/47_durable_pauses.py`), its `--offline` mode as example 46's, proving the in-memory refusal `RunNotResumable` too (moved from example 46), and on Postgres with `FakeProvider` and with Docker. A gate test also resumes, in one process, a run paused by another `Runner` sharing one `FakeProvider`, as the reattach branch's witness off Docker. The example: a process pauses a delegating general agent on a spawn approval and on a `run_command` approval, with an earlier batch already run, and is killed; a second process lists the pauses (`owner_live` false), decides them, resumes the run with the same spec, and the run completes with the earlier batch's results kept in position and its spend continuous. On Docker the workspace is reattached with its files; on `FakeProvider`, whose workspaces die with their process, the lost-workspace branch is the witness. A paused run whose `Runner` is closed with `aclose()` detaches, raises `RunDetached`, keeps its workspace and is resumable once its lease lapses, while a paused run whose `Runner.run` caller is cancelled ends `cancelled` as before. A resume with a changed spec, a changed configuration, a child, an in-memory store, and a live lease is each refused. Each check names its subject with a store witness and fails when the subject never happened.

### The leases it builds on (M55)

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
  - `tests/test_run_leases.py`'s `test_the_runs_own_approval_writes_each_carry_its_owner`, whose spy also counts each interruption a paused turn writes through `append_pause` as an `interruption` write carrying `append_pause`'s owner (FR-196, M57).
- NFR-56: At most one process drives a run. A run is taken over only by FR-197's single claim after its lease lapsed, FR-191's owned writes are conditioned on its owner, and an owner that finds itself taken over stops its work and writes nothing more; proved under contention, with processes killed, on Postgres. The window between a lease check and a call's step 6, and the writes FR-191 leaves unconditioned, are declared.
- NFR-57: A resumed run never repeats a side effect it may already have caused: no finished call and no `before_tool` hook runs again, and a started call of a tool not idempotent is reported `OutcomeUnknown`, never re-run (P6-D3).
- NFR-58: Durability never crosses tenancy. Listing, deciding, resuming, reattaching a workspace and taking a claim lease are each confined to the caller's tenant and project, and a refusal never names another tenancy's run (NFR-2, NFR-25).
- NFR-59: Phase 6's first increment adds no runtime dependency (NFR-6). Leases, the renewer and holder tokens use PostgreSQL and the standard library.

### Acceptance

- AC-115: FR-193 and FR-196 to FR-200, on Postgres, with `FakeProvider` and on Docker: a killed process's paused run is resumed by another with the same spec and configuration and completes, its paused turn's finished results kept in position, no `before_tool` hook or finished call run again, its usage, its budget (its children's spend included, DECISION-23552895), turns and task count continuous; its workspace is reattached with its files (on Docker, and in one process on `FakeProvider`), and a lost one fails its prepared workspace calls `WorkspaceLost` with the model told; a started call of a tool not idempotent is `OutcomeUnknown` and an idempotent one runs again; a pending input request is decided `cancel`; an orphaned child is taken and ends `cancelled`; `aclose()` detaches a paused run with nothing written, raises `RunDetached`, drops it from the renewer so its lease lapses, spares its workspace and snapshots and removes the rest, while a cancelled `Runner.run` caller, a timeout, a loop shut down without `aclose()` and `RunHandle.cancel()` still end it `cancelled`; of two resumes at once exactly one proceeds; a run resumed by the `Runner` that held it before gets a fresh owner value (moved from AC-113); each refusal of FR-197 raises before any row is written; a paused run's workspace is never reaped by a `Runner` on its store; example 47 holds every check, and each fails without its subject.

## The records

- **DECISION-c7e1a9ee (M57 pre-flight, owner):** one milestone, built in stages; two pre-reviewers
  (Fable 5.2, Sonnet 5.5); Fable 5.2 for round 1; edits to approved tests limited to NFR-55's M57
  entries, any other break brought to the owner first.
- **DECISION-23552895 (owner, during M57):** a resumed run reports its own usage and cost, as a run
  that never stopped does (a delegating parent's children's spend stays on their rows); its rebuilt
  `BudgetGovernor` is charged with each descendant's spend too. Found by example 47's spend check: the
  original FR-197 wording counted children spawned before the stop but not after.
- **The SPEC amendment (owner-approved 2026-11-17, spec and plan re-approved):** FR-197's "Rebuilt"
  clause and AC-115 reworded per DECISION-23552895, and NFR-55 gained the `test_run_leases.py` spy
  entry. All three are quoted above as they now stand. `git diff HEAD -- SPEC.md` shows exactly them.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `272f6e9` (M56). M57 is uncommitted.

- **New:** `agentsdk/migrations/0031_paused_turns.sql`, `tests/test_durable_resume.py` (the gate
  file, 85 tests: 80 run without Docker, 5 marked `docker`) and `scripts/47_durable_pauses.py`.
- **Changed:** `agentsdk/__init__.py`, `api.py`, `builtin_tools.py`, `errors.py`, `events.py`,
  `executor.py`, `handle.py`, `loop.py`, `mcp/__init__.py`, `postgres.py`, `tools.py`,
  `workspace/__init__.py`, `workspace/docker.py`, `workspace/manager.py`, `workspace/records.py`,
  `README.md` and `SPEC.md`, plus the approved tests listed below.
- **No new dependency.**

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis while a gate runs.**

- **Configuration:** DATABASE_URL is in `.env`. **Never print credentials or a connection string.**
  On a database error print the exception type only. M57 makes no gateway call.
- **Host:** Windows 11 Home, Python 3.11.
  - **This laptop sleeps when idle.** Run anything longer than a few minutes under a wrapper that
    holds `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`.
    Before calling any delay real, compare wall time with monotonic time.
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child.
    Killing it alone leaves the child running.
- **A synchronous tool runs inline on the run's event loop:** a probe tool that blocks freezes the
  loop. Use async tools that wait without blocking.
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running**, with the image
  `python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df` present. **Never
  pull, build, prune, stop or restart anything,** and touch only containers, volumes and networks your
  own probes create. The owner's own containers (redis among them) stay. Report how many containers,
  volumes and networks labelled `agentsdk.workspace` remain at the end: 0 of yours.
- **Line endings vary by file,** and a scripted edit can change them.
  - A mutant whose edit silently never applies looks exactly like a surviving one. Assert that the
    file changed before you run its test, and restore it byte for byte, verified by SHA-256.
  - **The same holds for a runtime patch:** count how often it fired, and treat zero as no result.
  - A mutant that survives may mean the code is redundant, or that the test never reaches the state
    it guards. Show which before you report it.
- **Rows:** use tenants of your own (for example `SYN-m57r1-...`), never `SYN-m57`: the gate file's
  fixture deletes every `SYN-m57` row after each test, so a probe there is wiped by any test session
  and wipes its rows in turn (this happened during the pre-review). Remove every row you write, by
  your tenants: interruption_decisions, interruptions, standing_decisions, workspace_commands,
  workspace_snapshots, workspaces, paused_turns, plan rows, run_events, messages,
  execution_manifests, then runs, children first. `paused_turns` is in `tests/conftest.py`'s
  `_TRACKED`, so a row left behind fails the next test session (AC-44).

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44).
  - Check first that no other python or node process of yours is running.
  - The owner's Jupyter kernels run as `ipykernel_launcher` processes. Identify them by command line
    and leave them alone.
  - Run with `-p no:cacheprovider`. `pytest.ini` deselects Docker tests unless you pass `-m docker`.
  - **Do not kill a gate mid-run.**
- **Gates:** run `genesis gate . M57-durable-resume --timeout 10800000` in the background, kept awake:
  - unit: `tests/test_durable_resume.py`, about 2 minutes;
  - regression: the full suite, about an hour;
  - docker: the Docker-marked workspace suites and the gate file's, over two hours (M56's took
    1 h 52 min; a 2-hour timeout killed M57's first run at 96%).
- Example 47: `python scripts/47_durable_pauses.py --offline`, `--postgres`, `--postgres --docker`.

## Task under review

### What M57 builds

- **The paused turn (FR-196).** `PostgresInterruptionStore.append_pause` writes a pause's
  interruptions and its `paused_turns` row in one transaction (`postgres.py`). The loop marks a call
  started once it holds its slot and finished when it ends, both as owned writes (`loop.py`,
  `_run_one`). The row is deleted in the transaction that appends the turn's TOOL message
  (`_insert_message`). Only a leased top-level run without a caller's `budget_lease` writes one
  (`api.py`, `_paused_turns`).
- **`Runner.resume` (FR-197).**
  - **Refusals:** in-memory store, `live lease` (this Runner still drives it), unknown, ended,
    child, plan, budget_lease, not paused, live lease, mismatch. All are raised before the claim, the
    first write.
  - **The claim:** one transaction locks the row, then takes it only if it is still running, its
    lease has lapsed and its `paused_turns` row exists, together with its running descendants
    (`PostgresRunStore.claim`).
  - **Settling:** `settle_resumed` ends the orphans `cancelled` (their pending interruptions decided
    `cancel`), decides the run's pending input requests `cancel`, and returns every input request's
    call id since the turn paused.
  - **The rebuild (`_rebuilt`):** usage and cost from the run's own `ModelCalled` and
    `WorkspaceCommandEnded` events, the budget from those of the run and its descendants, the turn
    number, the delegation task count from the children's rows, the paused turn, and the decisions
    already announced.
  - **The resumed task:** emits `RunResumed`, reattaches the workspace, then continues the paused turn
    (`loop.py`, `_continue_paused`): finished results kept, prepared calls re-resolved without hooks
    (`executor.resumed`, with the MCP `tool_hash` re-check), started calls `OutcomeUnknown` unless
    idempotent and never asked for input, decisions awaited, calls run in issue order.
  - **The resumed handle's stream** starts at `RunResumed` (`RunHandle._resumed`).
- **Unknown outcomes (FR-198).** `ToolSpec.idempotent` defaults to False; the SDK's readers declare
  True. New tool errors `OutcomeUnknown` and `WorkspaceLost`, and a `ToolOutcomeUnknown` event.
- **The workspace on resume (FR-199).**
  - **Reaping and the closing sweep** skip a workspace whose run is `running` with a `paused_turns`
    row, or with a live lease whose holder's process is not provably dead (`is_dead` on the lease
    owner's `host:pid:start`), as the store reads it (`resumable_runs`), failing closed. A killed
    Runner's unlapsed lease spares nothing: FR-151 reaps its workspace as before.
  - **Reattach:** `RunWorkspace.reattach` finds the workspace by its label, takes a slot within
    `SETUP_SECONDS`, and restarts egress through the new provider operation `start_egress`. On Docker
    that first removes the containers and network a dead process left.
  - **Lost:** prepared workspace calls fail `WorkspaceLost` (a started non-idempotent one is
    `OutcomeUnknown`), and an undecided approval among them is decided `cancel`. The model is told in
    an SDK-written user message (`loop.WORKSPACE_LOST`), and the next command gets a fresh workspace.
- **Planned stops (FR-193).**
  - **Detaching:** `aclose()` detaches each run whose control is paused, owned and not terminal
    (`RunControl.detach`, which refuses a run already asked to stop). It releases the run from the
    renewer at once, waits up to 30 s for its task, and spares its workspaces and snapshots
    (`WorkspaceManager.spare`, `stop_egress` for egress).
  - **Writing nothing:** a detached run's every write through `RunControl.store` raises, and so do
    its MCP writes (`mcp._as_run`). Its result raises `RunDetached`.
  - **A run that lost its lease** frees its slot and forgets its space without removal, so its old
    Runner never removes a workspace another Runner adopted.
- **Example 47 (FR-200)** with `--offline`, `--postgres` and `--postgres --docker`, and its tests in
  the gate file.

### How the author checked it

- **The gate file:** 85 tests, each written to fail without its subject.
- **Mutation:** three rounds, 44 mutants in all, and two more on the gate-run repair (46),
  every one killed in the end (appendix). Six
  survivors in round 1 and three in round 2 each led to a test that reaches its state; each was then
  rerun and killed.
- **Example 47:** passes in all three modes. Docker leaves 0 containers, volumes and networks.
- **The older suites:** the first gate run, after the pre-review repairs, failed six tests in the
  regression gate (three ledger rows below, "found by the first gate run"). After the repairs, every
  test file touching reaping, MCP bounds or example 36 was rerun and passed, Docker included, before
  the gates were run again.
- **The gates** (`genesis gate`, all on source hash `c1072ea561ac…`, after a first run whose six regression failures are in the ledger and whose Docker gate hit the old 2-hour limit at 96%): unit 80 passed, 5 deselected (1 min 16 s); regression 4,103 passed, 223 deselected (55 min); docker 223 passed (2 h 5 min). Check the KICKOFF.md gates line yourself.

## The pre-review and its repairs

Two independent read-only pre-reviews (Fable 5.2, Sonnet 5.5) attacked ten areas. The author checked
every finding against the code and repaired it in M57. **Ledger, with the test that now holds each:**

| Finding | Severity | Repair | Test |
|---|---|---|---|
| F6-1 / Sonnet F1: a killed process's Docker egress workspace is never reattached (stale proxy and network) | blocking | `DockerProvider.start_egress` removes the dead process's containers and network first | `test_on_docker_a_killed_processs_egress_workspace_is_taken_back_with_a_fresh_proxy` |
| Sonnet F2: a taken-over run keeps its slot and space; its Runner's `aclose()` removes the adopter's workspace | blocking | `_drive`'s finally spares a lease-lost run's space without removal; the closing sweep skips a workspace whose run another Runner drives (`resumable_runs`) but still retries this Runner's own | `test_a_taken_over_runners_aclose_leaves_the_adopters_workspace`, `test_an_orphans_workspace_is_removed_by_its_old_runners_aclose`, `test_aclose_still_retries_its_own_live_runs_workspace_whose_removal_failed` |
| F2-1 / Sonnet F4: `aclose()` turns a cancel under way into a detach | blocking | `RunControl.detach` refuses a run already asked to stop | `test_a_cancel_under_way_is_not_turned_into_a_detach_by_aclose` |
| F2-2: a detach after the TOOL message removed the row strands the run | should-fix | the paused flag is cleared before the TOOL write | `test_aclose_while_the_turns_tool_message_is_written_does_not_detach` |
| F2-3: a detached run that ends late keeps its lease renewed | should-fix | released from the renewer at the detach | `test_a_detached_run_leaves_the_renewer_at_once_though_it_ends_late` |
| F4-1: a resume emits `ApprovalDecided` twice | should-fix | decisions already on the stream (`announced_decisions`) are not announced again | `test_a_resume_announces_only_the_decisions_not_already_on_the_stream` |
| F4-2: a started command in a lost workspace is called "did not run" | should-fix | it is `OutcomeUnknown` with its event | `test_a_started_command_in_a_lost_workspace_is_outcome_unknown` |
| F3-1 / Sonnet N5: the claim takes a run whose paused turn is gone, then `TypeError` | should-fix | the claim requires the `paused_turns` row | `test_the_claim_takes_no_run_without_a_paused_turn` |
| F5-1 / Sonnet N6: reattach waits for a slot for ever, before `RunResumed` | should-fix | bounded by `SETUP_SECONDS`, after `RunResumed` | `test_a_reattach_waits_for_a_slot_no_longer_than_setup` |
| Sonnet F3: `aclose()` straight after `resume()` fails the run | should-fix | `resume()` marks the control paused and owned and registers it live before its task | `test_a_run_closed_straight_after_its_resume_is_detached_and_resumable_again` |
| Sonnet F5: a detached egress workspace's recorder waits for ever | should-fix | `spare` ends it | `test_a_detached_egress_workspace_stops_its_proxy_and_recorder_then_reattaches_with_it` |
| F10 / Sonnet item 10: untested requirements | should-fix | tests added: the remaining eight manifest fields, the `tool_hash` re-check, the loop shut down without `aclose()`, `external_tool_input`, the resumed span, the owned finished mark, reattach's failing `start_egress`, reaping failing closed, a plain child's row | the tests named for each |
| F1-1 / Sonnet N1: MCP input-request writes bypass the detach | note | `mcp._as_run` raises `RunLeaseLost` for a detached run | `test_a_detached_runs_mcp_writes_are_refused` |
| F3-2 / Sonnet N4: a second resume re-runs an idempotent call that asked for input | note | `settle_resumed` returns every input request since the pause | `test_a_pending_input_request_...[additional_user_input-True]` |
| F3-3: resuming a run this Runner still drives | note | refused `live lease` | `test_a_runner_does_not_resume_a_run_it_still_drives` |
| F4-3: an approval whose call fails re-resolution is left pending | note | decided `cancel` | `test_a_changed_tool_hash_blocks_its_call_and_its_pending_approval_is_decided_cancel` |
| Sonnet N3: `detach` sets the flag before `lose` re-checks | note | the flag is cleared when `lose` did not take | (a cross-thread race; by reading) |
| Item 8: vacuous tests (the memory row test, the killed-command test, the in-process paused test) | note | each now asserts its subject: the paused flag, the kill, the flag after the TOOL message (moved to the model call) | the tests named |
| **Found by the author while writing these tests:** a resumed handle's `events()` never yielded (it started at sequence 1), so a resumed run had no telemetry span | — | `RunHandle._resumed` starts the stream at its first event | `test_a_resumed_run_opens_a_new_invoke_agent_span` |
| **Found by the author:** the Sonnet F2 repair first left an ended orphan's Docker volume behind (example 47 on Docker) | — | the sweep rule above; the leaked volume, the author's own, removed | `test_an_orphans_workspace_is_removed_by_its_old_runners_aclose` |
| **Found by the first gate run:** reaping spared a killed Runner's workspace while its lease was unlapsed (example 36's "a Runner killed mid-command left nothing" failed on postgres, offline and on Docker) | blocking | `resumable_runs` spares a live lease only when its holder's process is not provably dead; a paused run is spared whatever its holder | `test_reaping_takes_the_workspace_of_a_run_whose_live_lease_a_gone_process_holds`, `test_reaping_spares_a_paused_runs_workspace_while_a_gone_process_still_holds_its_lease` (each killed its mutant), and example 36's own tests |
| **Found by the first gate run:** the MCP module's bounds and loop tests refused the new `RunLeaseLost` raise and its function-local import in `_as_run` | — | the import moved to the module's existing `from ..errors import` line; `RunLeaseLost` listed among calls that wait on nothing (an exception constructed) | `test_every_wait_in_the_mcp_module_names_its_bound`, `test_every_loop_in_the_mcp_module_names_what_it_iterates` |
| **Found by the first gate run, not M57's:** `test_each_kind_of_result_reaches_the_model_untrusted[modern-*]` fails at HEAD too (M56's code, in a worktree, 2 of 2): the modern fixture's `fail` takes 0.6 to 0.9 s on this host (the server renders a rich traceback), and its `call_timeout` was 1 s | — | `call_timeout=3`, still under `slow`'s 5 s, which the test needs to time out | the test itself |

### Edits to approved tests (NFR-55's M57 entries, and nothing else)

- `tests/conftest.py`: `_TRACKED` gains `("paused_turns", "run_id")`.
- `tests/test_general_preset.py`: the last migration is `0031_paused_turns.sql`.
- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `47_durable_pauses.py`.
- `tests/test_run_leases.py`: the spy helper `_spy_owned_writes` also wraps `append_pause`, counting
  each interruption it writes as an `interruption` write carrying its owner. The helper is shared by
  `test_the_runs_own_approval_writes_each_carry_its_owner` (the one NFR-55 names) and
  `test_the_mcp_unsupported_and_cancel_writes_each_carry_the_runs_owner`. The second never pauses
  through `append_pause`, and its assertions are unchanged.
- `tests/test_mcp_client.py`, from the first gate run (ledger): `RunLeaseLost` added to the bounds
  test's `waits_on_nothing`, and the untrusted-results test's `call_timeout` raised from 1 to 3.
- `scripts/36_sandbox_contention.py` (an example, not a test): on the fake provider its in-process
  stand-in for a killed Runner now also holds its run's lease as the gone process, as its workspace
  label already did. Without it the stand-in is a live Runner driving its run, which FR-199 spares.

`git diff HEAD -- tests/ scripts/36_sandbox_contention.py` shows exactly these.

## Attack these first

1. **Writes after a detach.** Is there any write for a detached run that does not go through
   `RunControl.store` or `mcp._as_run`? Trace events, messages, decisions, rows, workspace and command
   records, snapshots, a child's events on its parent's stream, and the renewer.
2. **The detach decision.** It reads `control.paused`, `owner`, `terminal` and `requested`. Find an
   interleaving, on one loop or across threads, that detaches a run that will not be resumable, or
   that cancels or fails one that should have been detached. The declared windows are below.
3. **Two processes on one run.** A resume against the old owner still alive with a lapsed lease
   (suspended, not dead), two resumes at once, and a resume against a detached run whose task has not
   yet ended. Can both act? Can a claim strand a run?
4. **The continued turn.** Positions, decisions awaited and announced once, started calls, input
   requests, the `tool_hash` re-check, hooks never re-run, the TOOL message's contents, and the row's
   removal.
5. **FR-199 across Runners and processes.** Reaping, the closing sweep's new rule (it now keeps a
   workspace whose run another Runner drives), reattach on FakeProvider and on Docker, a lost
   workspace, and the slot accounting of all of them. A workspace must never be removed while a live
   run uses it, nor left forever once its run has ended.
6. **Docker resources:** after detach, reattach, a failed `start_egress`, a killed process, and
   `aclose()`.
7. **Spend and usage** against DECISION-23552895, and the delegation task count.
8. **Vacuous tests** in `tests/test_durable_resume.py`. Name the test and the line you would delete
   to show one.
9. **NFR-55:** any edit to a pre-existing test beyond those above. Judge too whether the
   `test_mcp_client.py` and example 36 edits are the right repairs or hide a defect.
10. **Anything FR-193, FR-196 to FR-200 or AC-115 requires** that is not built or not tested.

## Declared limitations: known, recorded, NOT findings

- **A pause not yet flagged.** Between the commit of `append_pause` and the loop setting
  `control.paused`, an `aclose()` does not detach the run. It is then treated as any non-paused run
  is (FR-191): it keeps running, and its workspace is removed by the close, as before M57. The window
  is one store call's return.
- **Orphans** end `cancelled` on their rows with their decisions written, but get no terminal event
  on their own streams (FR-197: "Their workspaces are reaped by the owner rule").
- **A failed run keeps its `paused_turns` row.** Only a TOOL message removes it. It is harmless: such
  a run is refused `ended`.
- **`tools_sent`** is compared on names without `__` (MCP tools are compared through `mcp_servers` and
  `tool_hash`), so a non-MCP tool spelled with `__` is skipped.
- **A transient listing failure at reattach reads as lost** (`list_owned` raising): the model is told
  and a fresh workspace follows.
- **A reattach that finds every slot held for `SETUP_SECONDS`** fails the resumed run
  (`WorkspaceUnavailable`), as a creation that cannot get a slot fails its call.
- **On Docker a reattached workspace's size** counts its volume's root, a few KiB, since the empty
  volume's baseline is not recorded. A failed `start_egress` leaves the provider's in-memory entry.
- **The delegation task count** is the child rows; a spawn admitted but failed before its row was
  written is not counted.
- **A resumed run's `invoke_agent` span** has no agent id or model attributes: they ride on
  `RunStarted`, which a resumed stream does not repeat. FR-197 asks only that a new span opens.
- **`executor.resumed`** issues the recorded post-hook call, so a resumed call's `ToolCalled` shows the
  hooked arguments.
- **A detached run on another thread's loop** is waited for by polling, up to 30 s.
- **SPEC-declared:** a detached run is listed `owner_live` until its lease lapses; the compactor's
  counters restart on resume; `RunConfig.context_policy` is not compared; a resume on another host
  finds no workspace; `idempotent` is not in `schema_hash`.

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
  control approve . M57-durable-resume --gate independent-review \
  --human '<your name>' --reason '<what you verified, and any caveat>'

# fail
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs \
  control reject . M57-durable-resume --human '<your name>' --reason '<the defect>'
```

Then report what you checked, what you ran, the result for each attack item (and each ledger row),
and your verdict. Do not commit or publish anything.

## Appendix: the author's mutants

- detach takes a cancel
- flag after the TOOL write
- renewer kept at detach
- decisions announced twice
- started call lost
- claim without a row
- blocked approval left
- own run resumed
- resumed not paused
- resumed not live
- lost run keeps its space
- recorder left waiting
- earlier input request forgotten
- resumed stream from 1
- detached MCP writes
- unbounded slot wait
- detached store writes
- aclose detaches none
- spare not called
- spared snapshot removed
- sweep removes spared
- reap takes paused workspace
- reap takes paused snapshot
- reattach never
- lost calls run
- model not told
- input requests left
- orphans left
- asked call reruns
- child writes on parent
- task count lost
- no wait for detached
- child usage as own
- budget skips children
- no RunDetached
- paused not spared
- live lease not spared
- adopted not in spaces
- detach while not paused
- taken-over space spared
- driven run's workspace swept
- own failed removal not retried
- stale proxy kept (Docker, -m docker)
- G1 a gone process's live lease spares its run
- G2 a paused run spared only while its holder lives

Round 1's `paused never cleared` no longer applies, since the line moved: round 2's `flag after the TOOL write` replaces it.
