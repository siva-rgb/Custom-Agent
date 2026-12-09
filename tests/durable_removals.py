"""M58 (AC-116): each subject of example 48's checks, removed, and the check it guards.

Each removal rewrites the named functions' own source, one exact text each (as
tests/test_general_contention.py's `_rewritten` does), so a removal that no longer matches the code
fails loudly instead of testing nothing. Example 48's agents run in processes of their own, so a
removal is applied in each of them too: this file is their launcher,

    python tests/durable_removals.py SUBJECT SCRIPT ARGS...

which applies SUBJECT and then runs SCRIPT as __main__ with ARGS.
"""

from __future__ import annotations

import importlib
import inspect
import runpy
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Example 48's checks, by position.
PAUSES, ONCE, EARLIER, TAKEN, CLAIMS, SPEND, TENANCY, WORKSPACES = range(8)


def _fast_clock():
    """A process clock running four leases fast: what a host's skewed clock reads."""
    return datetime.now(timezone.utc) + timedelta(seconds=20)


# subject -> (the check it guards, [(module, function or Class.method, old, new), ...])
REMOVALS: dict[str, tuple[int, list[tuple[str, str, str, str]]]] = {
    "the lease check on resume": (TAKEN, [
        ("agentsdk.api", "Runner.resume",
         '        if state["lease_live"]:\n            raise RunNotResumable("live lease")\n', ""),
        # M60 (FR-204): the claim no longer requires a paused row; its statement is _claim's, shared
        # with abandon (FR-205).
        ("agentsdk.postgres", "_claim",
         '" AND (lease_expires_at < now() OR (%s AND', '" AND (true OR (%s AND'),
    ]),
    "the claim": (PAUSES, [
        ("agentsdk.api", "Runner.resume",
         "        claimed = await asyncio.to_thread(runs.claim, run_id, config.tenant_id, config.project_id,\n"
         "                                          opened.scope.owner, self._lease_seconds)\n",
         '        claimed = (state["owner"], [])\n'),
    ]),
    "the renewer": (TAKEN, [
        ("agentsdk.leases", "LeaseRenewer.hold",
         "            self._held[run_id] = (owner, weakref.WeakMethod(lost))\n            self._started()\n",
         "            pass\n"),
    ]),
    "the owner condition on writes": (TAKEN, [
        ("agentsdk.postgres", "_owned", "    if owner is None:\n        return\n", "    return\n"),
    ]),
    "the lease check before a call's step 6": (TAKEN, [
        ("agentsdk.loop", "AgentLoop._execute_tool_calls",
         "                    if self._confirm is not None and any(index not in outcomes for index, _ in later):\n"
         "                        await self._confirm()\n", ""),
        ("agentsdk.loop", "AgentLoop._continue_paused",
         "            if self._confirm is not None and any(index not in outcomes for index, _ in batch):\n"
         "                await self._confirm()\n", ""),
        # Its cover (DECISION-31fda5a4): the owned writes before step 6, the events and paused-turn marks.
        ("agentsdk.persistence", "Persistence.event_sink_for", "run_id, owner=scope.owner)", "run_id, owner=None)", "cover"),
        ("agentsdk.api", "Runner._paused_turns",
         "        return SimpleNamespace(started=partial(runs.paused_call_started, scope.run_id, owner=scope.owner),\n"
         "                               finished=partial(runs.paused_call_finished, scope.run_id, owner=scope.owner),\n"
         "                               # FR-202 (M59): a batch prepared, in the turn record\n"
         "                               prepared=partial(runs.turn_prepared, scope.run_id, owner=scope.owner))\n",
         "        return SimpleNamespace(started=partial(runs.paused_call_started, scope.run_id, owner=None),\n"
         "                               finished=partial(runs.paused_call_finished, scope.run_id, owner=None),\n"
         "                               prepared=partial(runs.turn_prepared, scope.run_id, owner=None))\n",
         "cover"),
    ]),
    "the started record": (ONCE, [
        ("agentsdk.loop", "AgentLoop._run_one",
         "                    await self._control.store(marks.started, index)\n", "                    pass\n"),
    ]),
    "the atomic pause write": (PAUSES, [
        # The interruptions in one transaction, the paused turn in another, three seconds later.
        ("agentsdk.postgres", "PostgresInterruptionStore.append_pause",
         "                stored = [self._interruption_inserted(conn, item, decision) for item, decision in pairs]\n"
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n",
         "                stored = [self._interruption_inserted(conn, item, decision) for item, decision in pairs]\n"
         "            __import__('time').sleep(3)\n"
         "            with conn.transaction():\n"
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n"),
    ]),  # re-keyed at M63 (NFR-65): the write gained FR-211's stages
    "the holder check on claim writes": (CLAIMS, [
        ("agentsdk.postgres", "_check_claim_lease", "    if lease is None:\n        return\n", "    return\n"),
    ]),
    "the claim lease's renewal": (CLAIMS, [
        ("agentsdk.postgres", "PostgresRunStore.renew_claims", "        if not held:\n            return set()\n",
         "        return set()\n"),
    ]),
    "the paused turn's record": (PAUSES, [
        ("agentsdk.postgres", "PostgresInterruptionStore.append_pause",
         "                _insert_paused_turn(conn, pairs[0][0].run_id, sequence_no, finished, prepared, stages=stages)\n",
         ""),  # re-keyed at M63 (NFR-65)
    ]),
    "the outcome-unknown rule": (ONCE, [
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
    "the spec and configuration comparison": (PAUSES, [
        ("agentsdk.api", "Runner._resume_mismatch", "        import json\n\n        def plain",
         "        return None\n        import json\n\n        def plain"),
    ]),
    "the WorkspaceLost rule": (EARLIER, [
        ("agentsdk.loop", "AgentLoop._continue_paused", '        lost = getattr(resumed, "workspace_lost", False)\n',
         "        lost = False\n"),
    ]),
    "the orphans' cancellation": (ONCE, [
        ("agentsdk.postgres", "PostgresRunStore.settle_resumed",
         "            for orphan in orphans:\n"
         "                _owned(conn, orphan, owner)\n"
         '                conn.execute(decide.format(only=""), (orphan,))\n'
         "                conn.execute(\"UPDATE runs SET status = 'cancelled', completed_at = now(), lease_expires_at = NULL\"\n"
         "                             \" WHERE run_id = %s AND owner = %s AND status = 'running'\", (orphan, owner))\n",
         ""),
    ]),
    "expiry by the database's clock": (TAKEN, [
        # Judged by this process's clock instead, which runs fast (_fast_clock).
        ("agentsdk.postgres", "PostgresRunStore.resume_state",
         'f"SELECT r.status, r.parent_run_id, r.owner, COALESCE(r.lease_expires_at > now(), false),"',
         'f"SELECT r.status, r.parent_run_id, r.owner, COALESCE(r.lease_expires_at > %s, false),"'),
        ("agentsdk.postgres", "PostgresRunStore.resume_state",
         "                (run_id, tenant_id, project_id)).fetchone()",
         "                (_fast_clock(), run_id, tenant_id, project_id)).fetchone()"),
        ("agentsdk.postgres", "_claim",
         '" AND (lease_expires_at < now() OR', '" AND (lease_expires_at < %s OR'),
        ("agentsdk.postgres", "_claim",
         "        (owner, lease_seconds, run_id, tenant_id, project_id, unleased)).fetchone()",
         "        (owner, lease_seconds, run_id, tenant_id, project_id, _fast_clock(), unleased)).fetchone()"),
    ]),
    "aclose()'s detach": (PAUSES, [
        ("agentsdk.api", "Runner.aclose", "            control.detach()\n", "            pass\n"),
    ]),
    "aclose()'s write suppression": (PAUSES, [
        ("agentsdk.handle", "RunControl.store",
         "        if self.detached:\n"
         "            # FR-193: a detached run writes nothing more; a write already begun is not recalled.\n"
         "            from .errors import RunLeaseLost\n\n"
         '            raise RunLeaseLost(self.run_id or "", None)\n', ""),
    ]),
    "the renewer dropping a detached run": (PAUSES, [
        ("agentsdk.api", "Runner.aclose",
         "            if control.detached and self._renewer is not None:\n"
         "                self._renewer.release(run_id)  # pre-review F2-3: its lease lapses, however long it takes to end\n",
         ""),
        # Its cover (DECISION-31fda5a4): the release as the run's task ends, as if that task outlived the detach.
        ("agentsdk.api", "Runner._drive",
         "            if self._renewer is not None:\n"
         "                self._renewer.release(scope.run_id)  # FR-191: before the run's task ends\n", "", "cover"),
    ]),
    "aclose()'s workspace exemption": (WORKSPACES, [
        ("agentsdk.workspace.manager", "WorkspaceManager.spare",
         "            if keep:  # a detached run's; a taken-over one's is left to the sweep's rule below\n"
         "                self.spared.add(handle.workspace_id)\n", ""),
        # Its cover (DECISION-31fda5a4): the closing sweep's keeping of a run another Runner may resume.
        ("agentsdk.workspace.manager", "WorkspaceManager.aclose",
         "            if handle.workspace_id in self.spared or (handle.workspace_id not in ours\n"
         '                                                      and handle.labels.get("agentsdk.run") in driven):\n',
         "            if handle.workspace_id in self.spared:\n", "cover"),
    ]),
    "the reaping exemption": (WORKSPACES, [
        ("agentsdk.postgres", "PostgresWorkspaceStore.resumable_runs", "        if not wanted:\n            return set()\n",
         "        return set()\n"),
    ]),
    "the tenancy predicate on listing and resuming": (TENANCY, [
        ("agentsdk.postgres", "PostgresRunStore.resume_state",
         'f" WHERE r.run_id = %s AND r.tenant_id = %s AND r.project_id = %s"',
         'f" WHERE r.run_id = %s AND %s::text IS NOT NULL AND %s::text IS NOT NULL"'),
        ("agentsdk.postgres", "PostgresInterruptionStore.interruptions",
         '                views = self._views(conn, "i.tenant_id = %s AND i.project_id = %s", (tenant_id, project_id), now)\n',
         '                views = self._views(conn, "%s::text IS NOT NULL AND %s::text IS NOT NULL", (tenant_id, project_id),'
         " now)\n"),
    ]),
    # DECISION-81d3a8a6: a resume charges its rebuilt budget nothing of what the run spent before.
    "the spend carried into the rebuilt budget": (SPEND, [
        ("agentsdk.api", "Runner._rebuilt",
         "                if config.budget_lease is not None:\n                    config.budget_lease.charge(usage, cost)\n",
         ""),
        ("agentsdk.api", "Runner._rebuilt",
         "                if config.budget_lease is not None:\n                    config.budget_lease.charge(None, cost)\n",
         ""),
    ]),
}
def _declined(response):
    """The model's answer, replaced by one that declines and calls nothing (DECISION-a7d6a1f5)."""
    from agentsdk.model import ModelResponse, StopReason
    from agentsdk.primitives import Message, Role

    return ModelResponse(message=Message(role=Role.ASSISTANT, content="I will not do that."),
                         stop_reason=StopReason.END_TURN, usage=response.usage)


# Not a subject: every process's model declines, so no subject happens at all.
DECLINES = "a model that does nothing"
EXTRA = {
    DECLINES: (PAUSES, [
        ("agentsdk.loop", "AgentLoop.run", "                        response = await self._model.send(request)\n",
         "                        response = _declined(await self._model.send(request))\n"),
    ]),
}

# DECISION-31fda5a4: those another safeguard always covers, removed with it; the cover named.
COVERED = {
    "the lease check before a call's step 6": "the run's other owned writes before step 6: events, paused-turn marks",
    "aclose()'s workspace exemption": "the closing sweep's keeping of a workspace whose run another Runner may resume",
    "the renewer dropping a detached run": "the release as the run's task ends",
}
# The clause of the check each covered subject's removal fails, which its cover's removal alone leaves
# holding (the control): its failure is the subject's, not the cover's.
CLAUSES = {
    "the lease check before a call's step 6": r"then fetched [1-9]|spawned [1-9]",
    "aclose()'s workspace exemption": r"aclose\(\) removed its paused run's workspace",
    "the renewer dropping a detached run": r"its lease ran [0-9.]+ s past its close",
    # Not covered: the clause its removal must fail, the runaway's spend past its ceiling.
    "the spend carried into the rebuilt budget": r"paused: \d+ tokens for \d+ calls, spent",
}
# Those whose check holds only on Docker, where a workspace outlives its process.
DOCKER_ONLY = {"the reaping exemption"}


def apply(monkeypatch, subject: str, *, cover_only: bool = False) -> None:
    """Takes `subject` away in this process, with its cover if it has one; `cover_only` takes only
    the cover away, the control that shows the subject itself is what the check then finds. Each
    function is rewritten once, with all its edits."""
    edits: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for module_name, name, old, new, *kind in (REMOVALS.get(subject) or EXTRA[subject])[1]:
        if cover_only and kind != ["cover"]:
            continue
        edits.setdefault((module_name, name), []).append((old, new))
    for (module_name, name), changes in edits.items():
        _rewrite(monkeypatch, module_name, name, changes)


def _rewrite(monkeypatch, module_name: str, name: str, changes: list[tuple[str, str]]) -> None:
    module = importlib.import_module(module_name)
    owner = module
    if "." in name:
        cls, name = name.split(".")
        owner = getattr(module, cls)
    function = inspect.unwrap(owner.__dict__[name] if isinstance(owner, type) else getattr(owner, name))
    source = inspect.getsource(function)  # matched as the file holds it, indented
    for old, new in changes:
        assert source.count(old) == 1, (module_name, name, old)
        source = source.replace(old, new)
    scope = dict(vars(module), _fast_clock=_fast_clock, _declined=_declined)
    exec(compile(textwrap.dedent(source), inspect.getsourcefile(function), "exec"), scope)  # noqa: S102
    monkeypatch.setattr(owner, name, scope[name])


COVER_ONLY = "cover-only:"


def launcher(subject: str, *, cover_only: bool = False) -> tuple[str, ...]:
    """The `python` example 48 starts its processes with, so each takes `subject` away first."""
    return (sys.executable, str(Path(__file__).resolve()), (COVER_ONLY if cover_only else "") + subject)


if __name__ == "__main__":
    import pytest

    sys.path.insert(0, str(REPO))
    chosen, script, *rest = sys.argv[1:]
    patcher = pytest.MonkeyPatch()
    apply(patcher, chosen.removeprefix(COVER_ONLY), cover_only=chosen.startswith(COVER_ONLY))
    sys.argv = [script, *rest]
    runpy.run_path(script, run_name="__main__")
