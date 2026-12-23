"""53 - Replay contention: runs of two tenancies, killed, recovered and abandoned across processes, each
rebuilt with no discrepancy and re-run with no divergence (Phase 6 increment 3's exit signal).

On PostgreSQL, general agents of two tenancies run in several processes on one store, as example 50
runs them -- offering no MCP tool -- their processes killed at random points and their runs recovered
or abandoned. Beside those random runs, each tenancy gets named runs: example 52's recorded kinds (a
plain run, tool turns with a parallel batch, stops by model-call and by workspace-command cost, a model
error, a cancelled run, calls refused at steps 1 to 3, approvals approved, rejected and standing, a
failed approval check, a workspace run), its compacted, recovered, abandoned and delegating runs (a run
killed at crash point (h), one killed after its compaction and before its next turn, one recovered with
its workspace lost, a stop that depends on a child's spend), and this example's own: a run whose output
schema is re-asked on both sides of a kill, a call whose `before_tool` hook rewrites its arguments, an
approval rejected before one approved, a plan run built as example 51 builds it and a run given a
caller's `budget_lease`, an MCP run, a run held running at a pending approval, and a delegating run held
while its child runs.

Once every process ends, another process rebuilds and re-runs every run while a writer process starts
further runs in a third tenancy of its own, removed by recorded ids at the end. The checks (FR-215),
each with a witness read from the store or a stand-in's own count:

  - every run's rebuild has no discrepancy, each rule examining a subject over the set; and one stored
    fact altered per rule, on purpose-built runs of each tenancy, is reported by the rule naming it;
  - every named re-runnable run re-runs with no divergence and its recorded end; each random run's
    re-run is refused with a reason FR-212 states, or has no divergence;
  - each change diverges at the turn and subject it first reaches, and no other run's re-run moves;
  - each `not recorded` condition, a running child, a plan, lease, MCP or running run, and an in-memory
    Runner are refused by their exact reason;
  - a rebuild or re-run writes nothing over the two tenancies and leaves every stand-in's count at zero,
    a re-run's result is refused by the telemetry exporter, and a control run makes every count rise;
  - a run still being written is rebuilt as one snapshot; nothing of one tenancy is rebuilt or re-run
    from the other.

Run it
  python scripts/53_replay_contention.py --offline                # in memory: what is refused
  python scripts/53_replay_contention.py --postgres               # PostgreSQL (DATABASE_URL), FakeProvider
  python scripts/53_replay_contention.py --postgres --docker      # the workspaces on DockerProvider
  python scripts/53_replay_contention.py --build MANIFEST         # the runs only, kept, and listed in MANIFEST
  python scripts/53_replay_contention.py --check MANIFEST         # the other process: rebuild and re-run them
  python scripts/53_replay_contention.py --remove MANIFEST        # remove them by their recorded ids

The models are scripted; no gateway is called.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import copyreg
import importlib.util
import io
import json
import os
import pickle
import random
import shutil
import subprocess
import sys
import tempfile
import types
import threading
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentsdk import Persistence, RunStatus, Runner  # noqa: E402
from agentsdk.budget import BudgetGovernor, BudgetPolicy  # noqa: E402
from agentsdk.builtin_tools import fetch_tool  # noqa: E402
from agentsdk.errors import RunNotFound, RunNotReplayable  # noqa: E402
from agentsdk.hooks import HookAction, HookOutcome  # noqa: E402
from agentsdk.model import ModelResponse, StopReason, Usage  # noqa: E402
from agentsdk.primitives import Message, Role  # noqa: E402
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec  # noqa: E402
from agentsdk.workspace import DockerProvider, FakeProvider  # noqa: E402


def _sibling(name: str, file: str):
    """An earlier example, loaded as a module: its runs, processes and checks are reused."""
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


EX52 = _sibling("example52", "52_replay.py")
EX51, EX49, EX17 = EX52.EX51, EX52.EX49, EX52.EX17
EX50 = _sibling("example50", "50_recovery_contention.py")
PROJECT = EX49.PROJECT  # example 50's runs are made in it too: one project, two tenancies
KILLED = 17
call = EX49.call
OBJECT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
REASK = "That answer did not match the required JSON schema"
# FR-212's refusals an unnamed run may meet: never `mcp`, since only the named MCP run names a server.
REASONS = ("child", "plan", "budget_lease", "not ended", "not recorded")
EX49.PLANS.update({
    "ex53-rewrite": [[call("once")]],
    "ex53-held": [[call("ask")]],
    "ex53-child": [[call("delegate_task", objective="child49: hold", files=[])]],
})


# --- example 50's processes, offering no MCP tool ------------------------------------------------------

def runner50(dsn, docker, port, work, *, stamp_idempotent=True, model=None, provider=None, persistence=None):
    """Example 50's Runner with no MCP server: its fetch, `stamp`, `ask` and `bulky`, its hooks and
    registry. `model`, `provider` and `persistence` stand in for its own at a re-run."""
    async def resolve(host, port_):
        return [EX50.PUBLIC]

    chosen = provider or (DockerProvider() if docker else FakeProvider(commands=EX50.fake_commands()))
    fetch = fetch_tool([EX50.HOST], _resolve=resolve, _connect=lambda ip, port_: ("127.0.0.1", port))
    held = Runner({"m": model or EX50.ScriptedModel(docker)}, tools=[fetch, *EX50.tools(stamp_idempotent)],
                  hook=EX50.Hooks(), model_registry=EX50.registry(), workspace_provider=chosen,
                  persistence=persistence or (None if dsn is None else Persistence.postgres(dsn, create_schema=False)),
                  lease_seconds=EX50.LEASE, max_concurrent_workspaces=2 * len(EX50.KILLED_KINDS))
    return held, chosen


def patch50() -> None:
    """Example 50 as this example runs it, in this process and in each process it starts: no MCP tool
    offered, so no `mcp` kind; its processes run this file, which patches them alike."""
    EX50.RECOVERED = tuple(k for k in EX50.RECOVERED if k != "mcp")
    EX50.KILLED_KINDS = (*EX50.RECOVERED, *EX50.ABANDONED)
    real = EX50.agent

    def agent(docker):
        found = real(docker)
        return replace(found, spec=replace(found.spec, tool_profile=tuple(
            t for t in found.spec.tool_profile if not t.startswith(f"{EX50.SERVER}__"))))

    EX50.agent, EX50.runner, EX50.__file__ = agent, runner50, __file__


# --- this example's own processes ----------------------------------------------------------------------

class Schema:
    """Answers each turn as `answers` says, counted by the assistant messages in its request; at turn
    `die`, this process is killed as the call is made."""

    def __init__(self, answers, die=None):
        self.answers, self.die = answers, die

    async def send(self, request):
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn == self.die:
            os._exit(KILLED)
        return ModelResponse(message=Message(role=Role.ASSISTANT, content=self.answers[min(turn, len(self.answers) - 1)]),
                             stop_reason=StopReason.END_TURN, usage=Usage(5, 1, 6))


def schema_runner(dsn, model) -> Runner:
    """Example 52's tools and hooks, so the tools sent are those its re-run's Runner sends."""
    return Runner({"m": model}, tools=EX52.tools(), hook=EX49.Hooks(), model_registry=EX49.registry(),
                  persistence=Persistence.postgres(dsn, create_schema=False), lease_seconds=EX49.LEASE)


async def schema_owner(tenant: str) -> int:
    """Its first answer is not JSON and is re-asked; this process is killed as the re-ask's call is made."""
    held = schema_runner(os.environ["DATABASE_URL"], Schema(["not json"], die=1))
    handle = await held.start(EX52.spec_of(), EX52.task("ex52-plain"), EX52.cfg(tenant, output_schema=OBJECT))
    print(f"RUN {handle.run_id}", flush=True)
    await handle.result()
    return 0


async def holder(tenant: str, log: str) -> int:
    """A delegating run and its child, both running: this process exits once the child's row exists, so
    neither ends -- a Runner closed in-process would cancel them both."""
    dsn = os.environ["DATABASE_URL"]
    EX49._logging(log)  # its hooks log each call
    spec, general = EX52.agent66()
    holding = Runner({"m": HoldsChild()}, tools=EX49.tools(), hook=EX49.Hooks(), model_registry=EX49.registry(),
                     workspace_provider=EX49.provider(False), persistence=Persistence.postgres(dsn, create_schema=False),
                     lease_seconds=EX49.LEASE)
    await holding.__aenter__()
    handle = await holding.start(spec, EX52.task("ex53-child"), EX52.config66(general, tenant, "child"))
    child = await EX50._need(lambda: EX51._rows(dsn, "SELECT run_id::text FROM runs WHERE parent_run_id = %s",
                                                handle.run_id), 60, "its child")
    await asyncio.sleep(1)  # the child's first writes made
    print(f"RUN {handle.run_id} {child[0][0]}", flush=True)
    os._exit(KILLED)


async def writer(tenant: str, stop: str) -> int:
    """Starts plain runs in its own tenancy until `stop` exists, naming each as it is written."""
    held = schema_runner(os.environ["DATABASE_URL"], EX49.ScriptedModel())
    async with held:
        while not Path(stop).exists():
            done = await held.run(EX52.spec_of(), EX52.task("ex52-plain"), EX52.cfg(tenant))
            print(f"WROTE {done.run_id}", flush=True)
            await asyncio.sleep(0.2)
    return 0


class Rewrites(EX49.Hooks):
    """Example 49's hooks, and a `before_tool` that rewrites every call of `once`: as the run was made
    and as it is re-run."""

    def before_tool(self, tool_call):
        super().before_tool(tool_call)
        if tool_call.name == "once":
            return HookOutcome(action=HookAction.MODIFY, replacement=replace(
                tool_call, arguments={**tool_call.arguments, "note": "rewritten"}))
        return HookOutcome()


class HoldsChild:
    """Example 49's model, whose child never answers: its parent stays running while its child runs."""

    def __init__(self):
        self.inner = EX49.ScriptedModel()

    async def send(self, request):
        if "child49: hold" in "\n".join(m.content or "" for m in request.messages) and \
                "ex49:" not in "\n".join(m.content or "" for m in request.messages):
            await asyncio.sleep(3600)
        return await self.inner.send(request)


# --- the build ----------------------------------------------------------------------------------------

def _proxy(items: dict) -> types.MappingProxyType:
    return types.MappingProxyType(items)


copyreg.pickle(types.MappingProxyType, lambda m: (_proxy, (dict(m),)))  # specs hold read-only mappings


def _encoded(obj) -> str:
    return base64.b64encode(pickle.dumps(obj)).decode()


def _decoded(text: str):
    return pickle.loads(base64.b64decode(text))  # this example's own manifest, written by its build


async def _schema_run(dsn, tenant) -> tuple[str, tuple[bool, str]]:
    """Re-asked on both sides of a kill: its first answer re-asked, killed in the re-ask's call, and its
    recovery's first answer re-asked again -- the count reset at the resume -- before a valid one."""
    done = await asyncio.to_thread(subprocess.run, [sys.executable, __file__, "--schema-owner", tenant],
                                   capture_output=True, text=True, timeout=300, env=dict(os.environ, DATABASE_URL=dsn))
    run_id = next((line.split()[1] for line in done.stdout.splitlines() if line.startswith("RUN ")), None)
    if done.returncode != KILLED or run_id is None or not await EX49._lapsed(dsn, run_id):
        raise RuntimeError(f"not killed and lapsed: exit {done.returncode}: {(done.stdout + done.stderr)[-300:]}")
    resumer = schema_runner(dsn, Schema(["not json", "not json", '{"n": 1}']))
    async with resumer:
        handle = await resumer.resume(run_id, EX52.spec_of(), EX52.cfg(tenant, output_schema=OBJECT))
        result = await handle.result()
    asked = EX51._rows(dsn, "SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content LIKE %s",
                       run_id, REASK + "%")[0][0]
    kinds = EX52._kinds(dsn, run_id)
    resumed = kinds.index("RunResumed") if "RunResumed" in kinds else -1
    calls_before = kinds[:resumed].count("ModelCalled")
    ok = (result.status is RunStatus.COMPLETED and asked == 2 and kinds.count("RunResumed") == 1
          and calls_before == 1 and kinds.count("ModelCalled") == 3)
    return run_id, (ok, f"{result.status.value}; {asked} re-asks, {kinds.count('RunResumed')} RunResumed, "
                        f"{calls_before} model call before it, {kinds.count('ModelCalled')} in all")


async def _named_own(dsn, docker, tenant, log, ledger) -> list[dict]:
    """This example's own named runs in `tenant`."""
    named = []

    def add(kind, run_id, spec, config, expect, witness, runner_="ex52"):
        named.append({"tenant": tenant, "kind": kind, "run_id": run_id, "spec": _encoded(spec),
                      "config": _encoded(config), "expect": expect, "witness": list(witness), "runner": runner_})

    rewriting = EX52.runner(dsn, docker, log, hook=Rewrites())
    async with rewriting:
        done = await rewriting.run(EX52.spec_of("once"), EX52.task("ex53-rewrite"), EX52.cfg(tenant))
    # The record holds the rewritten call: re-run without the rewriting hook, it diverges at that call's hash.
    plain = EX52.runner(dsn, docker, log)
    async with plain:
        unhooked = await plain.replay(done.run_id, EX52.spec_of("once"), EX52.cfg(tenant))
    found = None if unhooked.divergence is None else (unhooked.divergence.turn, unhooked.divergence.subject)
    add("a call whose before_tool hook rewrites its arguments", done.run_id, EX52.spec_of("once"), EX52.cfg(tenant),
        "rerun", (done.status is RunStatus.COMPLETED and found == (1, "call"),
                  f"{done.status.value}; re-run without the hook diverged at {found}"), "rewrite")

    run_id, witness = await _schema_run(dsn, tenant)
    add("a run with an output schema re-asked on both sides of a kill", run_id, EX52.spec_of(),
        EX52.cfg(tenant, output_schema=OBJECT), "rerun", witness, "schema")
    ledger.record()

    # A plan run as example 51 builds it; a run given a caller's lease as example 52 builds one.
    orchestrator = EX17.an_orchestrator("worker:scripted")
    planner = Runner({"planner": EX17.ScriptedPlanner(), "worker": EX17.ScriptedWorker()},
                     tools=[orchestrator.tool, *EX17.TOOLS], persistence=Persistence.postgres(dsn, create_schema=False))
    async with planner:
        with contextlib.redirect_stdout(io.StringIO()):
            planned = await planner.run(orchestrator.agent, "Release the new version.",
                                        orchestrator.config(tenant_id=tenant, project_id=PROJECT,
                                                            model_override="planner:scripted", max_turns=6))
    add("a plan run", planned.run_id, EX52.spec_of(), EX52.cfg(tenant), "plan",
        (planned.status is RunStatus.COMPLETED, planned.status.value))
    ledger.record()
    live = EX52.runner(dsn, docker, log)
    async with live:
        lease = BudgetGovernor(BudgetPolicy(run_ceiling_usd=Decimal("1")), EX52._plan()).lease("a")
        leased = await live.run(EX52.spec_of(), EX52.task("ex52-plain"), EX52.cfg(tenant, budget_lease=lease))
        add("a run given a caller's budget_lease", leased.run_id, EX52.spec_of(), EX52.cfg(tenant), "budget_lease",
            (leased.status is RunStatus.COMPLETED, leased.status.value))

        mcp = EX52.spec_of(f"{EX49.SERVER}__stamp")
        done = await live.run(mcp, EX52.task("ex51-mcp"), EX52.cfg(tenant))
        stamped = [p.get("name") for p in EX49._events(dsn, done.run_id, "ToolCalled")]
        # Re-run with a spec naming no server: the refusal is the record's, not the caller's (FR-212).
        add("an MCP run", done.run_id, EX52.spec_of(), EX52.cfg(tenant), "mcp",
            (done.status is RunStatus.COMPLETED and stamped == [f"{EX49.SERVER}__stamp"], f"{done.status.value} {stamped}"))

        # Its first call rejected: the stored stage `approval` with its decision, compared where the
        # approval comparison's interrupted branch reads it.
        handle = await live.start(EX52.spec_of("ask"), EX52.task("ex52-approvals"), EX52.cfg(tenant))
        done = await asyncio.wait_for(EX52._decide(live, handle, tenant, "reject", "approve"), 120)
        errors = EX52._errors(done)
        add("an approval rejected, then one approved", done.run_id, EX52.spec_of("ask"), EX52.cfg(tenant), "rerun",
            (done.status is RunStatus.COMPLETED and errors == ["ToolApprovalRejected", None], f"{errors}"))

        handle = await live.start(EX52.spec_of("ask"), EX52.task("ex53-held"), EX52.cfg(tenant))
        pending = await EX50._need(lambda: EX50._pending(dsn, handle.run_id), 60, "its approval asked")
        add("a run held running at a pending approval", handle.run_id, EX52.spec_of("ask"), EX52.cfg(tenant),
            "not ended", (bool(pending), f"{len(pending)} pending"))
    with contextlib.suppress(Exception):  # left running as its Runner closed: its handle's end retrieved
        await asyncio.wait_for(handle.result(), 10)
    ledger.record()

    spec, general = EX52.agent66()
    delegating = EX52.config66(general, tenant, "child")
    done = await asyncio.to_thread(subprocess.run, [sys.executable, __file__, "--holder", tenant, str(log)],
                                   capture_output=True, text=True, timeout=300, env=dict(os.environ, DATABASE_URL=dsn))
    ids = next((line.split()[1:] for line in done.stdout.splitlines() if line.startswith("RUN ")), None)
    if done.returncode != KILLED or not ids:
        raise RuntimeError(f"the holder: exit {done.returncode}: {(done.stdout + done.stderr)[-300:]}")
    parent, child = ids
    statuses = dict(EX51._rows(dsn, "SELECT run_id::text, status FROM runs WHERE run_id = ANY(%s::uuid[])", [parent, child]))
    held = (statuses.get(parent), statuses.get(child)) == ("running", "running")
    add("a delegating run's child, running", child, spec, delegating, "child", (held, f"{statuses}"))
    add("a delegating run held while its child runs", parent, spec, delegating, "not ended", (held, f"{statuses}"))
    ledger.record()
    return named


async def build_tenancy(dsn, docker, tenant, work, ledger) -> tuple[list[dict], list]:
    """Every named run of one tenancy: example 52's, its M66 runs, and this example's own."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    named, failed = [], []
    log = EX49._logging(str(work / f"{tenant}.jsonl"))
    Path(log).touch()
    EX52.COUNTS = EX52.Counts(log, InMemorySpanExporter())
    shared = EX52.Provider(DockerProvider() if docker else FakeProvider(commands={"python": EX52._burn}))
    live = EX52.runner(dsn, docker, log, shared=shared)
    again = EX52.runner(dsn, docker, log, shared=shared)
    EX52.SHARED.update(live=live, again=again)
    # FR-127: the MCP run's tool accepted as an application accepts it -- read from the server, no run
    # made -- so no run but the named MCP run names an MCP server (FR-215).
    acceptor = EX49.runner(dsn, docker, log)
    async with acceptor:
        blocked = await acceptor.mcp_blocked(tenant, PROJECT, EX49.SERVER)
        await acceptor.accept_tools(tenant, PROJECT, EX49.SERVER, [b.tool_hash for b in blocked if b.kind == "tool"],
                                    principal=EX49.APPROVER)
    async with live, again:
        runs, early, call_cost = await EX52.recorded_runs(docker, tenant, live, again, EX52.Replays(dsn))
    ledger.record()
    for kind, run_id, spec, config, witness in runs:
        named.append({"tenant": tenant, "kind": kind, "run_id": run_id, "spec": _encoded(spec),
                      "config": _encoded(config), "expect": "rerun", "witness": list(witness), "runner": "ex52"})
    shared66 = EX52.Provider(EX49.provider(False))
    try:
        runs, lost = await EX52.recovered_runs(dsn, work, tenant, ledger, shared66)
    finally:
        EX49._logging(log)
    failed += lost
    for kind, run_id, spec, config, witness in runs:
        named.append({"tenant": tenant, "kind": kind, "run_id": run_id, "spec": _encoded(spec),
                      "config": _encoded(config), "expect": "rerun", "witness": list(witness), "runner": "ex52"})
    try:
        named += await _named_own(dsn, docker, tenant, log, ledger)
    except Exception as exc:  # noqa: BLE001 - reported, the rest still built
        failed.append(("built: this example's own named runs", False, f"{type(exc).__name__}: {exc}"[:300]))
    ledger.record()
    return named, failed


# Every named run each tenancy must hold, and what is expected of it: the check reads this, never the
# manifest's own list, so a named run missing is a failure, not an unnamed run.
NAMED = {
    **{kind: "rerun" for kind in (
        "a plain run", "tool turns with a parallel batch", "a run stopped by its model calls' cost",
        "a run failed by a model error", "a cancelled run", "calls refused at steps 1, 2 and 3",
        "an approval approved and one rejected", "a standing decision", "a failed approval check",
        "a run cancelled with a later call needing approval unprepared", "a workspace run",
        "a run stopped by a workspace command's cost", "a compacted run", "a delegating run",
        "a run whose budget stop depends on its child's spend",
        *(f"a run recovered at crash point {point}" for point in (
            "model-call", "after-assistant", "preparing", "paused", "pause-unwritten", "not-idempotent",
            "idempotent", "parallel", "between-batches", "all-finished", "between-turns", "child", "final",
            "recovering")),
        "a run killed at crash point (h), its compaction cut off",
        "a run recovered with its workspace lost, a call of its turn needing approval",
        "a run killed after its compaction, before its next turn", "an abandoned run",
        "a call whose before_tool hook rewrites its arguments",
        "a run with an output schema re-asked on both sides of a kill", "an approval rejected, then one approved")},
    "a plan run": "plan", "a run given a caller's budget_lease": "budget_lease", "an MCP run": "mcp",
    "a run held running at a pending approval": "not ended", "a delegating run's child, running": "child",
    "a delegating run held while its child runs": "not ended",
}


def _every_named(m) -> tuple:
    found = {(n["tenant"], n["kind"]): n["expect"] for n in m["named"]}
    wanted = {(t, kind): expect for t in m["tenants"] for kind, expect in NAMED.items()}
    missing = sorted(f"{kind} ({t[-5:]})" for (t, kind), expect in wanted.items() if found.get((t, kind)) != expect)
    extra = sorted(f"{kind} ({t[-5:]})" for (t, kind) in found if (t, kind) not in wanted)
    return (f"each tenancy holds every named run FR-215 lists ({len(NAMED)} each), as expected of it",
            not missing and not extra and len(m["named"]) == len(wanted), f"missing {missing[:3]}; extra {extra[:3]}")


KILLED_CHECKS = ("every owner process started its run", "every run killed was recovered by exactly one process")


def _random_checks(found) -> list:
    """Example 50's own checks of its random runs, each failure a failure of the build. The two that
    witness its processes killed and their runs recovered or abandoned must pass; another its random
    draw left unexercised is shown, not failed."""
    failed = []
    for label, passed, why in found:
        if passed is None and not label.startswith(KILLED_CHECKS):
            print(f"[SKIP] example 50: {label} -- {why}")
        elif not passed:
            failed.append((f"built: example 50: {label}", False, f"{why}"[:300]))
    if not any(label.startswith(KILLED_CHECKS[1]) for label, _, _ in found):
        failed.append(("built: example 50's random runs killed, recovered or abandoned", None, "never checked"))
    return failed


async def build(dsn: str, docker: bool, seed: int | None, manifest: Path) -> list:
    """The runs: example 50's random runs in both tenancies, then each tenancy's named runs. Written to
    `manifest`; nothing removed."""
    base = f"SYN-ex53-{uuid.uuid4().hex[:8]}"
    tenants = [base, f"{base}-other"]
    work = Path(tempfile.mkdtemp(prefix="ex53-"))
    Persistence.postgres(dsn, create_schema=True)
    ledger = EX51.Ledger(dsn, tenants)
    failed, named = [], []
    record = {"tenants": tenants, "project": PROJECT, "docker": docker, "work": str(work), "named": named,
              "ids": ledger.ids, "seed": seed}
    try:
        patch50()
        work50 = tempfile.mkdtemp(prefix="ex53-50-")
        record["work50"] = work50
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                found = await EX50._postgres(dsn, docker, seed, (sys.executable,), tuple(tenants), True, False,
                                             work50, project=PROJECT)
            failed += _random_checks(found)
        except Exception as exc:  # noqa: BLE001 - reported; its runs are kept
            failed.append(("built: example 50's random runs", False, f"{type(exc).__name__}: {exc}"[:300]))
        record["random"] = ledger.record()
        if not record["random"]:
            failed.append(("built: example 50's random runs", False, "none written"))
        EX52._count_children()
        for tenant in tenants:
            got, lost = await build_tenancy(dsn, docker, tenant, work, ledger)
            named += got
            failed += lost
    finally:
        ledger.record()
        manifest.write_text(json.dumps({**record, "failed": failed}), encoding="utf-8")
    return failed


# --- the check: another process -------------------------------------------------------------------------

def scoped_counts(dsn, tenants, project):
    """Every table's rows over the two re-run tenancies -- by tenant, `claim_leases` by example 50's
    fetch key prefix, the tables with no tenant whole -- so the writer's tenancy, written meanwhile, is
    not counted."""
    import psycopg

    prefixes = [json.dumps(["fetch", t], ensure_ascii=False, separators=(",", ":"))[:-1] + "," for t in tenants]

    def counts(_dsn=None):
        with psycopg.connect(dsn, autocommit=True) as conn:
            tables = [r[0] for r in conn.execute(
                "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema() AND"
                " column_name = 'tenant_id' ORDER BY table_name")]
            found = {t: conn.execute(f'SELECT count(*) FROM "{t}" WHERE tenant_id = ANY(%s)', (tenants,)).fetchone()[0]
                     for t in tables}
            found["claim_leases"] = conn.execute(
                "SELECT count(*) FROM claim_leases WHERE EXISTS (SELECT 1 FROM unnest(%s::text[]) p WHERE"
                " starts_with(lock_key, p))", (prefixes,)).fetchone()[0]
            # No tenant: all of it. Declared (owner 2026-12-21): another writer to these tables on a shared
            # database during a check fails it falsely; it can never make one pass.
            for table in ("claim_citations", "model_registry", "schema_migrations"):
                found[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        return found
    return counts


class Counts53(EX52.Counts):
    """Example 52's counts, and example 50's tools beside example 49's."""

    def __init__(self, log, spans, work50) -> None:
        super().__init__(log, spans)
        self.work50 = work50

    def snapshot(self) -> dict[str, int]:
        found = super().snapshot()
        found["tool"] += sum(1 for e in EX50._logs(self.work50) if "tool" in e)
        return found


class Model50:
    """Example 50's scripted model, counted."""

    def __init__(self, docker):
        self.inner = EX50.ScriptedModel(docker)

    async def send(self, request):
        EX52.COUNTS.model += 1
        return await self.inner.send(request)


def counted50(dsn, docker, shared):
    persistence = EX52.Stored(dsn=dsn, runs=EX52.Store(dsn), _sessions=Persistence.postgres(dsn, create_schema=False)._sessions)
    held, _ = runner50(dsn, docker, 0, "", model=Model50(docker), provider=shared, persistence=persistence)
    return held


def _first_task(dsn, run_id) -> str:
    found = EX51._rows(dsn, "SELECT content FROM messages WHERE run_id = %s AND role = 'user' ORDER BY sequence_no"
                            " LIMIT 1", run_id)
    return (found[0][0] or "") if found else ""


def _unnamed(dsn, run_id, tenant, docker):
    """(runner kind, spec, config) for a run the example did not name: example 50's, by its task's kind,
    or another's."""
    words = _first_task(dsn, run_id).split()
    if words and words[0] in ("ex50", "note50", "child50"):
        kind = words[1] if words[0] == "ex50" else "probe"
        agent = EX50.agent(docker)
        return "ex50", agent.spec, agent.config(tenant, PROJECT, kind)
    spec, general = EX52.agent66()  # example 49's general agent, naming no MCP server
    return "ex52", spec, EX49.config(general, tenant, "final")


def _recorded_end(dsn, run_id):
    found = EX51._rows(dsn, "SELECT payload FROM run_events WHERE run_id = %s AND event_type IN ('RunCompleted',"
                            " 'RunFailed', 'RunCancelled') ORDER BY sequence_no DESC LIMIT 1", run_id)
    payload = found[0][0] if found else {}
    return payload.get("status"), payload.get("reason")


async def check(manifest: Path) -> list:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentsdk.telemetry import OpenTelemetryExporter

    m = json.loads(manifest.read_text(encoding="utf-8"))
    dsn = os.environ["DATABASE_URL"]
    tenants, docker = m["tenants"], m["docker"]
    checks: list = [tuple(f) for f in m.get("failed", [])]
    checks.append(_every_named(m))
    patch50()
    EX51._counts = scoped_counts(dsn, tenants, PROJECT)  # every count below: the two tenancies only
    work = Path(tempfile.mkdtemp(prefix="ex53-check-"))
    log = EX49._logging(str(work / "check.jsonl"))
    Path(log).touch()
    (work / "50").mkdir()
    EX50.STATE["work"] = str(work / "50")  # example 50's tools and hooks record here, apart from example 49's
    spans = InMemorySpanExporter()
    tracer = TracerProvider(shutdown_on_exit=False)
    tracer.add_span_processor(SimpleSpanProcessor(spans))
    exporter = OpenTelemetryExporter(tracer)
    EX52.COUNTS = Counts53(log, spans, str(work / "50"))
    EX52._count_children()
    shared = EX52.Provider(DockerProvider() if docker else FakeProvider(commands={"python": EX52._burn}))
    third = _third(tenants)
    stop = work / "stop"
    writer_ = subprocess.Popen([sys.executable, __file__, "--writer", third, str(stop)], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, env=dict(os.environ, DATABASE_URL=dsn))
    ledger = EX51.Ledger(dsn, tenants)
    ledger.ids = list(m["ids"])
    replays = EX52.Replays(dsn)
    again = EX52.runner(dsn, docker, log, shared=shared)
    again50 = counted50(dsn, docker, shared)
    rewriting = EX52.runner(dsn, docker, log, hook=Rewrites(), shared=shared)
    EX52.SHARED.update(again=again, live=again)
    runners = {"ex52": again, "schema": again, "rewrite": rewriting, "ex50": again50}
    exported = []

    async def rerun(kind, run_id, spec, config):
        result = await replays(runners[kind], run_id, spec, config)
        try:
            exporter.export(result)
            exported.append("exported")
        except TypeError:
            pass
        return result

    try:
        async with again, again50, rewriting:
            checks += await _rebuilds(dsn, m, ledger, again, docker)
            checks += await _reruns(dsn, m, rerun, docker)
            checks += await _refusals(dsn, m, replays, runners)
            checks += await _changes(dsn, m, replays, docker, log, shared)
            checks += await _altered(dsn, m, ledger, replays, again)
            checks += await _tenancy(dsn, m, ledger, replays, again)
            checks.append(("the telemetry exporter refuses every re-run's result: nothing exported",
                           None if replays.done == 0 else not exported,
                           f"{replays.done} re-runs; exported {len(exported)}"))
            checks.append(("every re-run left every stand-in's count unchanged (a refusing store counts its refusals)",
                           None if replays.done == 0 else not replays.moved,
                           f"{replays.done} re-runs; moved {replays.moved[:3]}"))
            checks.append(("a re-run writes nothing: the two tenancies' rows unchanged around every re-run",
                           None if replays.done == 0 else not replays.changed,
                           f"{replays.done} re-runs; changed {replays.changed[:3]}"))
            checks.append(("a rebuild writes nothing: the two tenancies' rows unchanged around every rebuild",
                           None if ledger.rebuilds == 0 else not ledger.changed,
                           f"{ledger.rebuilds} rebuilds; changed {ledger.changed[:3]}"))
            checks += await _control(dsn, m, docker, log, shared, exporter, ledger, again50)
    finally:
        stop.touch()
        out, _ = await asyncio.to_thread(writer_.communicate, timeout=120)
        written = [line.split()[1] for line in out.splitlines() if line.startswith("WROTE ")]
        EX51._remove(dsn, written, [])
        left = EX51._left(dsn, [third])
        checks.append(("the writer's tenancy wrote runs meanwhile, every one removed by its recorded id",
                       bool(written) and not left, f"{len(written)} written; left {left}"))
        exporter.shutdown(10)
        # The checked set never changes: its own runs -- the control runs, a child, the snapshot's -- removed
        # by their ids. What a killed check leaves, --remove removes with the tenancies.
        # Example 51's remover drops artifacts only by tenancy; these are dropped by their source run first.
        made = [i for i in ledger.ids if i not in m["ids"]]
        try:
            for table in ("artifacts", "source_versions"):
                EX51._rows(dsn, f"DELETE FROM {table} WHERE source_run = ANY(%s::uuid[])", made)
            EX51._remove(dsn, made, [])
            kept = EX51._rows(dsn, "SELECT count(*) FROM runs WHERE run_id = ANY(%s::uuid[])", made)[0][0]
            said = f"{len(made)} made, {kept} kept"
        except Exception as exc:  # noqa: BLE001 - recorded as the failure; --remove removes them with the tenancies
            kept, said = None, f"{len(made)} made, removal raised {type(exc).__name__}"
        checks.append(("the check's own runs -- the control runs, a child, the snapshot's -- removed by their ids",
                       bool(made) and kept == 0, said))
        shutil.rmtree(work, ignore_errors=True)
    return checks


async def _rebuilds(dsn, m, ledger, reader, docker) -> list:
    """Every run of the two tenancies rebuilt with no discrepancy; every rule examining a subject."""
    checks, examined, bad = [], {rule: 0 for rule in EX51.RULES}, []
    for run_id in m["ids"]:
        tenant = EX51._rows(dsn, "SELECT tenant_id FROM runs WHERE run_id = %s", run_id)[0][0]
        try:
            report = (await ledger.rebuild(reader, run_id, tenant)).check()
        except Exception as exc:  # noqa: BLE001 - not rebuilt: fails the check
            bad.append((run_id, f"raised {type(exc).__name__}"))
            continue
        for rule, count in report.examined.items():
            examined[rule] = examined.get(rule, 0) + count
        if report.discrepancies:
            bad.append((run_id, [(d.subject, d.expected, d.found) for d in report.discrepancies][:3]))
    checks.append((f"every run of the two tenancies rebuilt with no discrepancy ({len(m['ids'])} runs)",
                   not bad if m["ids"] else None, f"{len(bad)} with discrepancies: {bad[:3]}"))
    checks.append(("over the set, every rule examined at least one subject",
                   all(examined.get(rule, 0) > 0 for rule in EX51.RULES) if m["ids"] else None, f"examined {examined}"))
    return checks


async def _refused(replays, again, run_id, spec, config) -> str:
    """Example 52's: the refusal's reason, or what the re-run returned -- and any other raise by its type,
    so a check whose subject is taken away fails instead of ending the process."""
    try:
        return await EX52._refused(replays, again, run_id, spec, config)
    except Exception as exc:  # noqa: BLE001 - named, and fails its check
        return f"raised {type(exc).__name__}"


async def _reruns(dsn, m, rerun, docker) -> list:
    """Each named re-runnable run with no divergence and its recorded end; each random run refused as
    FR-212 states or with no divergence."""
    checks, named = [], {n["run_id"] for n in m["named"]}
    runnable = [n for n in m["named"] if n["expect"] == "rerun"]
    done = 0
    for n in runnable:
        ok, why = n["witness"]
        try:
            result = await rerun(n["runner"], n["run_id"], _decoded(n["spec"]), _decoded(n["config"]))
        except Exception as exc:  # noqa: BLE001 - a refusal of a named run fails its check
            checks.append((f"re-run, no divergence, its recorded end: {n['kind']} ({n['tenant'][-5:]})", False,
                           f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"[:300]))
            continue
        done += 1
        end = _recorded_end(dsn, n["run_id"])
        checks.append((f"re-run, no divergence, its recorded end: {n['kind']} ({n['tenant'][-5:]})",
                       ok and result.divergence is None and (result.status.value, result.reason) == end,
                       f"recorded {end}; re-run {EX52._end(result)}; {why}"))
    checks.append(("the named runs re-run number at least those named re-runnable", done >= len(runnable) > 0,
                   f"{done} of {len(runnable)}"))
    refused, same, other = {}, 0, []
    for run_id in [i for i in m["ids"] if i not in named]:  # example 50's, its probes, children and plan nodes
        tenant = EX51._rows(dsn, "SELECT tenant_id FROM runs WHERE run_id = %s", run_id)[0][0]
        kind, spec, config = _unnamed(dsn, run_id, tenant, docker)
        try:
            result = await rerun(kind, run_id, spec, config)
        except RunNotReplayable as exc:
            refused[exc.reason] = refused.get(exc.reason, 0) + 1
            if exc.reason not in REASONS:
                other.append(exc.reason)
            continue
        except Exception as exc:  # noqa: BLE001 - neither refused nor re-run: fails the check
            other.append(f"{_first_task(dsn, run_id)[:30]}: raised {type(exc).__name__}")
            continue
        if result.divergence is None:
            same += 1
        else:
            other.append(f"{_first_task(dsn, run_id)[:30]}: {EX52._end(result)}")
    checks.append(("each run not named -- example 50's random runs, probes, children and plan nodes -- is refused"
                   " by a reason FR-212 states, or re-runs with no divergence",
                   not other and (same + sum(refused.values())) > 0,
                   f"{same} with no divergence, refused {refused}; otherwise {other[:3]}"))
    return checks


async def _refusals(dsn, m, replays, runners) -> list:
    """Each named run that cannot be re-run, refused by its exact reason, before anything runs; and an
    in-memory Runner's rebuild and re-run."""
    checks = []
    for n in [n for n in m["named"] if n["expect"] != "rerun"]:
        ok, why = n["witness"]  # the run is what it is named: a plan, a lease, an MCP call, held running
        said = await _refused(replays, runners["ex52"], n["run_id"], _decoded(n["spec"]), _decoded(n["config"]))
        checks.append((f"refused `{n['expect']}`: {n['kind']} ({n['tenant'][-5:]})", ok and said == n["expect"],
                       f"{said}; {why}"))
    held = Runner({"m": EX49.ScriptedModel()}, tools=EX49.tools(), model_registry=EX49.registry())
    run_id = str(uuid.uuid4())
    said = []
    async with held:
        for step in (lambda: held.reconstruct(run_id, m["tenants"][0], PROJECT),
                     lambda: held.replay(run_id, EX52.spec_of(), EX52.cfg(m["tenants"][0]))):
            try:
                await step()
                said.append("not refused")
            except RunNotReplayable as exc:
                said.append(exc.reason)
            except Exception as exc:  # noqa: BLE001 - not the refusal: fails the check
                said.append(f"raised {type(exc).__name__}")
    checks.append(("an in-memory Runner's reconstruct and replay raise RunNotReplayable('in-memory store')",
                   said == ["in-memory store"] * 2, f"{said}"))
    return checks


def _not_recorded(dsn):
    """Each `not recorded` condition, made on a run built for it."""
    def sql(text):
        return lambda run_id: EX51._rows(dsn, text, run_id)

    return [
        ("a model_answers row deleted", "ex52-plain", (), sql("DELETE FROM model_answers WHERE run_id = %s")),
        ("a null event_seq", "ex52-plain", (), sql("UPDATE model_answers SET event_seq = NULL WHERE run_id = %s")),
        # Every turn keeps its joined answer; one more row, its event_seq null, joins none.
        ("a null event_seq beside every turn's own answer", "ex52-plain", (), sql(
            "INSERT INTO model_answers (run_id, tenant_id, project_id, ordinal, event_seq, message_seq, turn, purpose,"
            " request_hash, stop_reason, usage, cost_usd, message, structured_output) SELECT run_id, tenant_id,"
            " project_id, ordinal + 1000, NULL, message_seq, turn, purpose, request_hash, stop_reason, usage, cost_usd,"
            " message, structured_output FROM model_answers WHERE run_id = %s")),
        ("a null request_hash", "ex52-plain", (), sql("UPDATE model_answers SET request_hash = NULL WHERE run_id = %s")),
        ("a result's stage removed", "ex51-two", ("quick_a", "quick_b"),
         lambda run_id: EX51._rows(dsn, "UPDATE messages SET tool_results = jsonb_set(tool_results, '{0}',"
                                        " (tool_results->0) - 'stage') WHERE run_id = %s AND role = 'tool'", run_id)),
        ("the terminal event removed", "ex52-plain", (),
         sql("DELETE FROM run_events WHERE run_id = %s AND event_type = 'RunCompleted'")),
    ]


async def _altered(dsn, m, ledger, replays, again) -> list:
    """One stored fact altered per rule, in place, on runs built for it in each tenancy and deleted by
    their ids after (example 51's); each `not recorded` condition likewise; the snapshot barrier."""
    checks = []
    for tenant in m["tenants"]:
        tenants = ledger.tenants
        ledger.tenants = [tenant, *(t for t in tenants if t != tenant)]  # its rebuilds read tenants[0]
        try:
            found = await EX51.alterations(dsn, ledger, tenant, again)
        finally:
            ledger.tenants = tenants
        checks += [(f"{label} ({tenant[-5:]})", ok, why) for label, ok, why in found]
        simple = EX51.simple(dsn)
        async with simple:
            for fact, plan, profile, change in _not_recorded(dsn):
                done = await simple.run(EX51.spec_of(*profile), EX51.task(plan), EX51.cfg(tenant))
                ledger.record()
                change(done.run_id)
                said = await _refused(replays, again, done.run_id, EX52.spec_of(*profile), EX52.cfg(tenant))
                checks.append((f"refused `not recorded`: {fact} ({tenant[-5:]})", said == "not recorded", said))
                EX51._remove(dsn, [done.run_id], [])
    checks += await EX51.snapshot(dsn, ledger, m["tenants"][0], again)
    return checks


async def _tenancy(dsn, m, ledger, replays, again) -> list:
    """NFR-67: nothing of one tenancy is rebuilt or re-run from the other; each refusal reads as an
    unknown id does and names nothing of the run."""
    checks = []
    for mine, theirs in (m["tenants"], m["tenants"][::-1]):
        run_id = next(n["run_id"] for n in m["named"] if n["tenant"] == theirs and n["kind"] == "a plain run")
        rebuilt, rerun = [], []
        for target in (run_id, str(uuid.uuid4())):  # their run, then an id no run has
            try:
                await ledger.rebuild(again, target, mine)
                rebuilt.append("rebuilt")
            except RunNotFound as exc:
                rebuilt.append(f"RunNotFound: {exc}")
            except Exception as exc:  # noqa: BLE001 - not RunNotFound: fails the check
                rebuilt.append(f"raised {type(exc).__name__}")
            rerun.append(await _refused(replays, again, target, EX52.spec_of(), EX52.cfg(mine)))
        for what, said in (("rebuilt", rebuilt), ("re-run", rerun)):
            named = [s for s in said if run_id in s or theirs in s]
            checks.append((f"from {mine[-5:]}, {theirs[-5:]}'s run is not {what}, refused as an unknown id is, "
                           "named nowhere", said[0] == said[1] and said[0].startswith("RunNotFound") and not named,
                           f"{said}"))
    return checks


async def _changes(dsn, m, replays, docker, log, shared) -> list:
    """Each comparison, one change on one run of the first tenancy: the divergence where it first
    reaches. Then every named run of both tenancies again: no other re-run moved."""
    tenant = m["tenants"][0]
    by_kind = {n["kind"]: (n["run_id"], _decoded(n["spec"]), _decoded(n["config"]))
               for n in m["named"] if n["tenant"] == tenant and n["expect"] == "rerun"}
    call_cost = Decimal("0.0015")  # example 49's price of one scripted call

    def unneeded(spec, config):  # `ask` no longer needs approval where the record has its decision
        return _without_approval(dsn, docker, log, shared), spec, config

    def check_down(spec, config):  # `ask`'s approval check now raises: stage `approval`, needing none
        return _check_failing(dsn, docker, log, shared), spec, config

    def step1(spec, config):  # the unknown tool now offered: the tools sent change
        return _with_nowhere(dsn, docker, log, shared), replace(spec, tool_profile=(*spec.tool_profile, "nowhere")), config

    def step2(spec, config):  # the strict tool now takes any `n`: its schema, sent, changes
        return _loose_strict(dsn, docker, log, shared), spec, config

    def capped(spec, config):  # the model-cost stop lifted, its turns capped at the record's three
        lifted = replace(config.budget or BudgetPolicy(run_ceiling_usd=Decimal("10")), run_ceiling_usd=Decimal("10"))
        return EX52.SHARED["again"], spec, replace(config, budget=lifted, max_turns=3)

    def lowered(spec, config):  # the model-cost stop moved under turn 3: the same end, a turn sooner
        usd = call_cost * Decimal("1.5")
        return EX52.SHARED["again"], spec, replace(config, budget=replace(
            config.budget or BudgetPolicy(run_ceiling_usd=usd), run_ceiling_usd=usd))

    changes = EX52._changes(docker, tenant, call_cost, dsn, log, shared)
    changes += EX52._changes66(dsn, docker, log, shared, by_kind)
    changes += [
        ("a tool that no longer needs approval, where the record has its decision, diverges at its approval",
         "an approval approved and one rejected", unneeded, (1, "approval")),
        # Its stage is still `approval`, the check failing there, but nothing needs the stored decision.
        ("a tool whose approval check now fails, where the record has its rejection, diverges at its approval",
         "an approval rejected, then one approved", check_down, (1, "approval")),
        # Its end as recorded, budget_exceeded, but with turn 3 unserved: only the further-calls test sees it.
        ("a budget lowered under a model-cost stop's turn 3 ends as recorded, before the record ends",
         "a run stopped by its model calls' cost", lowered, (3, "end")),
        ("a budget raised over a model-cost stop, its turns capped at the record's, ends otherwise than recorded",
         "a run stopped by its model calls' cost", capped, (3, "end")),
        ("allowing a call refused at step 1 (its tool now offered) diverges at turn 1's request",
         "calls refused at steps 1, 2 and 3", step1, (1, "request")),
        ("allowing a call refused at step 2 (its schema loosened) diverges at turn 1's request",
         "calls refused at steps 1, 2 and 3", step2, (1, "request")),
    ]
    checks = []
    for label, kind, make, expected in changes:
        if kind not in by_kind:
            checks.append((label, None, f"{kind} was not recorded"))
            continue
        run_id, spec, config = by_kind[kind]
        rerunner, spec, config = make(spec, config)
        try:
            async with contextlib.AsyncExitStack() as stack:
                if rerunner is not EX52.SHARED["again"]:
                    await stack.enter_async_context(rerunner)
                result = await replays(rerunner, run_id, spec, config)
        except Exception as exc:  # noqa: BLE001 - neither diverged nor re-run: fails the check
            checks.append((label, False, f"expected {expected}, raised {type(exc).__name__}"))
            continue
        found = None if result.divergence is None else (result.divergence.turn, result.divergence.subject)
        checks.append((label, found == expected and (result.status, result.reason) == (RunStatus.FAILED, "diverged"),
                       f"expected {expected}, found {EX52._end(result)}"))
    moved = []
    for n in [n for n in m["named"] if n["expect"] == "rerun" and n["runner"] != "rewrite"]:  # its own Runner
        try:
            result = await replays(EX52.SHARED["again"], n["run_id"], _decoded(n["spec"]), _decoded(n["config"]))
        except Exception as exc:  # noqa: BLE001 - a run that no longer re-runs has moved
            moved.append((n["kind"], f"raised {type(exc).__name__}"))
            continue
        if result.divergence is not None:
            moved.append((n["kind"], EX52._end(result)))
    checks.append(("after every change, every named run of both tenancies re-runs as before: no other moved",
                   not moved, f"{moved[:3]}"))
    return checks


def _tools_with(dsn, docker, log, shared, change) -> Runner:
    persistence = EX52.Stored(dsn=dsn, runs=EX52.Store(dsn), _sessions=Persistence.postgres(dsn, create_schema=False)._sessions)
    return Runner({"m": EX52.Model()}, tools=change(EX52.tools()), hook=EX49.Hooks(), model_registry=EX49.registry(),
                  workspace_provider=shared, mcp_servers=[EX49.server(log)], persistence=persistence,
                  lease_seconds=EX49.LEASE)


def _without_approval(dsn, docker, log, shared) -> Runner:
    return _tools_with(dsn, docker, log, shared, lambda found: [
        replace(t, spec=replace(t.spec, approval_policy=ApprovalPolicy.AUTO)) if t.spec.name == "ask" else t
        for t in found])


def _check_failing(dsn, docker, log, shared) -> Runner:
    return _tools_with(dsn, docker, log, shared, lambda found: [
        replace(t, spec=replace(t.spec, approval_policy=ApprovalPolicy.AUTO), needs_approval=EX52._check_down)
        if t.spec.name == "ask" else t for t in found])


def _with_nowhere(dsn, docker, log, shared) -> Runner:
    return _tools_with(dsn, docker, log, shared, lambda found: [
        *found, Tool(spec=ToolSpec(name="nowhere", description="nowhere", input_schema=EX49.SCHEMA),
                     fn=EX52._logged("nowhere"))])


def _loose_strict(dsn, docker, log, shared) -> Runner:
    return _tools_with(dsn, docker, log, shared, lambda found: [
        replace(t, spec=replace(t.spec, input_schema=EX49.SCHEMA)) if t.spec.name == "strict" else t for t in found])


async def _control(dsn, m, docker, log, shared, exporter, ledger, again50) -> list:
    """Live runs through the same stand-ins -- example 52's Runner and example 50's -- and the same row
    counts: every count rises, the two tenancies' rows among them."""
    before, rows = EX52.COUNTS.snapshot(), EX51._counts()
    tenant = m["tenants"][0]
    live = EX52.runner(dsn, docker, log, shared=shared)
    spec, general = EX49.agent(docker)
    async with live:
        handle = await live.start(spec, EX52.task("ex52-control"), EX49.config(general, tenant, "ex52-control"))
        exporter.export(handle)
        controlled = await handle.result()
    await asyncio.to_thread(exporter.flush, 30)
    ledger.record()
    after = EX52.COUNTS.snapshot()
    risen = {k: after[k] - before[k] for k in EX52.STAND_INS}
    tools50 = after["tool"]
    agent50 = EX50.agent(docker)
    controlled50 = await again50.run(agent50.spec, "ex50 compaction control53",
                                     agent50.config(tenant, PROJECT, "compaction"))
    ledger.record()
    tools50 = EX52.COUNTS.snapshot()["tool"] - tools50
    grown = {t: n - rows[t] for t, n in EX51._counts().items() if n != rows.get(t)}
    return [("a control run through the same stand-ins makes every count rise",
             controlled.status is RunStatus.COMPLETED and all(risen[k] > 0 for k in EX52.STAND_INS),
             f"{controlled.status.value} {controlled.error}; risen {risen}"),
            ("a control run through example 50's Runner makes its tools' count rise",
             controlled50.status is RunStatus.COMPLETED and tools50 > 0,
             f"{controlled50.status.value} {controlled50.error}; tools {tools50}"),
            ("the control runs make the two tenancies' row counts rise",
             grown.get("runs", 0) >= 2 and grown.get("messages", 0) > 0, f"grown {grown}")]


# --- removal, offline and the demonstration -------------------------------------------------------------

def _third(tenants) -> str:
    """The writer's tenancy: named from the first, so a killed check's writes are still found."""
    return f"{tenants[0]}-third"


def remove(dsn, manifest: Path) -> dict:
    """Every row of the build's tenancies -- the two, and the writer's third -- by their names, which
    each build draws afresh, as example 50 removes its own; then the recorded runs by their ids. What is
    left of them."""
    m = json.loads(manifest.read_text(encoding="utf-8"))
    tenancies = [*m["tenants"], _third(m["tenants"])]
    EX50._remove(dsn, tuple(tenancies), m["docker"])  # first: its fetches' claims and sources too
    EX51._remove(dsn, m["ids"], tenancies)
    if m["docker"]:
        EX49._docker_clean(tenancies)
    for folder in (m.get("work"), m.get("work50")):
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
    return EX51._left(dsn, tenancies)


async def offline() -> list:
    """In memory nothing is stored: reconstruct and replay are refused RunNotReplayable('in-memory store')."""
    held = Runner({"m": EX49.ScriptedModel()}, tools=EX49.tools(), model_registry=EX49.registry())
    run_id, said = str(uuid.uuid4()), []
    async with held:
        for step in (lambda: held.reconstruct(run_id, "SYN-ex53-offline", PROJECT),
                     lambda: held.replay(run_id, EX52.spec_of(), EX52.cfg("SYN-ex53-offline"))):
            try:
                await step()
                said.append("not refused")
            except RunNotReplayable as exc:
                said.append(exc.reason if run_id not in str(exc) else "named the run")
            except Exception as exc:  # noqa: BLE001 - not the refusal: fails the check
                said.append(f"raised {type(exc).__name__}")
    return [("in memory, reconstruct and replay are refused: RunNotReplayable('in-memory store'), naming no run",
             said == ["in-memory store"] * 2, f"{said}")]


def _check_process(manifest: Path, python=(sys.executable,)) -> tuple[int, str]:
    """The other process: rebuilds and re-runs every run of `manifest`."""
    done = subprocess.run([*python, __file__, "--check", str(manifest)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=7200,
                          env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    return done.returncode, done.stdout + done.stderr[-3000:]


def main() -> int:
    if any(flag in sys.argv for flag in ("--owner", "--recoverer", "--doomed")):
        patch50()  # example 50's processes, started by its driver in this example's build
        return EX50.main()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--postgres", action="store_true", help="PostgreSQL (DATABASE_URL): build, check, remove")
    mode.add_argument("--offline", action="store_true", help="in memory: what is refused")
    mode.add_argument("--build", metavar="MANIFEST", help="build the runs and keep them, listed in MANIFEST")
    mode.add_argument("--check", metavar="MANIFEST", help="rebuild and re-run the runs MANIFEST lists")
    mode.add_argument("--remove", metavar="MANIFEST", help="remove the runs MANIFEST lists")
    mode.add_argument("--schema-owner", metavar="TENANT", help=argparse.SUPPRESS)
    mode.add_argument("--holder", nargs=2, metavar=("TENANT", "LOG"), help=argparse.SUPPRESS)
    mode.add_argument("--writer", nargs=2, metavar=("TENANT", "STOP"), help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="workspaces on DockerProvider")
    parser.add_argument("--seed", type=int, default=None, help="the random order and kill points")
    args = parser.parse_args()
    if args.offline:
        failed = EX51.report(asyncio.run(offline()))
        print("[SKIP] runs rebuilt and re-run from the store need Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] needs DATABASE_URL")
        return 1
    os.environ["DATABASE_URL"] = dsn  # examples 49 and 50's helpers read it
    if args.schema_owner:
        return asyncio.run(schema_owner(args.schema_owner))
    if args.holder:
        return asyncio.run(holder(*args.holder))
    if args.writer:
        return asyncio.run(writer(*args.writer))
    if args.build:
        failed = asyncio.run(build(dsn, args.docker, args.seed, Path(args.build)))
        return 1 if EX51.report(failed) else 0
    if args.check:
        return 1 if EX51.report(asyncio.run(check(Path(args.check)))) else 0
    if args.remove:
        left = remove(dsn, Path(args.remove))
        return 1 if EX51.report([("every row of the build's three tenancies removed", not left,
                                  f"left {left}")]) else 0
    manifest = Path(tempfile.mkdtemp(prefix="ex53-m-")) / "manifest.json"
    code, unbuilt = 1, True
    try:
        unbuilt = EX51.report(asyncio.run(build(dsn, args.docker, args.seed, manifest)))  # a lost run fails
        code, out = _check_process(manifest)
        print(out, end="")
    finally:
        left = remove(dsn, manifest) if manifest.exists() else {}
        shutil.rmtree(manifest.parent, ignore_errors=True)
    failed = EX51.report([("every row of the build's three tenancies removed", not left, f"left {left}")])
    return 1 if failed or code or unbuilt else 0


if __name__ == "__main__":
    raise SystemExit(main())
