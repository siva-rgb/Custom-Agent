You are the independent L4 reviewer for a bounded task in a Genesis-governed repository. You did
not write this code and you must not trust its author's claims about it.

**This is M62, round 3, a short round. Use a fresh session: Sonnet 5.5.** M62 was implemented by an
Opus 5.5 session. Its pre-review was one round by Sonnet 5.5; **round 1 (Fable 5.2) rejected it**
and **round 2 (Opus 5.5) rejected it** with one blocking finding (F1) and four others (F2 to F5).
Every round 1 row was confirmed true by round 2. If your session holds any memory of an M62 review,
pre-review or implementation, say so and ask for a fresh one.

**Your scope is round 2's findings and their repairs** (the "Round 2" ledger table and "Attack these
first" below). Judge whether each round 2 row is true: probe it, do not take the disposition on
trust. A missing or false row is itself a finding. The rest of the brief is context; report anything
else you happen to find too, but do not re-audit round 1's rows from scratch.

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
difference is a finding. **SPEC.md changed three times during M62**, each with the owner's approval:
- DECISION-f2316cd8 (before round 1): FR-209's keys clause gained the exemption for an
  orchestrator's acceptance-check `ToolCalled` (id `criterion-...`).
- DECISION-dcb72137 (after round 1, its N1): FR-209's usage clause. The hook-failure exemption and
  the "store failure is reported" sentence became one exemption: a `failed` run whose usage columns
  exceed its `ModelCalled` sum (a billed call with no stored event), whatever caused it; a run whose
  every billed call has its `ModelCalled`, a hook failure or a HALT included, is checked.
- DECISION-7bf321c8 (after round 2, its F3): FR-209's end clause. A run finished from its stored
  terminal event (FR-204) is no longer exempt: it is checked, since the stored rows cannot tell it
  from an abandoned run or a run of unknown cost, and that is declared (owner, M62).

The increment-3 section is otherwise as approved this milestone (`git diff HEAD -- SPEC.md` shows
the section added, plus those three amendments). The spec is re-approved after M62 closes (requeue
first).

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
  - **usage and cost:** for an ended run, the usage columns equal the sum of its own `ModelCalled` usage, and a non-null `cost_usd` equals the sum of its `ModelCalled` and `WorkspaceCommandEnded` costs, none of them null. A command's null cost counts as zero, as FR-197's rebuild counts it; a null `ModelCalled` cost makes the sum unknown and the run exempt. A null `cost_usd` is never a discrepancy (NFR-11). Exempt: a `running` run; a child ended `cancelled` by its parent's claim (FR-197's orphans), whose row holds no usage; a `failed` run whose usage columns exceed its `ModelCalled` sum, a billed call with no stored event: an `after_model` hook's failure whose lone `ModelCalled` write was swallowed, or a store failure in that write, which the stored rows cannot tell apart, declared (owner, M62). A run whose every billed call has its `ModelCalled`, a hook's failure or a HALT included, is checked;
  - **the end:** an ended run's status matches its terminal event, and no event follows that event (FR-50). Exempt: a child ended `cancelled` by its parent's claim, which has no terminal event; a `running` row with a stored terminal event, which `resume` will finish. A run finished from its stored terminal event (FR-204), whose row is written from it, is checked, since the stored rows cannot tell it from an abandoned run or a run of unknown cost, declared (owner, M62). A missing best-effort `RunFailed` or `RunCancelled` is reported;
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
- **DECISION-dcb72137 (owner, M62 round 1 N1):** FR-209's usage clause amended, as above.
- **DECISION-a8df99f2, DECISION-b6dbf984 (owner):** increment 3's design and split.
- **DECISION-d560656e (owner):** proof before gates; gates run once, at the end.
- **DECISION-c697f36c:** the review stopping rule (above).
- **DECISION-a7d6a1f5:** no vacuous check; a check that was never exercised fails.
- **KNOWLEDGE-1afcf6b2:** each check's witness is independent of the property it checks.

## Repository

`<repo>` is the folder that holds this file's repository; run everything from it. The branch is
`phase-6`; HEAD is `ac52886` (M61 approved). M62 is uncommitted. The gates ran once more after the
round 2 repairs, on source hash
`41dd713984fe9f0ee5812109e6e2627b36834298521fba111f9e14b6d0ff41e7`, and passed: unit
(`tests/test_reconstruct.py`, 46 passed), regression (full suite, 4,404 passed in 3 h 02 min),
docker (249 passed in 2 h 36 min). Read `.genesis/evidence/M62-reconstruct-*.json` yourself.

- **New, untracked:**
  - `agentsdk/replay.py` (497 lines): `Discrepancy`, `CheckReport`, `ToolCallRecord`, `Turn`,
    `RunRecord` (now with `unmatched`), `build(raw)` (turn assembly) and the rules;
  - `scripts/51_reconstruct.py` (690 lines): example 51, `--offline` and `--postgres`, 53 checks;
  - `tests/test_reconstruct.py` (715 lines): the unit gate, 46 tests (example 51 offline and on
    Postgres, its check count pinned; rule-branch tests on synthetic stored rows; the read-only
    witness).
- **Changed SDK files** (`git diff HEAD -- agentsdk/`): `agentsdk/postgres.py` (`run_record`, the one
  read-only snapshot), `agentsdk/api.py` (`Runner.reconstruct`), `agentsdk/errors.py` (`RunNotFound`,
  `RunNotReplayable`), `agentsdk/__init__.py` (exports). **No new dependency, no migration.**
- **Changed test files:** `tests/test_distribution.py` (`EXPECTED_EXAMPLES` gains
  `51_reconstruct.py`), and `tests/test_run_leases.py` (one older test hardened after a gate flake,
  owner's choice: ledger row G1 below).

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
  `-k "not example"` about 60 s. The full suite takes about 3 h: do not run it, and do not rerun the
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

### Turn assembly (`replay.build`), the pre-M63 rules, as repaired after round 1

- Each `ModelCalled` opens a turn; events before the first form the preamble.
- **Pairing (round 1 B1).** Walking the non-compaction turns in order, a turn gets no message only
  when all of these hold:
  - events outnumber the remaining assistant messages;
  - the turn is directly followed by a `RunResumed` or a terminal event (`_ends_before_message`:
    its event list is non-empty and starts with one of them; a turn followed by another
    `ModelCalled` no longer qualifies);
  - and either its tool-call names differ from the next message's, or `_ran_later`: the next
    message's call ids are absent from this turn's `ToolCalled` events and present in the next
    non-compaction turn's.

  Otherwise a same-named turn takes the message; a differently named one takes it by order with skip
  `pairing` counted (a hook rewrote the calls).
- **Round 2 F1.** When a same-named turn takes the message under the first two conditions (it could
  have been left message-less) and none of the message's call ids is among the turn's own
  `ToolCalled` events (`_ran_here`), no stored event decides whether this call or the next
  same-named one owns it: the turn still takes it, and skip `pairing` is counted.
- A compaction's summary (USER, by its prefix) joins the compaction turn that has its
  `ContextCompacted`. TOOL and USER messages belong to the turn of the assistant message before them.
- A turn's turn record is set when its message's `sequence_no` equals the `paused_turns` row's.
- **Unmatched `ToolCalled` (round 1 N3, N4, N5-E).** Collected run-wide into `RunRecord.unmatched`
  (`Turn.unmatched` is gone): those in the preamble, those in message-less turns, and those matching
  no call of their turn. A `criterion-` id becomes skip `criterion ToolCalled` only when the run has a
  plan (`raw["plans"]` non-empty); every other one is reported by keys. An unmatched
  `WorkspaceCommandEnded` is skip `unmatched command`.
- **Approval placement (round 1 B2).** The approval events' payload key is `"interruption"`, as
  `loop.py` writes it (`_requested`, `_decided`). A named id that is not one of the run's own
  interruptions is skip `child approval event`. An interruption attaches in-turn when that turn's
  approval events name it; otherwise to the one call in the run with its `tool_call_id`; else skip
  `interruption`.

### The rules (`RunRecord.check()`)

`results`, `usage`, `cost`, `end`, `approvals`, `keys`, `turns`, `setup`; every skip in assembly is
reported as `exempted["skip:<name>"]`. Read each rule against FR-209's clause; the exemptions are in
the code's own comments. Round 1's repairs in the rules:

- **results (N2):** an orphan child is no longer exempt as a whole; only the clause's own exemptions
  apply.
- **usage (N1, DECISION-dcb72137):** a `running` run or an orphan is exempt. A `failed` run is exempt
  when its last non-compaction turn has a message (or there is none) and a stored usage column
  exceeds its `ModelCalled` sum. A last turn with no message holds the failing call's own
  `ModelCalled` (a HALT, a hook raise), so it is checked. A null stored column is counted
  `usage: column` exempt (B3: a row written before migration 0003).
- **end (N4):** a running run with no terminal event is now counted exempt.
- **turns (B3):** a `ModelCalled` with no `turn` (written before it carried one) is counted exempt,
  never raised.

### Example 51

19 run kinds (FR-210's list, plus a run with a workspace command, the owner's choice on round 1's
N6), 11 alterations each on a purpose-built run, the snapshot barrier, two `RunNotFound` probes and
a row count around every rebuild: 53 checks, pinned by `tests/test_reconstruct.py`. Reuses examples
49 and 17's setups.

### How the author checked it after round 1

- Every round 1 scenario reproduced first-hand before repair, then rerun on real Postgres runs after
  it, using round 1's own probes (`m62r1-probes\` under the author's scratchpad, copied to
  `m62\r1rerun\` with `show.py` patched to print `record.unmatched`):
  - S1, S2, S2c, S3, S4a, S4b, S5, S6, S8 and S9 all assemble and check correctly.
  - S3 with both decisions deleted now reports two `approvals: call c0 ran`.
  - S5 with `prompt_tokens + 7` is now reported.
- **Mutants:** 39, run by `m62\mutants_r1.py` (read it; it asserts each edit applies once, runs each
  in its own `python -B`, and restores each file by SHA-256). They are the pre-review's, round 1's
  A to O, and one per repair. All 39 are killed by `tests/test_reconstruct.py -k "not example"`, each
  killer named.
- **Read-only sweep** of all 10,527 stored runs: no exception; the 176 November runs are clean; 186
  September runs are still flagged (information, not traced run by run; their shapes, with no
  messages and an inconsistent terminal, suggest rows early tests wrote directly rather than SDK
  runs). Every table's row count is unchanged.
- `tests/test_reconstruct.py` with `tests/test_distribution.py`: 49 passed.
- Then the three gates, once more, on the hash above (row G1 records the one rerun).

The author's scratchpad is
`C:\Users\<user>\AppData\Local\Temp\claude\1d014fb02faf8f0d\aa0bcf6f-a0bf-465c-a5ac-45c9b0c98a52\scratchpad`.

### How the author checked it after round 2

- F1 reproduced first-hand before repair with round 2's probe (`m62r2-probes\p05_pairing_and_approvals.py`,
  scenarios A4 and A6: paired silently); after it, both count `skip:pairing: 1` and every other
  scenario's output is unchanged.
- **A5 reads MISMATCH in that probe both before and after the repair**, with identical output: the
  probe's expected list leaves out the run's last turn (seq 8); the assembly has four turns, all
  checked, no discrepancy. Verify this yourself.
- **Mutants:** 45, run by `m62\mutants_r2.py` (round 1's 38, corrected from the 39 claimed, plus 7
  for round 2). All 45 killed by `tests/test_reconstruct.py -k "not example"`, each killer named,
  every file restored by SHA-256.
- `tests/test_reconstruct.py` with `tests/test_distribution.py`: 54 passed.
- Then the three gates on the hash above, first time.

## The ledger: every earlier finding of M62

A missing or false row is itself a finding. Probe each row; say for each whether its disposition is
true.

### The pre-review (Sonnet 5.5)

| # | What it was | Disposition |
|---|---|---|
| 1 (nearly blocking) | Example 51 exercised few rule branches: 12 of 16 mutants survived it | Fixed in the unit gate: a test per branch on synthetic stored rows, each killing its mutant. Round 1 found some of those rows not SDK-storable (B2); repaired there |
| 2 | Unmatched `ToolCalled` only counted; unmatched command uncounted; message-less turn's `ToolCalled` unexamined | Fixed; tests added after round 1 (N5-D, N5-E) |
| 3 | Results: stray result after a calls-less message; "last" exemption on the wrong message | Fixed (tests `stray_result`, `only_the_last_assistant_message`) |
| 4 | Pairing: a `ModelCalled` with no message before `RunResumed` took the next message | Fixed, then repaired again for round 1's B1 |
| 5 | An input interruption with a repeated `tool_call_id` attached to the first | Fixed; test added after round 1 (N5-B) |
| 6 | Read-only transaction had no witness; no control for the row counter | Fixed (test `the_rebuild_transaction_is_read_only_and_the_counter_sees_a_control_write`) |
| 7a-7e | Turn record; child approval events; null `cost_usd`; running run with terminal event; terminal without status | Fixed; each given a killing test after round 1 (N5-I, C, H, F, G). 7b repaired again for B2 |
| 7f | `reconstruct -> Any` | Fixed: `-> RunRecord` |
| 7g | Cleanup by tenancy labels | Kept (the tenancies are the test's own); the false docstring fixed (round 1 N7) |
| 8 | Plan run's `criterion-` events reported as unmatched | DECISION-f2316cd8; narrowed to plan runs after round 1 (N3) |
| 9 | A `max_turns_exceeded` special case in `_end` | Removed |

### Round 1 (Fable 5.2, REJECT)

| # | What it was | Disposition |
|---|---|---|
| B1 (blocking) | Pairing left a turn message-less whatever its calls: S2 (kill, recovery, then a HALT) reported a false `keys` discrepancy; S1 (re-ask, then a HALT) mis-assembled with no skip | Fixed as in "Pairing" above. Tests `a_halt_after_a_re_ask_leaves_only_the_halted_call_without_a_message`, `a_recovered_call_then_a_halt_keeps_the_message_with_its_own_call`, `a_rewritten_turn_followed_by_another_model_call_is_paired_by_order_and_counted`; mutants B1a, B1b, B1c killed; S1, S2, S2c rerun clean |
| B2 (blocking) | Approval placement read `interruption_id`; `loop.py` writes `interruption`, so every approval event was counted a child's and placement never fired; the unit rows used the wrong key | Fixed: reads `interruption`; `ASKED` uses the SDK's key. Tests `approvals_are_placed_by_the_events_that_name_them_and_a_missing_decision_is_reported`, `a_childs_approval_event_in_its_parents_stream_is_skipped_and_counted`; mutants B2, B2b killed; S3 rerun: decisions deleted are reported |
| B3 (blocking) | `check()` raised `TypeError` on a `ModelCalled` with no `turn`; 8,297 pre-migration runs reported as usage discrepancies | Fixed: both counted exempt (`turns`, `usage: column`). Test `records_written_before_a_field_existed_are_counted_never_raised_or_reported`; mutants B3a, B3b killed; sweep: no exception |
| N1 | Usage exemption inverted: swallowed `ModelCalled` reported, stored one exempted | SPEC amended (DECISION-dcb72137) and code as in "usage" above. Tests `a_billed_call_with_no_model_called_is_exempt_from_usage_and_a_stored_one_is_checked`, `a_halt_whose_model_called_is_stored_has_its_usage_checked`, `a_failed_runs_usage_below_its_events_is_reported`; mutants N1a, N1b, N1c killed |
| N2 | Results exempted every message of an orphan child | Fixed. Test `an_orphan_childs_earlier_message_missing_a_result_is_reported`; mutant N2 killed |
| N3 | `criterion-` exemption by position, not plan; reported instead in a message-less turn | Fixed: plan runs only, run-wide. Test `an_orchestrators_criterion_tool_called_is_exempt_and_counted` (no plan: reported; plan: exempt); mutant N3 killed |
| N4 | Uncounted: a `ToolCalled` before the first `ModelCalled`; a running run's end; an unplaced approval | The first two fixed (test `a_tool_called_in_a_turn_with_no_message_or_before_any_model_call_is_reported`, test `an_open_turn_carries_its_turn_record_and_is_exempt_from_results` counts the running end; mutants N4a, N4b killed). An unplaced approval stays skip `interruption`, counted, as FR-208 says ("counted as a skip when ambiguous"); with B2 fixed, real approvals are placed |
| N5 | Repairs with no killing test (B, D, E, I, C, H, F, G) | Each given a test; mutants N5-B to N5-I killed |
| N6 | Example 51 built no run with a workspace command | Owner chose to add one: kind "a run with a workspace command" (`run_command` `sleep 0`), its witness one command row and one `WorkspaceCommandEnded` |
| N7 | Test docstring said rows are removed by recorded ids | Docstring corrected; unused `WRITTEN` removed |
| N8 | Dead `reconstruct` call in example 51 | Removed |
| Info | 139 old runs with an empty-`tool_results` TOOL message; 3 plan runs with PlanNode events after `RunCompleted` | Not investigated (old data, September 2026) |

### Round 2 (Opus 5.5, REJECT): your scope

| # | What it was | Disposition |
|---|---|---|
| F1 (blocking) | A halted call killed and recovered with the same-named calls was paired silently with the next message (scenarios A4, A6); no stored event decides which turn owns it | Skip `pairing` counted when the turn could have been message-less and its own `ToolCalled` events do not name the message's calls (see "Round 2 F1" above; helper `_ran_here`). Tests `a_halted_call_killed_and_recovered_with_the_same_calls_is_a_counted_pairing_skip` (with a control where the turn's own `ToolCalled` decides it and no skip is counted); mutants F1a, F1b killed |
| F2 | Usage exemptions (running/orphan run; failed run with a billed call that has no `ModelCalled`) did not count `cost` exempt, though the clause exempts both | Both returns count `cost` exempt. Test `the_usage_exemption_counts_cost_exempt_too` (a running run, and a failed run with usage 15 above its events); mutants F2a, F2b killed |
| F3 | A run finished from its stored terminal event (FR-204) was counted examined, though FR-209 exempted it | Owner chose to amend the spec, not the code: DECISION-7bf321c8 (quoted above). No code change |
| F4 | Three repairs with no killing mutant: X13 (running run's results), X16 (`WorkspaceLost` result source), X4 (children read across tenancies) | Tests `a_running_runs_message_missing_a_result_is_exempt`, `a_workspace_lost_result_marks_a_call_that_did_not_run`, `a_child_of_another_tenancy_is_not_read`; mutants X13, X16, X4 killed (X4 by its own test only) |
| F5 | The brief claimed 39 mutants; the harness held 38 | Corrected: 38 + 7 = 45, all in `m62\mutants_r2.py` |

### Found after round 1, during the gates

| # | What it was | Disposition |
|---|---|---|
| G1 | The first post-repair regression gate failed one older test, `tests/test_run_leases.py::test_one_renewer_thread_per_runner_and_none_after_aclose_or_collection` ("the renewer kept its Runner alive"), 1 of 4,399. Alone it passed 8 of 8 (the file 3 times, the test 5 times). M62 does not touch the renewer | Owner's choice: the single `gc.collect(); assert gone() is None` became a poll (`wait_until`, `gc.collect()` each time, up to `LEASE` = 5 s). Shown non-vacuous: a mutant making the renewer hold its Runner strongly (`self._renewer.leak = self`) fails it ("never held"). Judge whether the bounded wait weakens NFR-39's witness |
| G2 | The next run's regression gate was stopped at the 3 h gate timeout (still passing, no failure) | Timeout raised to 6 h; gates rerun; all three passed on the hash above |

### Edits to approved tests (NFR-65's entries for M62, and row G1)

Check each by content (`git diff HEAD -- tests/`), never by mtime.

- `tests/test_distribution.py`: `EXPECTED_EXAMPLES` gains `51_reconstruct.py`.
- `tests/test_run_leases.py`: row G1, and nothing else.

## Attack these first

Give an explicit result for each item: "probed: ..." with what you ran, or "not probed".

1. **The round 2 ledger.** Is each row true? Rerun round 2's probes (`m62r2-probes\`, notably
   `p05_pairing_and_approvals.py`) and run `m62\mutants_r2.py` yourself (or the round 2 subset:
   `F1a F1b F2a F2b X13 X16 X4`).
2. **F1's repair.** Can it misfire either way on real runs: a skip counted where an event does decide
   the pairing, or a silent pairing left where none does? Try a kill at each crash point, a HALT, a
   re-ask, two or three same-named calls in a row, a parallel batch, a compaction between them.
3. **F2 and F3.** Are the exemption counts now as FR-209 (as amended) says, nothing exempted it does
   not exempt and none uncounted? Does SPEC.md's end clause read as DECISION-7bf321c8 states, and
   does the code match it?
4. **The new tests** (round 2's five): non-vacuous, each reaching the state it guards.
5. **The A5 note:** is the MISMATCH the probe's expectation, not the assembly?
6. **Cleanup:** leaked rows, connections, temp folders or processes after your probes.

## Declared limitations: known, recorded, NOT findings

- Everything FR-208 and FR-209 declare: edited task text, records written before a field existed
  (checked only for what they hold, skips counted), pairing by order where a hook rewrote calls.
- DECISION-f2316cd8, DECISION-dcb72137 and DECISION-7bf321c8 as recorded.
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
