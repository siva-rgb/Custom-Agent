"""M67 (AC-124): each subject of example 53's checks, removed, and the check it guards.

As tests/recovery_removals.py does for example 50: each removal rewrites the named functions' own
source, one exact text each, so a removal that no longer matches the code fails loudly instead of
testing nothing. Example 53 builds its runs once and checks them in a process of its own, so a removal
is applied in that process: this file is its launcher,

    python tests/replay_removals.py SUBJECT SCRIPT ARGS...

which applies SUBJECT and then runs SCRIPT as __main__ with ARGS.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import durable_removals  # noqa: E402 - its rewriting, shared

REPO = Path(__file__).resolve().parent.parent
RERUN, REPLAY, API, PG = "agentsdk.rerun", "agentsdk.replay", "agentsdk.api", "agentsdk.postgres"
RULES = "    for rule in (_results, _usage_and_cost, _end, _approvals, _keys, _turns, _setup):\n"


def _rule(name: str) -> list[tuple[str, str, str, str]]:
    without = RULES.replace(f"{name}, ", "", 1) if f"{name}, " in RULES else RULES.replace(f", {name}", "", 1)
    return [(REPLAY, "RunRecord.check", RULES, without)]


def _owner(dsn: str, run_id: str, tenant_id: str, project_id: str) -> tuple[str, str]:
    """For the tenancy removals: the run's own tenancy, whatever the caller's -- the caller's for a run
    that does not exist."""
    import uuid

    import psycopg

    try:
        uuid.UUID(str(run_id))
    except ValueError:
        return tenant_id, project_id
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT tenant_id, project_id FROM runs WHERE run_id = %s", (str(run_id),)).fetchone()
    return (row[0], row[1]) if row else (tenant_id, project_id)


OWNER = '*__import__("replay_removals")._owner('

# The checks of the two branches or lines of three subjects, and those lines: each subject is removed
# whole, as AC-124 names it, and each half alone (HALVES), so neither line passes untested.
NEEDS_PASSED = (r"a tool that now needs approval, with no decision recorded",
                r"a tool that no longer needs approval, where the record has its decision")
NEEDS_INTERRUPTED = (r"a tool whose approval check now fails, where the record has its rejection",)
# A re-run ending early with another end is caught by both tests; with its recorded end, by the first alone.
END_EARLY = (r"a budget lowered under a model-cost stop's turn 3 ends as recorded, before the record ends",)
END_OTHER = (r"its turns capped at the record's, ends otherwise than recorded",)
NO_ROW = (r"refused `not recorded`: a model_answers row deleted",)
NULL_SEQ = (r"refused `not recorded`: a null event_seq \(", r"refused `not recorded`: a null event_seq beside")
NO_ROW_LINE = (RERUN, "_recorded",
               '        if turn.model_called is None or turn.answer is None or turn.answer.get("request_hash") is None:\n',
               '        if turn.answer is not None and turn.answer.get("request_hash") is None:\n')
NULL_SEQ_LINE = (RERUN, "_recorded", '    if any(answer.get("event_seq") is None for answer in record.answers):\n',
                 "    if False:\n")

# subject -> (a pattern, or patterns, each naming a check that must fail, [(module, function, old, new), ...])
REMOVALS: dict[str, tuple[str | tuple[str, ...], list[tuple[str, str, str, str]]]] = {
    "the purpose's comparison": (r"the compaction policy's threshold raised", [
        (RERUN, "_Record.send", '        if answer["purpose"] != self.purpose:\n', "        if False:\n")]),
    "the request hash's comparison": (r"changed instructions diverge at turn 1's request", [
        (RERUN, "_Record.send", '        if await asyncio.to_thread(self._hashed, request) != answer["request_hash"]:\n',
         "        if False:\n")]),
    "the post-hook message's comparison": (r"an after_model hook changing turn 2's answer diverges at its message", [
        (RERUN, "_Sessions.append",
         "            if stored is None or not self._served.same_message(message, stored):\n",
         "            if stored is None:\n")]),
    "the stage's comparison": ((r"a permission denying a call that ran diverges at its stage",
                                  r"a permission allowing a refused call diverges at its stage"), [
        (RERUN, "_Record.compare_call", '        if not passed if stage in ("ran", "ready") else reached != stage:\n',
         "        if False:\n")]),
    "the call hash's comparison": (r"a before_tool hook changing turn 2's call diverges at its hash", [
        (RERUN, "_Record.compare_call", "                and await asyncio.to_thread(self._call_hashed, call) != stored_hash:\n",
         "                and False:\n")]),
    "the needs-approval comparison": (NEEDS_PASSED + NEEDS_INTERRUPTED, [
        (RERUN, "_Record.compare_call",
         '            if needs != (asked is not None) or (needs and decided != "approve"):\n', "            if False:\n"),
        (RERUN, "_Record.compare_call",
         '        elif stage == "approval" and asked is not None and (not needs or decided is None):\n',
         "        elif False:\n")]),
    "the divergence on a model call the record does not have, on the run whose budget is raised": (
        (r"a budget raised over a model-cost stop asks for a call the record does not have",
         r"a budget raised over a workspace command's cost asks for a call the record does not have"), [
            (RERUN, "_Record.send", '            raise self.diverge("model call")\n', "            raise _RecordEnded()\n")]),
    "the model answer's substitution, in order": (r"re-run, no divergence, its recorded end: tool turns", [
        (RERUN, "_Record.send", "        turn = self.turns[self.served]\n",
         "        turn = self.turns[len(self.turns) - 1 - self.served]\n")]),
    "the recorded decision's substitution": (r"re-run, no divergence, its recorded end: an approval approved and one rejected", [
        (RERUN, "_Record.compare_call",
         '        decided = None if asked is None else (asked.get("decision") or {}).get("decision")\n',
         "        decided = None\n")]),
    "the stored result's substitution": (r"re-run, no divergence, its recorded end: tool turns", [
        (RERUN, "_ReplayLoop._execute_tool_calls", "            result = _result(record.result)\n",
         '            result = _result({**record.result, "content": "not stored"})\n')]),
    "the budget's charge from model calls": (r"re-run, no divergence, its recorded end: a run stopped by its model calls' cost", [
        (RERUN, "_Record.cost_of", "        return None if cost is None else Decimal(str(cost))\n", "        return None\n")]),
    "the budget's charge from workspace commands": (
        r"re-run, no divergence, its recorded end: a run stopped by a workspace command's cost", [
            (RERUN, "_ReplayLoop._execute_tool_calls",
             "                        self._budget.charge(None, Decimal(str(cost)))\n", "                        pass\n")]),
    "the budget's charge from children's spend": (
        r"re-run, no divergence, its recorded end: a run whose budget stop depends on its child's spend", [
            (RERUN, "_ReplayLoop._charge_child", "        if self._budget is None:\n", "        if True:\n")]),
    "the end's comparison": ((r"a budget lowered under turn 3 stops the re-run before the record ends", *END_EARLY, *END_OTHER), [
        (RERUN, "replay", "    if served.served < len(served.turns):\n", "    if False:\n"),
        (RERUN, "replay", "    if (status, reason, output) != (served.status, served.reason, served.output()):\n",
         "    if False:\n")]),
    "the compactor's reset at a stored `RunResumed`": (
        r"re-run, no divergence, its recorded end: a run killed after its compaction, before its next turn", [
            (RERUN, "_ReplayLoop._cross", "        if self._compactor is not None:\n", "        if False:\n")]),
    "the re-ask count's reset at a stored `RunResumed`": (
        r"re-run, no divergence, its recorded end: a run with an output schema re-asked on both sides of a kill", [
            (RERUN, "_ReplayLoop._cross", "        self._reasked = (last is not None", "        _kept = (last is not None")]),
    "the lost-workspace notice at a stored `RunResumed`": (
        r"re-run, no divergence, its recorded end: a run recovered with its workspace lost", [
            (RERUN, "_ReplayLoop._cross", "        while len(held) < len(self._stored)",
             "        while False and len(held) < len(self._stored)")]),
    "the skipping of superseded answers": (
        r"re-run, no divergence, its recorded end: a run killed at crash point \(h\), its compaction cut off", [
            (RERUN, "_ReplayLoop._resumes", "            elif served.served in served.superseded:\n",
             "            elif False:\n")]),
    # Example 52's stores refuse every call during a re-run, so a write sent to them is a refusal counted.
    "the routing of the re-run's writes away from the store": (r"every re-run left every stand-in's count unchanged", [
        (RERUN, "replay", "in_memory=True)", "in_memory=False)")]),
    "the suppression of telemetry": (r"the telemetry exporter refuses every re-run's result", [
        ("agentsdk.telemetry", "OpenTelemetryExporter.export", "        if isinstance(run, RunResult):\n",
         '        if isinstance(run, RunResult) or hasattr(run, "events"):\n')]),
    "the rebuild's result rule": ((r"altered, a result removed: reported as 'results",
                                   r"altered, a result out of order: reported as 'results"), _rule("_results")),
    "its usage and cost rule": ((r"altered, a usage column changed", r"altered, a cost changed"), _rule("_usage_and_cost")),
    "its end rule": ((r"altered, the terminal event removed", r"altered, an event after the terminal event"), _rule("_end")),
    "its approval rule": (r"altered, a decision removed from a call that ran", _rule("_approvals")),
    "its key rule": (r"altered, a duplicate key", _rule("_keys")),
    "its turn rule": (r"altered, a turn number skipped", _rule("_turns")),
    "its setup rule": ((r"altered, the manifest removed", r"altered, the task moved"), _rule("_setup")),
    "the rebuild's snapshot read": (r"the snapshot: a message committed between two of the rebuild's reads is not seen", [
        (PG, "run_record", '            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")\n',
         '            conn.execute("SET TRANSACTION READ ONLY")\n')]),
    "the `in-memory store` refusal": (r"an in-memory Runner's reconstruct and replay raise", [
        (API, "Runner.reconstruct", "        if not self._leased():\n", "        if False:\n"),
        (RERUN, "replay", "    if not runner._leased():\n", "    if False:\n")]),
    "the `not ended` refusal": (r"refused `not ended`", [
        (RERUN, "refusal", '    if record.status == "running":\n', "    if False:\n")]),
    "the `not recorded` refusal for a model call without a usable row (none, or a null `event_seq`)": (
        NO_ROW + NULL_SEQ, [NO_ROW_LINE, NULL_SEQ_LINE]),
    "the `not recorded` refusal for a null request hash": (r"refused `not recorded`: a null request_hash", [
        (RERUN, "_recorded",
         '        if turn.model_called is None or turn.answer is None or turn.answer.get("request_hash") is None:\n',
         "        if turn.model_called is None or turn.answer is None:\n")]),
    "the `not recorded` refusal for a missing stage": (r"refused `not recorded`: a result's stage removed", [
        (RERUN, "_recorded",
         '        if message["role"] == "tool" and any("stage" not in r for r in message["tool_results"]):\n',
         "        if False:\n")]),
    "the `not recorded` refusal for a missing terminal event": (r"refused `not recorded`: the terminal event removed", [
        (RERUN, "_recorded", "    return _terminal(record) is not None\n", "    return True\n")]),
    "the `child` refusal, on the named child run": (r"refused `child`", [
        (RERUN, "refusal", "    if record.parent_run_id is not None:\n", "    if False:\n")]),
    "the `plan` refusal, on the named plan run": (r"refused `plan`", [
        (RERUN, "refusal", "    if record.plans or record.nodes:\n", "    if False:\n")]),
    "the `budget_lease` refusal, on the named lease run": (r"refused `budget_lease`", [
        (RERUN, "refusal", '    if caller_lease or set(manifest.get("budget_reservations") or {}) - {SINGLE_RUN}:\n',
         "    if False:\n")]),
    "the `mcp` refusal, on the named MCP run": (r"refused `mcp`", [
        (RERUN, "refusal", '    if caller_mcp or any(_is_mcp_entry(entry) for entry in manifest.get("tools_sent") or ()):\n',
         "    if False:\n")]),
    "the tenancy predicate on rebuilding": (r"'s run is not rebuilt, refused as an unknown id is", [
        (API, "Runner.reconstruct",
         "        raw = await asyncio.to_thread(run_record, self._persistence.runs._dsn, run_id, tenant_id, project_id)\n",
         "        raw = await asyncio.to_thread(run_record, self._persistence.runs._dsn, run_id, "
         + OWNER + "self._persistence.runs._dsn, run_id, tenant_id, project_id))\n")]),
    "the tenancy predicate on re-running": (r"'s run is not re-run, refused as an unknown id is", [
        (RERUN, "replay", "    raw = await asyncio.to_thread(run_record, dsn, run_id, config.tenant_id, config.project_id)\n",
         "    raw = await asyncio.to_thread(run_record, dsn, run_id, "
         + OWNER + "dsn, run_id, config.tenant_id, config.project_id))\n")]),
}


# Each half of a two-line subject alone: the null event_seq of the turns' own rows is still refused for
# their missing answers, so only the row beside them reaches the event_seq line.
HALVES: dict[str, tuple[tuple[str, ...], list[tuple[str, str, str, str]]]] = {
    "the needs-approval comparison, for a call that passed": (NEEDS_PASSED, [REMOVALS[
        "the needs-approval comparison"][1][0]]),
    "the needs-approval comparison, for a call interrupted": (NEEDS_INTERRUPTED, [REMOVALS[
        "the needs-approval comparison"][1][1]]),
    "the end's comparison, of a re-run ending early": (END_EARLY, [REMOVALS["the end's comparison"][1][0]]),
    "the end's comparison, of the end itself": (END_OTHER, [REMOVALS["the end's comparison"][1][1]]),
    "the `not recorded` refusal for a model call with no row": (NO_ROW, [NO_ROW_LINE]),
    "the `not recorded` refusal for a null `event_seq`": (NULL_SEQ[1:], [NULL_SEQ_LINE]),
}


def guarded(subject: str) -> tuple[str, ...]:
    """The patterns of the checks `subject`'s removal must fail, each matched by one."""
    found = {**REMOVALS, **HALVES}[subject][0]
    return (found,) if isinstance(found, str) else found


def apply(monkeypatch, subject: str) -> None:
    """Takes `subject` away in this process. Each function is rewritten once, with all its edits."""
    edits: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for module_name, name, old, new in {**REMOVALS, **HALVES}[subject][1]:
        edits.setdefault((module_name, name), []).append((old, new))
    for (module_name, name), changes in edits.items():
        durable_removals._rewrite(monkeypatch, module_name, name, changes)


def launcher(subject: str) -> tuple[str, ...]:
    """The `python` example 53's check runs with, so it takes `subject` away first."""
    return (sys.executable, str(Path(__file__).resolve()), subject)


if __name__ == "__main__":
    import pytest

    sys.path.insert(0, str(REPO))
    chosen, script, *rest = sys.argv[1:]
    patcher = pytest.MonkeyPatch()
    apply(patcher, chosen)
    sys.argv = [script, *rest]
    runpy.run_path(script, run_name="__main__")
