"""M61 (AC-119): each subject of example 50's checks, removed, and the check it guards.

As tests/durable_removals.py does for example 48: each removal rewrites the named functions' own
source, one exact text each, so a removal that no longer matches the code fails loudly instead of
testing nothing. Example 50's agents run in processes of their own, so a removal is applied in each
of them too: this file is their launcher,

    python tests/recovery_removals.py SUBJECT SCRIPT ARGS...

which applies SUBJECT and then runs SCRIPT as __main__ with ARGS.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import durable_removals  # noqa: E402 - its rewriting, shared

REPO = Path(__file__).resolve().parent.parent

# Example 50's checks, by position.
ONCE, APPROVAL, NOT_TWICE, FINISHED, LIVE, SPEND, TENANCY, WORKSPACES = range(8)

# subject -> (the check it guards, [(module, function or Class.method, old, new), ...])
REMOVALS: dict[str, tuple[int, list[tuple[str, str, str, str]]]] = {
    "the task's write with the run": (ONCE, [
        ("agentsdk.api", "Runner._run",
         "        task_stored = (resume is None and self._persistence is not None\n",
         "        task_stored = False and (resume is None and self._persistence is not None\n"),
    ]),
    "the single transaction of the assistant message and its turn record": (ONCE, [
        # The message in one transaction, its turn record in another, three seconds later.
        ("agentsdk.postgres", "PostgresSessionStore.append_turn",
         "                sequence_no = _insert_message(conn, scope, run_id, message)\n"
         "                if record:\n",
         "                sequence_no = _insert_message(conn, scope, run_id, message)\n"
         "            __import__('time').sleep(3)\n"
         "            with conn.transaction():\n"
         "                if record:\n"),
    ]),
    "the prepare record": (NOT_TWICE, [
        ("agentsdk.loop", "AgentLoop._record_prepared",
         "            await self._control.store(self._paused_turns.prepared, ready, refused,\n"
         "                                      stages={index: stage_of(outcomes[index]) for index in refused})\n",
         "            pass\n"),  # re-keyed at M63 (NFR-65): the write gained FR-211's stages
    ]),
    "the pause write's recording of a batch awaiting approval": (APPROVAL, [
        # The pause records its batch, but not that its calls await approval: no interruption named.
        ("agentsdk.postgres", "PostgresInterruptionStore.append_pause",
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n",
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished,\n"
         "                                    {i: (c, None) for i, (c, _) in prepared.items()}, stages=stages)\n"),
    ]),
    "the started record": (NOT_TWICE, [
        ("agentsdk.loop", "AgentLoop._run_one", "                    await self._control.store(marks.started, index)\n",
         "                    pass\n"),
    ]),
    "the finished record": (FINISHED, [
        ("agentsdk.loop", "AgentLoop._run_one",
         "                await self._control.store(marks.finished, index, outcome.result, stages=stage_of(outcome))\n",
         "                pass\n"),  # re-keyed at M63 (NFR-65)
    ]),
    "the row's removal with the TOOL message": (ONCE, [
        ("agentsdk.postgres", "_insert_message",
         '        conn.execute("DELETE FROM paused_turns WHERE run_id = %s", (run_id,))\n    return sequence_no\n',
         "        pass\n    return sequence_no\n"),
    ]),
    "the pause update's atomicity": (SPEND, [
        # The interruptions in one transaction, the turn record's pause in another, three seconds later.
        ("agentsdk.postgres", "PostgresInterruptionStore.append_pause",
         "                stored = [self._interruption_inserted(conn, item, decision) for item, decision in pairs]\n"
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n",
         "                stored = [self._interruption_inserted(conn, item, decision) for item, decision in pairs]\n"
         "            __import__('time').sleep(3)\n"
         "            with conn.transaction():\n"
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n"),
        # re-keyed at M63 (NFR-65)
    ]),
    "the key's stability, recomputed from the stored position": (NOT_TWICE, [
        # A key from its process: a process recovering the run computes another.
        ("agentsdk.loop", "AgentLoop._keyed", "idempotency_key(self._run_id, number, index)",
         "idempotency_key(self._run_id, f\"{number}/{__import__('os').getpid()}\", index)"),
    ]),
    "the key's distinctness": (NOT_TWICE, [
        # No run in the key: the same call of every run's same message shares one.
        ("agentsdk.loop", "AgentLoop._keyed", "idempotency_key(self._run_id, number, index)",
         'idempotency_key("one run", number, index)'),
    ]),
    "the key's delivery to MCP calls": (NOT_TWICE, [
        ("agentsdk.mcp", "_Connection._call",
         '            meta = {} if key is None else {"meta": {"agentsdk/idempotency_key": key}}\n',
         "            meta = {}\n"),
    ]),
    "the idempotent comparison on resume": (ONCE, [
        # FR-203: a resume compares each tool's `idempotent` with its manifest's -- here, never.
        ("agentsdk.api", "Runner._resume_mismatch",
         '                if not any("idempotent" in e for e in theirs):\n'
         "                    # FR-203 (M59): a manifest written before M59 records neither, compared as before.\n"
         '                    mine = [{k: v for k, v in e.items() if k not in ("idempotent", "mcp")} for e in mine]\n',
         '                mine = [{k: v for k, v in e.items() if k != "idempotent"} for e in mine]\n'
         '                theirs = [{k: v for k, v in e.items() if k != "idempotent"} for e in theirs]\n'),
    ]),
    "the outcome-unknown rule for a running turn": (NOT_TWICE, [
        ("agentsdk.loop", "AgentLoop._continue_paused",
         "            outcomes[index] = await self._keyed_call(index, self._executor.outcome_unknown, prepared[index])\n"
         "            approvals.pop(index, None)\n"
         "            await control.store(self._events.emit, EventType.TOOL_OUTCOME_UNKNOWN,\n"
         '                                {"tool_call_id": prepared[index].issued.id, "tool": prepared[index].tool.spec.name})\n'
         "            await self._finish(index, outcomes[index])  # after its event: a second resume repeats neither\n",
         "            continue\n"),
        ("agentsdk.loop", "AgentLoop._continue_paused",
         "                if index in started and not prepared[index].tool.spec.idempotent:\n"
         "                    continue  # pre-review F4-2: it may have run -- OutcomeUnknown, below\n", ""),
    ]),
    "the terminal decision for a last assistant message": (FINISHED, [
        ("agentsdk.loop", "AgentLoop.run", "                if history and history[-1].role is Role.ASSISTANT and (",
         "                if False and ("),
    ]),
    "compaction's exclusion from turn counting": (FINISHED, [
        ("agentsdk.api", "Runner._rebuilt", ' and payload.get("purpose") != "compaction":', ":"),
    ]),
    "the claim without a pause": (ONCE, [
        ("agentsdk.postgres", "_claim",
         '" AND (lease_expires_at < now() OR (%s AND lease_expires_at IS NULL)) RETURNING run_id"',
         '" AND (lease_expires_at < now() OR (%s AND lease_expires_at IS NULL)) AND EXISTS (SELECT 1 FROM paused_turns p'
         ' WHERE p.run_id = runs.run_id AND p.paused) RETURNING run_id"'),
    ]),
    "the no lease refusal and abandon's null-lease claim": (ONCE, [
        ("agentsdk.api", "Runner.resume", '        if state["no_lease"]:\n            raise RunNotResumable("no lease")\n', ""),
        ("agentsdk.postgres", "PostgresRunStore.recoverable",
         '                       else "no lease" if lapsed_at is None else "no turn record"',
         '                       else "no turn record"'),
        ("agentsdk.postgres", "PostgresRunStore.abandon",
         "            claimed = _claim(conn, run_id, tenant_id, project_id, owner, lease_seconds, unleased=True)\n",
         "            claimed = _claim(conn, run_id, tenant_id, project_id, owner, lease_seconds, unleased=False)\n"),
    ]),
    "the lapsed-lease condition on abandon's claim": (LIVE, [
        # Abandon's claim takes a run whatever its lease, and its live-lease refusal (its cover) is gone.
        ("agentsdk.postgres", "_claim",
         '" AND (lease_expires_at < now() OR (%s AND lease_expires_at IS NULL)) RETURNING run_id"',
         '" AND (lease_expires_at < now() OR %s) RETURNING run_id"'),
        ("agentsdk.api", "Runner.abandon",
         '        if state["lease_live"]:\n            raise RunNotResumable("live lease")\n        usage = await',
         "        usage = await", "cover"),
    ]),
    "abandon's single transaction, its children's cancellation and its workspace removal": (NOT_TWICE, [
        ("agentsdk.postgres", "PostgresRunStore.abandon",
         "            _end_orphans(conn, claimed[1], owner)\n        return claimed, written, None",
         "        return claimed, written, None"),
        ("agentsdk.api", "Runner.abandon",
         "                await self._workspaces.remove_abandoned(tenant_id, project_id, workspace[0])\n",
         "                pass\n"),
    ]),
    "the no turn record refusal": (ONCE, [
        ("agentsdk.api", "Runner.resume",
         '        if state["last"]["no_record"]:\n            raise RunNotResumable("no turn record")\n', ""),
        ("agentsdk.postgres", "PostgresRunStore.recoverable",
         ' else "no turn record" if _last_step(step)["no_record"]\n', "\n"),
    ]),
    "WorkspaceLost for unprepared calls and the loss's durable record": (FINISHED, [
        ("agentsdk.loop", "AgentLoop._record_lost", "        if combined is not None and workspace_id is not None:",
         "        if False:"),
        ("agentsdk.loop", "AgentLoop._execute_tool_calls",
         "                if lost:\n                    await self._lose_workspace_calls(fresh, outcomes, prepared, approvals)\n"
         "                if not any", "                if not any"),
    ]),
    "the reaping exemption, release only under a lapsed lease and a dead owner, judged by the run row": (WORKSPACES, [
        ("agentsdk.postgres", "PostgresWorkspaceStore.resumable_runs",
         "        spared = _Spared(run_id for run_id, _, _ in rows)", "        spared = _Spared(())"),
        ("agentsdk.postgres", "PostgresWorkspaceStore.resumable_runs", "if lapsed and is_dead(", "if lapsed or is_dead("),
    ]),
    "the unknown-cost rule": (SPEND, [
        ("agentsdk.api", "Runner._rebuilt", "        if recovered:\n            opened.meter.record(Usage(), None)\n", ""),
    ]),
    "the budget charged from events only": (SPEND, [
        ("agentsdk.api", "Runner._rebuilt",
         "                if config.budget_lease is not None:\n                    config.budget_lease.charge(usage, cost)\n",
         ""),
        ("agentsdk.api", "Runner._rebuilt",
         "                if config.budget_lease is not None:\n                    config.budget_lease.charge(None, cost)\n",
         ""),
    ]),
    "the tenancy predicate on listing, recovering and abandoning": (TENANCY, [
        ("agentsdk.postgres", "PostgresRunStore.recoverable",
         'f" WHERE r.tenant_id = %s AND r.project_id = %s AND r.parent_run_id IS NULL"',
         'f" WHERE %s::text IS NOT NULL AND %s::text IS NOT NULL AND r.parent_run_id IS NULL"'),
        ("agentsdk.postgres", "PostgresRunStore.resume_state",
         'f" WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s"',
         'f" WHERE r.run_id = %s AND %s::text IS NOT NULL AND %s::text IS NOT NULL"'),
        ("agentsdk.postgres", "_claim",
         " AND project_id = %s FOR UPDATE\"", " AND %s::text IS NOT NULL FOR UPDATE\""),
        ("agentsdk.postgres", "_claim",
         '        " WHERE run_id = %s AND tenant_id = %s AND project_id = %s AND status = \'running\'"',
         '        " WHERE run_id = %s AND %s::text IS NOT NULL AND %s::text IS NOT NULL AND status = \'running\'"'),
        ("agentsdk.postgres", "_claim",
         '    before = conn.execute("SELECT owner FROM runs WHERE run_id = %s AND tenant_id = %s"',
         '    before = conn.execute("SELECT owner FROM runs WHERE run_id = %s AND %s::text IS NOT NULL"'),
    ]),
}

# Not a subject: every process's model declines, so no subject happens at all (DECISION-a7d6a1f5).
DECLINES = durable_removals.DECLINES
EXTRA = durable_removals.EXTRA
# Those whose check holds only on Docker, where a workspace outlives its process.
DOCKER_ONLY = {"the reaping exemption, release only under a lapsed lease and a dead owner, judged by the run row"}
# Those run on Docker as well, for the part of their subject only a workspace outliving its process
# shows: abandon's removal of the abandoned run's workspace, on its own clause of check 8.
ON_DOCKER_TOO = {"abandon's single transaction, its children's cancellation and its workspace removal":
                 (WORKSPACES, r"a workspace of ended run \S+ remains")}
# Declared (the example's docstring): parts of a subject no kill in this contention can show, each
# shown by tests/test_crash_recovery.py instead.
DECLARED = {
    "abandon's single transaction, its children's cancellation and its workspace removal":
        "the single transaction: test_abandon_killed_before_its_commit_leaves_the_run_as_it_was",
    "the reaping exemption, release only under a lapsed lease and a dead owner, judged by the run row":
        "the release's conditions: test_reaping_spares_a_recoverable_runs_workspace_and_releases_a_dead_owners_containers",
}
COVERED = {"the lapsed-lease condition on abandon's claim": "abandon's live-lease refusal before its claim"}
# The clause of its check each removal fails: the subject's own, not some other part of the check.
CLAUSES = {
    "the task's write with the run": r"started: resumed 1, .*failed",
    "the single transaction of the assistant message and its turn record": r"recorded: resumed 0",
    "the prepare record": r"stamp: \S+ run 1 times",
    "the pause write's recording of a batch awaiting approval": r"paused: its ask ran with no approval decided",
    "the started record": r"child: 2 children",
    "the finished record": r"stamp: its finished read ran 2 times",
    "the row's removal with the TOOL message": r"live: its command's approval asked never came",
    "the pause update's atomicity": r"paused: cost None, its row's None, after a clean pause",
    "the key's stability, recomputed from the stored position": r"stamp: \S+ run 2 times, keys \['([^']+)', '(?!\1)",
    "the key's distinctness": r"the key \S+ given to \[",
    "the key's delivery to MCP calls": r"mcp: run 2 times, keys \[None, None\]",
    "the idempotent comparison on resume": r"resumed with its stamp declared otherwise: resumed",
    "the outcome-unknown rule for a running turn": r"command: its cut-off call \S+ was not reported OutcomeUnknown",
    "the terminal decision for a last assistant message": r"answered: \d+ model calls after \d+ at its kill",
    "compaction's exclusion from turn counting": r"compaction: its model turns",
    "the claim without a pause": r"model: resumed 0",
    "the no lease refusal and abandon's null-lease claim": r"unleased: abandoned 0.*unleased: resume refused claimed",
    "the lapsed-lease condition on abandon's claim": r"LIVE-ABANDON \S+ abandoned",
    "abandon's single transaction, its children's cancellation and its workspace removal": r"abandoned: its orphan is running",
    "the no turn record refusal": r"unrecorded: resume refused resumed",
    "WorkspaceLost for unprepared calls and the loss's durable record":
        r"assistant: its read WorkspaceLost False, the loss recorded 0",
    "the reaping exemption, release only under a lapsed lease and a dead owner, judged by the run row":
        r"recoverable run \S+'s workspace was reaped",
    "the unknown-cost rule": r"cost \d[\d.]*, its row's \S+, after a crash",
    "the budget charged from events only": r"runaway: spent \S+ over",
    "the tenancy predicate on listing, recovering and abandoning":
        r"(?=.*FOREIGN-(RESUME|ABANDON) \S+ \S+ (?!unknown))(?=.*listed another tenancy's runs)",
}


def apply(monkeypatch, subject: str, *, cover_only: bool = False) -> None:
    """Takes `subject` away in this process, with its cover if it has one; `cover_only` takes only the
    cover away. Each function is rewritten once, with all its edits."""
    edits: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for module_name, name, old, new, *kind in (REMOVALS.get(subject) or EXTRA[subject])[1]:
        if cover_only and kind != ["cover"]:
            continue
        edits.setdefault((module_name, name), []).append((old, new))
    for (module_name, name), changes in edits.items():
        durable_removals._rewrite(monkeypatch, module_name, name, changes)


COVER_ONLY = "cover-only:"


def launcher(subject: str, *, cover_only: bool = False) -> tuple[str, ...]:
    """The `python` example 50 starts its processes with, so each takes `subject` away first."""
    return (sys.executable, str(Path(__file__).resolve()), (COVER_ONLY if cover_only else "") + subject)


if __name__ == "__main__":
    import pytest

    sys.path.insert(0, str(REPO))
    chosen, script, *rest = sys.argv[1:]
    patcher = pytest.MonkeyPatch()
    apply(patcher, chosen.removeprefix(COVER_ONLY), cover_only=chosen.startswith(COVER_ONLY))
    sys.argv = [script, *rest]
    runpy.run_path(script, run_name="__main__")
