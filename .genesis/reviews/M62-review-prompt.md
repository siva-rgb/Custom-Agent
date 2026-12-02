You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M62, round 1. Use a fresh session: Fable 5.2.** M62 was implemented by Opus 5.5 (example 51
was drafted by an Opus 5.5 subagent and finished by the author). Its pre-review was one round by
Sonnet 5.5 (runtime probes and mutants, no repository edits). If your session holds any memory of an
M62 review or pre-review, say so and ask for a fresh one.

M62 opens Phase 6 increment 3 (replay). It adds the read-only rebuild of a stored run from Postgres
(`Runner.reconstruct`), its check against the stored state (`RunRecord.check()`), and example 51.
Nothing is re-run yet (M64), and nothing new is recorded yet (M63): M62 reads only what M59 to M61
already store, so FR-208's "Before M63" paths are the ones in force.

**What you are judging** is whether M62 builds FR-208, FR-209 (as amended, below) and FR-210 as
approved, whether AC-120 holds, whether NFR-66 and NFR-67 hold for `reconstruct` and `check`, and
whether every older test passes with only the edits listed below.

**The owner's rules.**
- Every issue is fixed in the milestone that found it; nothing carries to the next.
- The review stopping rule (DECISION-c697f36c): a round that approves with nothing blocking is the
  last, and its findings are fixed without another round.

So report everything you find, and say clearly which findings you would block on.

The requirements are quoted below **verbatim from SPEC.md as it stands**, copied by a script. Check
each quote against SPEC.md yourself; where this brief and SPEC.md differ, SPEC.md wins and the
difference is a finding. **SPEC.md changed once during M62**, with the owner's approval
(DECISION-f2316cd8): FR-209's keys clause gained the exemption for an orchestrator's acceptance-check
`ToolCalled` (id `criterion-...`). The whole increment-3 section is otherwise as approved this
milestone (`git diff HEAD -- SPEC.md` shows the section added, plus that amendment). The spec is
re-approved after M62 closes (requeue first).

## The requirements, verbatim

- FR-208: **The rebuild** (P6-D31, P6-D34). `await Runner.reconstruct(run_id, tenant_id, project_id)` returns a `RunRecord`, read in one `REPEATABLE READ, READ ONLY` transaction, so a run still being written is read as one snapshot; it writes nothing. On the in-memory store it raises `RunNotReplayable('in-memory store')`, a new `AgentSDKError` FR-212 also raises; a run of another tenancy, or none, raises `RunNotFound`, a new `AgentSDKError`, naming no other tenancy's run. `PostgresTrace.reconstruct` keeps its contract.
  - **`RunRecord`** holds the run's row (status, owner, lease, usage, `cost_usd`, `parent_run_id`), its manifest, its task, its child run ids, its plan versions and node states if it has a plan, its `turns` in order, and the counted `skips` of anything it could not place.
  - **Turns.** Events are ordered by their own `sequence_no` and messages by theirs. Each `ModelCalled` opens a turn, which holds every event up to the next one; events before the first `ModelCalled` are held on the record itself.
    - **From M63,** a `ModelCalled` is joined to its `model_answers` row by `event_seq`, and its assistant message is the one that row's `message_seq` names (FR-211); a `ModelCalled` with no row was written before M63.
    - **Before M63,** assistant messages and `ModelCalled` events whose `purpose` is not compaction are paired in order; where there are more events than messages, an event directly followed by a `RunResumed` or by the terminal event, whose tool-call names do not match the next message's, has no message, and any other mismatch is a skip. A `ModelCalled` with no message (a HALT, a hook that raised, a crash at point (c) of a run written before M59) is a turn with no message. An assistant message with no `ModelCalled` (a crash after the message under a sink that cannot join its transaction) is a turn with no event, as FR-204 reads it. A pairing that cannot be decided is counted as a skip.
    - **A compaction:** its `ModelCalled` is a marked turn of its own; its summary is the USER message written in the transaction of its `ContextCompacted`, which names the artifact of what it replaced; a compaction `ModelCalled` with no `ContextCompacted` before the next `ModelCalled` has no summary.
    - **A tool call's events:** a `ToolCalled` or `WorkspaceCommandEnded` is matched to its call by `tool_call_id` within its turn, then by order, never by the key it carries, so the key rule (FR-209) has an independent witness.
    - **An interruption** belongs to the turn whose call its `message_seq` and `position` name (FR-211); before M63, to the turn whose `ApprovalRequested` or `ApprovalDecided` names it, else by `tool_call_id` within its run's turns, counted as a skip when ambiguous. An input-request interruption (FR-133) is placed by `tool_call_id` within its run's turns; it carries no `message_seq` or `position`, declared. Interruptions are selected by their own `run_id`, never `top_run_id`, and a child's approval events written to its parent's stream (FR-120) are skipped in the parent's turns, counted.
    - **USER messages the SDK wrote** (a re-ask, a summary, a lost-workspace notice) belong to the turn after which they were written. A stored `RunResumed` is placed by its sequence number.
  - **A `Turn`** holds its `ModelCalled`, its assistant message, each tool call of it with its result, its `ToolCalled` events and its key (FR-203), each interruption of the turn with its decision, and the workspace commands it ran. A turn left open at a crash or a lost lease carries its turn record (FR-202).

- FR-209: **The check** (P6-D31). `RunRecord.check()` returns a `CheckReport`: a list of `Discrepancy` (subject, expected, found), empty when the rebuild agrees with the stored state, and, per rule, how many subjects it examined and how many it exempted, so an empty list is never vacuous. It reads nothing more. A discrepancy is reported, never raised or repaired. Every exemption below is declared and counted. The rules:
  - **results:** every call of an assistant message with tool calls has exactly one result, in issue order, and no result exists for a call not issued. Exempt: a turn still open (its turn record names it), a `running` run, the last assistant message of a run that ended `cancelled` or `failed`, and a message whose `ModelCalled` stop reason is unfinished, since a hook may have changed it and the changed one is not stored;
  - **usage and cost:** for an ended run, the usage columns equal the sum of its own `ModelCalled` usage, and a non-null `cost_usd` equals the sum of its `ModelCalled` and `WorkspaceCommandEnded` costs, none of them null. A command's null cost counts as zero, as FR-197's rebuild counts it; a null `ModelCalled` cost makes the sum unknown and the run exempt. A null `cost_usd` is never a discrepancy (NFR-11). Exempt: a `running` run; a child ended `cancelled` by its parent's claim (FR-197's orphans), whose row holds no usage; a run that failed in its `after_model` hook, whose `ModelCalled` write may have been swallowed. A run failed by a store failure in a `ModelCalled` write is reported;
  - **the end:** an ended run's status matches its terminal event, and no event follows that event (FR-50). Exempt: a child ended `cancelled` by its parent's claim, which has no terminal event; a run finished from its stored terminal event (FR-204), whose row is written from it; a `running` row with a stored terminal event, which `resume` will finish. A missing best-effort `RunFailed` or `RunCancelled` is reported;
  - **approvals** (interruptions of kind `tool_approval` only; input requests are counted exempt): an interruption's call has an `approve` if it has a result that ran: whether a call ran is judged by its stored `stage` from M63 (`ran` needs an `approve`; `approval` is a refusal), and before M63 by its `ToolCalled`, a non-null `started_at` meaning it ran; with no `ToolCalled` stored, a result whose source is `urn:agentsdk:decision:` or a `urn:agentsdk:tool-error:` of type `ToolApprovalCheckFailed` or `WorkspaceLost` marks a call that did not run; one of type `ToolCancelled` or `OutcomeUnknown`, which may have run, and any other, is counted unjudged; a `reject`, from any source, gives a result whose stage is not `ran`. A pending interruption belongs to a `running` run; one of a run ended by a cancel whose best-effort decision failed is reported;
  - **keys:** every `ToolCalled` of a call matched by `tool_call_id` (FR-208) carries the key recomputed from its message's `sequence_no` and its position (FR-203); no two calls' events carry the same key; every `ToolCalled` matches exactly one call, except an orchestrator's acceptance-criterion `ToolCalled` (id `criterion-...`, FR-75's `tool_succeeds`), which no model call issued and which is counted exempt, declared (owner, M62);
  - **turns:** `ModelCalled` turns, compaction excluded, rise by one;
  - **setup:** the manifest is present and the first message is a USER message, the run's task. Edited task text is not detected, since nothing else stores it, declared.

  Records written before a field existed (a run before M59 has no keys, before M63 no answers) are checked only for what they hold, each such skip counted.

- FR-210: **Example 51** (`scripts/51_reconstruct.py`), its `--offline` mode as example 46's, and on Postgres. It builds runs of each kind the store can hold — a plain run, a run with tool turns and a parallel batch, a paused and decided approval, a call refused at each of steps 1 to 3, a compaction, a delegating run and its child, a child cancelled as an orphan by its parent's recovery, a plan run, an MCP run, an MCP run whose server asks for input, answered once and cancelled once, a cancelled run, a `max_tokens` end, a budget-stopped run, a run recovered after a kill (example 49's crash points), an abandoned run, a run finished from its stored terminal event, a run still running — rebuilds each and checks it, expecting no discrepancy and every rule's examined count above zero over the set. It then alters one stored fact at a time, in place, on purpose-built runs deleted afterwards by their recorded ids — a result removed, a result out of order, a usage column changed, a cost changed, the terminal event removed, an event after it, a decision removed from a call that ran, a duplicate key, a turn number skipped, the manifest removed, the task moved — and expects the discrepancy that names it. It shows the snapshot: between two of the rebuild's reads, a barrier lets a second connection commit a message to the run; the barrier fires exactly once, the first rebuild does not see the message, and a fresh rebuild does. It asks for another tenancy's run and expects `RunNotFound` naming nothing of it. It counts every table's rows before and after each rebuild and expects them unchanged.

- NFR-66: A rebuild and a re-run never write and never act. `reconstruct` and `check` read only, in a read-only transaction; `replay` writes to no store, exports no telemetry, and calls no model, tool, MCP server, workspace provider or child run. Each is shown by stand-ins that count their uses, zero after every re-run, with a control run that makes each count rise, and by every table's row count unchanged.

- NFR-67: Replay never crosses tenancy (NFR-58). `reconstruct` and `replay` are each confined to the caller's tenant and project, and a refusal never names another tenancy's run.

- AC-120: FR-208 to FR-210, on Postgres: example 51 rebuilds every kind of run it builds with no discrepancy and every rule examining at least one subject, each altered fact is reported by the discrepancy that names it, a rebuild writes nothing and does not see a write committed after its snapshot, and a run of another tenancy raises `RunNotFound` naming nothing of it.

Read P6-D30 to P6-D40 (SPEC.md's Phase 6 decision table) and the increment-3 section's opening
(`### Phase 6, increment 3: replay (M62 to M67)`) as well. NFR-65 lists the edits approved tests may
receive in increment 3; for M62 only `EXPECTED_EXAMPLES` (example 51) applies.

## The records

All are in `.genesis/project.json`; read each in full there.

- **DECISION-f2316cd8 (owner, M62):** FR-209 amended. A plan run's orchestrator runs its
  `tool_succeeds` acceptance checks as real tools on the run's own event stream (`orchestrator.py`,
  call id `criterion-<uuid>`); no model call issued them. Such a `ToolCalled` is matched to no call
  and counted exempt (skip `criterion ToolCalled`); any other unmatched `ToolCalled` is reported.
- **DECISION-a8df99f2, DECISION-b6dbf984 (owner):** increment 3's design and split.
- **DECISION-d560656e (owner):** proof before gates; gates run once, at the end.
- **DECISION-c697f36c:** the review stopping rule (above).
- **DECISION-a7d6a1f5:** no vacuous check; a check that was never exercised fails.
- **KNOWLEDGE-1afcf6b2:** each check's witness is independent of the property it checks.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `ac52886` (M61 approved). M62 is uncommitted. The gates ran on source hash
`acd5ba39d3818747cbce1ae7a755869512d90c2fdbb43d8dbe2c6b32ea5e944e` and passed: unit
(`tests/test_reconstruct.py`), regression (full suite), docker.

- **New, untracked:**
  - `agentsdk/replay.py` (452 lines): `Discrepancy`, `CheckReport`, `ToolCallRecord`, `Turn`,
    `RunRecord`, `build(raw)` (turn assembly) and the seven rules;
  - `scripts/51_reconstruct.py` (683 lines): example 51, `--offline` and `--postgres`;
  - `tests/test_reconstruct.py` (423 lines): the unit gate, 25 tests (example 51 offline and on
    Postgres, its check count pinned; rule-branch tests on synthetic stored rows; the read-only
    witness).
- **Changed SDK files** (`git diff HEAD -- agentsdk/`): `agentsdk/postgres.py` (`run_record`, the one
  read-only snapshot), `agentsdk/api.py` (`Runner.reconstruct`), `agentsdk/errors.py` (`RunNotFound`,
  `RunNotReplayable`), `agentsdk/__init__.py` (exports). **No new dependency, no migration.**
- **Changed test files:** `tests/test_distribution.py` (`EXPECTED_EXAMPLES` gains
  `51_reconstruct.py`).

```bash
PATH="$PWD/.venv/Scripts:$PATH" node ~/Desktop/genesis-kit/tools/genesis.mjs <command> .
```

The PATH prefix is required. **Never pass an unrecognised flag to a genesis command:** `--help`,
`--check` and `--dry-run` are all swallowed as arguments and the command runs. **Do not record
anything with genesis.**

- **Configuration:** DATABASE_URL is in `.env`.
  - **Never print credentials or a connection string, and never read `.env` or `secret.json`.**
  - On a database error print the exception type only.
  - M62 makes no gateway call; example 51's model is scripted.
- **Host:** Windows 11 Home, Python 3.11, 16 CPUs.
  - **This laptop sleeps when idle.** Run anything longer than a few minutes under a wrapper that
    holds `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`, after
    checking `(Get-CimInstance Win32_Battery).BatteryStatus` is 2 (mains). Keep each foreground
    command under 590 s rather than backgrounding and waiting.
  - **`.venv\Scripts\python.exe` is a launcher** that starts the real interpreter as a child. Check
    that no python is left after you run anything (look for both `python.exe` and `python3.11.exe`,
    and read the command line before you stop one: `ipykernel_launcher` processes are the owner's
    Jupyter kernels, leave them alone).
- **PostgreSQL `now()` is the transaction's start time.**
- **Docker Desktop is running.** M62 needs no Docker. Never pull, build, prune, stop or restart
  anything; the owner's containers stay.
- **Mutants:** a mutant whose edit silently never applies looks exactly like a surviving one. Assert
  the file changed before you run its test, and restore it byte for byte, verified by SHA-256. Run
  mutants with `python -B`, each in its own file (stale `.pyc` can load a same-sized mutant written
  within the same second). A monkeypatch can silently never fire: count its hits. A survivor may mean
  the code is redundant, or that the test never reaches the state it guards: show which.
- **Rows:** use tenants of your own (for example `SYN-m62r1-...`) and remove every row you write by
  their exact ids. A row left in a table `tests/conftest.py` tracks fails the next test session
  (AC-44). Example 51 removes its own tenancies (`SYN-ex51-*`) when it ends.

**Running tests**
- **One test session at a time:** the suite refuses a second one (AC-44). Check first that no other
  python or node process of yours is running.
- Run with `-p no:cacheprovider`.
- **Do not kill a test session mid-run;** a killed session leaves rows that fail the next.
- **Durations:** example 51 takes about 100 s on Postgres; `tests/test_reconstruct.py` with
  `-k "not example"` about 10 s. The full suite takes about 2 h: do not run it, and do not rerun the
  gates; their evidence is current.
- **A watchdog dump is not a failure:** `tests/conftest.py` prints the asyncio tasks of any test
  still running after 300 s.

## Task under review

### The rebuild (`agentsdk/postgres.py` `run_record`, `Runner.reconstruct`)

- One `with conn.transaction():` whose first statement is
  `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`, then every read: the run row (usage
  columns, cost), the manifest, messages, events, interruptions with their decisions, workspace
  commands, the turn record (`paused_turns`), child run ids, plan versions and node states. Every
  query is scoped by tenant and project. Returns a dict, or None for an unknown run in the tenancy (a
  non-UUID id returns None before a connection is taken).
- `Runner.reconstruct` raises `RunNotReplayable("in-memory store")` when the Runner is not on
  Postgres, runs `run_record` in a thread, raises `RunNotFound` on None, and returns `build(raw)`.

### Turn assembly (`replay.build`), the pre-M63 rules

- Each `ModelCalled` opens a turn; events before the first form the preamble.
- Pairing walks events in order. Where events outnumber the remaining assistant messages, a turn
  followed directly by a `RunResumed` or a terminal event gets no message (checked first); otherwise a
  turn whose `ModelCalled.tool_calls` names differ from the message's is paired by order with skip
  `pairing` counted (a hook rewrote the calls).
- A compaction's summary (USER, by its prefix) joins the compaction turn that has its
  `ContextCompacted`. TOOL and USER messages belong to the turn of the assistant message before them.
- A turn's turn record is set when its message's `sequence_no` equals the `paused_turns` row's.
- `ToolCalled` and `WorkspaceCommandEnded` match calls by `tool_call_id` within the turn. An unmatched
  `ToolCalled` goes to `turn.unmatched` (reported by keys), except `criterion-` ids (skip counted). A
  `ToolCalled` in a turn with no message is unmatched. An unmatched command is a skip.
- A child's approval events written to its parent's stream (FR-120) name interruptions not the
  run's: skip `child approval event`. An interruption attaches in-turn when that turn's approval
  events name it; otherwise to the one call in the run with its `tool_call_id`; else skip
  `interruption`.

### The rules (`RunRecord.check()`)

`results`, `usage`, `cost`, `end`, `approvals`, `keys`, `turns`, `setup`; every skip in assembly is
reported as `exempted["skip:<name>"]`. Read each rule against FR-209's clause; the exemptions are in
the code's own comments.

### Example 51

18 run kinds (FR-210's list), 11 alterations each on a purpose-built run, the snapshot barrier, two
`RunNotFound` probes and a row count around every rebuild: 52 checks, pinned by
`tests/test_reconstruct.py`. Reuses examples 49 and 17's setups.

### How the author checked it

- Example 51 offline and on Postgres; `tests/test_reconstruct.py` 25 passed.
- The pre-review's 12 surviving mutants, its `READ ONLY` mutant, and 4 mutants of the author's
  repairs (R1 to R4), run by a harness against `tests/test_reconstruct.py -k "not example"`: all 17
  killed (the harness is `m62spec\mutants.py` under the author's scratchpad,
  `C:\Users\<user>\AppData\Local\Temp\claude\1d014fb02faf8f0d\aa0bcf6f-a0bf-465c-a5ac-45c9b0c98a52\scratchpad`;
  read it, rerun it if you wish: it restores each file by SHA-256).
- The non-Docker tests of the test files touching the changed modules: 839 passed; the one failure
  before that (the plan run's `criterion-` events) led to the FR-209 amendment.
- Then the three gates, once, on the hash above.

## The pre-review and its repairs

The pre-review's findings. A missing or false row is itself a finding.

| # | What it was | Disposition |
|---|---|---|
| 1 (nearly blocking) | Example 51 exercised few rule branches: 12 of 16 mutants survived it (M2 command costs, M3 end status, M4 reject-ran, M5 pending, M6 hook-failure exemption, M7 null model cost, M8 null command cost, M10 carried key, M12 last-message exemption, M13 unfinished stop, M14 orphan usage, M15 result source) | Fixed in the unit gate, not the example: `tests/test_reconstruct.py` gains a test per branch on synthetic stored rows (a clean control first), each killing its mutant. Example 51's kinds and alterations are FR-210's list, unchanged. Judge whether FR-210/AC-120 need more |
| 2 | Unmatched `ToolCalled` only counted, never reported; an unmatched command vanished uncounted; `ToolCalled` in a message-less turn never examined | Fixed: reported by keys (`keys: ToolCalled X matches no call`); unmatched command a counted skip; a message-less turn's `ToolCalled` is unmatched. Then DECISION-f2316cd8 (criterion ids) |
| 3 | Results: a stray result after a calls-less message not reported; the "last" exemption applied to the last calling message, not the last message | Fixed: every messaged turn checked, stray result reported; `last` is the run's last assistant message (tests `stray_result`, `only_the_last_assistant_message`) |
| 4 | Pairing: a `ModelCalled` with no message followed by `RunResumed` and a same-named call took the next message | Fixed: the no-message test runs first (test `a_call_whose_message_was_never_stored`). The author kept the event-order evidence rather than the suggested `tool_call_id` evidence. Judge it |
| 5 | An input interruption whose `tool_call_id` repeats across turns attached to the first | Fixed: placed only when exactly one call in the run has that id, else skip `interruption` |
| 6 | "Read-only transaction" had no witness; no control for the row counter | Fixed: test `the_rebuild_transaction_is_read_only_and_the_counter_sees_a_control_write` reads `SHOW transaction_read_only` inside the rebuild's own transaction through a proxy, and makes a control write the counter must see. Kills the `READ ONLY` mutant |
| 7a (nit) | `Turn` carried no turn record | Fixed: `Turn.turn_record` |
| 7b | A child's approval events not skipped | Fixed: skip `child approval event` |
| 7c | A null `cost_usd` neither examined nor exempted | Fixed: counted exempt |
| 7d | `_end` counted a running run with a terminal event as both examined and exempted | Fixed: exempt only |
| 7e | A terminal payload without `status` skipped the comparison | Fixed: the event type's status |
| 7f | `reconstruct` annotated `-> Any` | Fixed: `-> RunRecord` |
| 7g | `tests/test_reconstruct.py` cleans up by tenancy labels | Not changed: the tenancies (`SYN-m62r`, `SYN-m62o`) are the test's own, created and removed by it alone. Judge it |

Found by the author after the pre-review:

| # | What it was | Disposition |
|---|---|---|
| 8 | Example 51's plan run reported its orchestrator's `criterion-` `ToolCalled` events as unmatched (a false discrepancy on a correct run) | FR-209 amended with the owner's approval (DECISION-f2316cd8): exempt and counted; test `criterion` |
| 9 | A `max_turns_exceeded` special case in `_end` | Removed as wrong: the status comes from the terminal event |

### Edits to approved tests (NFR-65's entries for M62, and nothing else)

Check each by content (`git diff HEAD -- tests/`), never by mtime.

- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `51_reconstruct.py`.

## Attack these first

Give an explicit result for each item: "probed: ..." with what you ran, or "not probed".

1. **The snapshot and read-only claims (FR-208, NFR-66).** Is every read inside the one transaction,
   after the `SET TRANSACTION`? Can anything in `reconstruct` or `check` write, or act (a hook, a
   provider, telemetry)? Is the read-only test exact, and is example 51's barrier a real proof that
   a commit between two reads is not seen (does it fire exactly once, between two reads)?
2. **Tenancy (NFR-67).** Is every query scoped? Does any refusal or error name another tenancy's run
   (compare the messages for another tenancy's id, an unknown id, and a malformed id)?
3. **Turn assembly against FR-208's pre-M63 rules.** Construct stored rows the SDK can really write
   (a resume after a crash before the message, a compaction, a hook rewrite, a re-ask, a lost
   workspace notice, a parallel batch, a child's events in a parent's stream, an idempotent call run
   twice) and check each lands in the right turn. Where it cannot be placed, is the skip counted?
4. **Each FR-209 rule as written.** For each rule and each exemption: is it the clause's own, is
   anything exempted that the clause does not exempt, and is anything the clause requires not
   checked? Is every exemption counted, so an empty report is never vacuous?
5. **Vacuity and witnesses (DECISION-a7d6a1f5, KNOWLEDGE-1afcf6b2).** Does example 51 rebuild every
   kind FR-210 lists, with each rule's examined count above zero over the set, and is each
   alteration reported by the discrepancy that names it (not another rule's)? Rerun mutants of your
   own choosing against example 51 and the unit gate.
6. **Ledger row 1.** Is covering the surviving branches by unit tests on synthetic rows, rather than
   by example 51, enough for AC-120 and FR-210 as written? Are the synthetic rows ones the SDK can
   really store?
7. **The FR-209 amendment.** Is the `criterion-` exemption as narrow as DECISION-f2316cd8 states (a
   model call's `ToolCalled` named `criterion-...` would be exempted too: can a model issue that id)?
8. **Robustness and cleanup.** Leaked rows, connections, temp folders or processes after example 51,
   including a run that fails. Does `run_record` hold a pooled connection longer than the read?
9. **NFR-65 / older behaviour.** Do the SDK changes alter anything for a run that is never rebuilt?
10. **The test edits** above.

## Declared limitations: known, recorded, NOT findings

- Everything FR-208 and FR-209 declare: edited task text, records written before a field existed
  (checked only for what they hold, skips counted), pairing by order where a hook rewrote calls.
- DECISION-f2316cd8's exemption.
- M63 to M67's work: no `model_answers`, no re-run, no `replay`.

## Rules

- **Do not fix the code.** Report defects; the implementing session repairs them.
- **Gates are computed, never narrated.** Paste real command output for anything you assert.
- **Approve if it is sound.** A defect must be reachable and must matter. List every finding, and mark
  which you would block on.
- **Save every probe script** under a folder of your own in the system temp directory, and say where.
  Leave nothing in the repository, not even a scratch file at its root or a `__pycache__` it did not
  have.
- **Clean up** every folder, process and row you create, and say what you removed. Stop every
  process you started before you report.

## Recording your decision

Do not record anything yourself. Report your verdict (APPROVE or REJECT), with the reason in one
paragraph; the owner records it.

Then report what you checked, what you ran, the result for each attack item and each ledger row, and
your verdict. Do not commit or publish anything.
