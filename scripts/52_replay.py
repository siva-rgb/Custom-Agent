"""52 - Re-running a run: a stored run driven again in memory, every answer served from its record.

On PostgreSQL `Runner.replay(run_id, spec, config)` drives a recorded run's agent loop again with the
caller's spec and config (FR-212). Each model call is served the run's recorded answer once its
purpose and its request's hash match the record, and the `after_model` hook's result is compared with
the stored assistant message. Each tool call goes through steps 1 to 5 as live: how far it gets is
compared with its stored stage, its call's hash with the stored one, and whether it needs approval
with the recorded decision, which is served and never waited for; its stored result is served, so no
tool runs. Budgets are charged as the record charged them. The first difference ends the re-run with
a divergence naming the turn and the subject. A re-run writes to no store, exports no telemetry, and
calls no model, tool, MCP server, workspace provider or child run (NFR-66).

The example records a plain run, tool turns with a parallel batch, a run stopped by its model calls'
cost, a run failed by a model error, a cancelled run, calls refused at steps 1, 2 and 3, an approval
approved and one rejected, a standing decision, a failed approval check, a run cancelled with a later
call needing approval unprepared, a workspace run and a run stopped by a workspace command's cost --
and re-runs each with its own spec and config, expecting no divergence and the recorded end. It then
re-runs with one change at a time -- the instructions, a tool's schema, the `before_model`,
`after_model` and `before_tool` hooks, a permission each way, a tool's `needs_approval`, the budget
lowered and raised -- and expects the divergence at the turn and subject the change first reaches. Every re-run
stands behind a model client, tools, an MCP server, a workspace provider, a child-run driver and a
telemetry exporter that count their uses, and a store that refuses every call and counts each
refused attempt; each count is zero after every re-run, and a control run drives one live run through
the same stand-ins and shows each count rise. Every table's rows are counted around every re-run.
Each refusal -- another tenancy's run, a run still running, a child, a plan run, a run given a
caller's lease, an MCP run, a run not recorded, and the caller's own lease and MCP server -- is made
before anything runs.

A compacted, recovered, abandoned or delegating run is re-run as one continuous run (FR-214, M66):
at each stored RunResumed the re-run resets what a resume resets, places the lost-workspace notice
where the record has it, skips a compaction answer a crash cut off, and charges a child's recorded
spend at the delegate_task call that names it. The example records a compacted run, a delegating run,
a run whose budget stop depends on its child's spend, a run recovered at each of example 49's crash
points -- built by example 49's processes, killed and recovered, offering no MCP tool, so its `input`
and `mcp` points are left out and `before-task` leaves no run -- a run recovered with its workspace
lost while a call of its turn needed approval, one killed after its compaction and before its next
turn, and an abandoned run, all on FakeProvider; re-runs each unchanged; and re-runs with the
compaction policy's threshold raised, a hook changing only the turn after a resume, and
`Delegation.approval` now asking, each diverging where it first reaches.

Run it
  python scripts/52_replay.py --postgres            # PostgreSQL (DATABASE_URL); scripted models, FakeProvider
  python scripts/52_replay.py --postgres --docker   # the workspace runs on DockerProvider
  python scripts/52_replay.py --offline             # in memory: the refusal that stays, then stops
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import threading
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner  # noqa: E402
from agentsdk.budget import BudgetGovernor, BudgetPolicy  # noqa: E402
from agentsdk.errors import ModelError, RunNotFound, RunNotReplayable  # noqa: E402
from agentsdk.hooks import HookAction, HookOutcome, RuntimeHook  # noqa: E402
from agentsdk.loop import WORKSPACE_LOST  # noqa: E402
from agentsdk.model import ModelResponse  # noqa: E402
from agentsdk.permissions import AllowlistPermissionChecker  # noqa: E402
from agentsdk.postgres import PostgresRunStore  # noqa: E402
from agentsdk.primitives import Role  # noqa: E402
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec  # noqa: E402
from agentsdk.workspace import DockerProvider, FakeProvider, WorkspaceSpec  # noqa: E402


def _sibling(name: str, file: str):
    """An earlier example, loaded as a module: its run builders and store helpers are reused."""
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


EX51 = _sibling("example51", "51_reconstruct.py")
EX49, EX17 = EX51.EX49, EX51.EX17
PROJECT = EX49.PROJECT
call = EX49.call
BURN = ["python", "-c", "sum(range(3_000_000))"]  # a command that uses CPU, on Docker as on FakeProvider

EX49.PLANS.update({
    "ex52-plain": [],
    "ex52-tools": [[call("quick_a"), call("quick_b"), call("slow")], [call("once")]],
    "ex52-budget": [[call("quick_a")], [call("quick_a")], [call("quick_a")], [call("quick_a")]],
    "ex52-error": [[call("quick_a")], [call("quick_a")]],
    "ex52-held": [[call("hold")]],
    "ex52-work": [[call("run_command", argv=BURN)], [call("run_command", argv=BURN)]],
    "ex52-control": [[call(f"{EX49.SERVER}__stamp"), call("quick_a")], [call("run_command", argv=BURN)],
                     [call("delegate_task", objective="child49: answer ok", files=[])]],
    # M65: a call refused at each of steps 1 to 3, approvals, a failed check, a cancel before an approval.
    "ex52-refused": [[call("nowhere")], [call("strict", n="x")], [call("once")]],
    "ex52-approvals": [[call("ask")], [call("ask")]],
    "ex52-check": [[call("checked")]],
    "ex52-held-ask": [[call("hold"), call("ask")]],
})
# M66 (FR-214): a run lost its workspace with a call needing approval in its paused turn; one killed after
# its compaction, before its next turn; one whose budget stop depends on its child's spend.
EX49.PLANS.update({
    "ex52-lost": [[call("write_workspace_file", path="notes.txt", content=EX49.NOTE), call("ask")]],
    "ex52-compacted": [[call("quick_a")], [call("bulky")]],
    "ex52-delegated": [[call("delegate_task", objective="child49: answer ok", files=[])], [call("quick_a")]],
})
STAND_INS = ("model client", "tool", "MCP server", "workspace provider", "child-run driver", "telemetry exporter",
             "store")
OWN_TOOLS = EX49.TOOLS + ("hold", "strict", "checked")
STRICT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


# --- the stand-ins: each counts its uses ---------------------------------------------------------------

class Counts:
    """Every stand-in's count of uses, read together."""

    def __init__(self, log: str, spans) -> None:
        self.log, self.spans = log, spans
        self.model = self.provider = self.children = self.store = 0

    def snapshot(self) -> dict[str, int]:
        calls = EX49._calls(self.log)
        return {"model client": self.model, "tool": sum(1 for c in calls if c.get("tool") in OWN_TOOLS),
                "MCP server": sum(1 for c in calls if c.get("tool") == f"{EX49.SERVER}__stamp"),
                "workspace provider": self.provider, "child-run driver": self.children,
                "telemetry exporter": len(self.spans.get_finished_spans()), "store": self.store}


COUNTS: Counts | None = None


class Model:
    """Example 49's scripted model, counted; a run of plan `ex52-error` meets a model error at its
    second call."""

    def __init__(self) -> None:
        self.inner = EX49.ScriptedModel()

    async def send(self, request):
        COUNTS.model += 1
        text = "\n".join(m.content or "" for m in request.messages)
        if "ex49:ex52-error:" in text and sum(1 for m in request.messages if m.role is Role.ASSISTANT) == 1:
            raise ModelError("the provider is down")
        return await self.inner.send(request)


class Provider:
    """A workspace provider, every call made of it counted."""

    def __init__(self, inner) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if callable(value) and not name.startswith("_"):
            COUNTS.provider += 1
        return value


class Store(PostgresRunStore):
    """The run store, every call made of it counted; while `refusing`, each is refused. Not the lease
    renewer's: it renews the live runs of its Runner, on its own thread, and a tick that began before a
    run ended can call after it (seen in M66's Docker gate); a re-run holds no lease, and a claim of one
    would be counted on the re-run's own path."""

    refusing = False

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if name.startswith("_") or name == "refusing" or not callable(value) \
                or threading.current_thread().name == "agentsdk-lease-renewer":
            return value
        COUNTS.store += 1
        if Store.refusing:
            def refuse(*args, **kwargs):
                raise PermissionError("a re-run's store refuses every call")
            return refuse
        return value


class Stored(Persistence):
    """Persistence whose every store it hands out is counted, and refused while `Store.refusing`."""

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if name.startswith("_") or not callable(value):
            return value
        COUNTS.store += 1
        if Store.refusing:
            def refuse(*args, **kwargs):
                raise PermissionError("a re-run's store refuses every call")
            return refuse
        return value


def _count_children():
    """The child-run driver, its spawns counted."""
    from agentsdk.subagents import SubagentPool

    spawn = SubagentPool.spawn

    async def counted(self, **kwargs):
        COUNTS.children += 1
        return await spawn(self, **kwargs)

    SubagentPool.spawn = counted


async def _burn(cmd):
    cmd.cpu(3.0)
    cmd.out("burnt\n")
    return 0


async def _hold():
    EX51.HELD["entered"].set()
    EX49._log({"tool": "hold"})
    await asyncio.sleep(3600)
    return "held"


def _logged(name):
    async def fn(**_):
        EX49._log({"tool": name})
        return f"{name} ran"
    return fn


def _check_down(arguments):
    raise RuntimeError("the approval policy service is down")


def tools(described=None, needs=None) -> list[Tool]:
    """Example 49's tools, a tool that holds until cancelled, one whose schema wants an integer, and one
    whose approval check raises; `described` gives `once` a new description, a changed schema, and
    `needs` makes the tool it names need approval."""
    found = [*EX49.tools(), Tool(spec=ToolSpec(name="hold", description="hold", input_schema=EX49.SCHEMA), fn=_hold),
             Tool(spec=ToolSpec(name="strict", description="strict", input_schema=STRICT), fn=_logged("strict")),
             Tool(spec=ToolSpec(name="checked", description="checked", input_schema=EX49.SCHEMA), fn=_logged("checked"),
                  needs_approval=_check_down)]
    if described is not None:
        found = [replace(t, spec=replace(t.spec, description=described)) if t.spec.name == "once" else t for t in found]
    if needs is not None:
        found = [replace(t, needs_approval=lambda arguments: True) if t.spec.name == needs else t for t in found]
    return found


def runner(dsn, docker, log, *, hook=None, described=None, needs=None, shared=None) -> Runner:
    """A Runner behind every stand-in: the counted model, tools, example 49's MCP server, the counted
    provider and the counted store."""
    persistence = Stored(dsn=dsn, runs=Store(dsn), _sessions=Persistence.postgres(dsn, create_schema=False)._sessions)
    return Runner({"m": Model()}, tools=tools(described, needs), hook=hook or EX49.Hooks(),
                  model_registry=EX49.registry(), workspace_provider=shared, mcp_servers=[EX49.server(log)],
                  persistence=persistence, lease_seconds=EX49.LEASE)


def spec_of(*profile, instructions="act", **fields) -> AgentSpec:
    return AgentSpec(id="ex52", instructions=instructions, preferred_model="m:scripted", tool_profile=tuple(profile),
                     **fields)


def working(docker, instructions="act") -> AgentSpec:
    return spec_of("run_command", workspace=WorkspaceSpec(image=EX49.IMAGE if docker else EX49.FAKE_IMAGE,
                                                          run_command_approval=ApprovalPolicy.AUTO),
                   instructions=instructions)


def task(plan: str) -> str:
    return f"ex49:{plan}:{uuid.uuid4().hex[:8]} do the steps"


def cfg(tenant, **fields) -> RunConfig:
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 8, **fields})


class Changed(RuntimeHook):
    """A hook changing one thing from turn `at` on: the request (`before_model`), the answer
    (`after_model`), or the arguments of a call of `once` (`before_tool`)."""

    def __init__(self, what: str, at: int) -> None:
        self.what, self.at, self.turn = what, at, 0
        self.inner = EX49.Hooks()

    def before_model(self, request):
        self.turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT) + 1
        if self.what == "before_model" and self.turn >= self.at:
            return HookOutcome(action=HookAction.MODIFY, replacement=replace(
                request, model_settings={**request.model_settings, "temperature": 0}))
        return HookOutcome()

    def after_model(self, response):
        if self.what == "after_model" and self.turn >= self.at:
            return HookOutcome(action=HookAction.MODIFY, replacement=ModelResponse(
                message=replace(response.message, content="redacted"), stop_reason=response.stop_reason,
                usage=response.usage))
        return HookOutcome()

    def before_tool(self, call_):
        outcome = self.inner.before_tool(call_)
        if self.what == "before_tool" and call_.name == "once":
            return HookOutcome(action=HookAction.MODIFY, replacement=replace(
                call_, arguments={**call_.arguments, "note": "changed"}))
        return outcome


async def _decide(live, handle, tenant, *answers):
    """Decides the run's approvals as each is asked, in order -- `approve`, `sticky` (a standing
    decision) or `reject` -- then returns its result."""
    answers = list(answers)
    while answers:
        views = await live.interruptions(tenant, PROJECT, run_id=handle.run_id)
        if not views:
            await asyncio.sleep(0.05)
            continue
        answer, item = answers.pop(0), views[0].interruption
        if answer == "reject":
            await handle.reject(item.interruption_id, principal=EX49.APPROVER, message="not this one")
        else:
            await handle.approve(item.interruption_id, principal=EX49.APPROVER, sticky=answer == "sticky")
    return await handle.result()


def _errors(result) -> list:
    """Each ToolCalled's error type, None for a call that succeeded."""
    return [e.payload.get("error_type") for e in result.events if e.event_type.value == "ToolCalled"]


# --- the re-runs -------------------------------------------------------------------------------------

class Replays:
    """Each re-run with every stand-in's count and every table's rows read before and after."""

    def __init__(self, dsn) -> None:
        self.dsn, self.done, self.moved, self.changed = dsn, 0, [], []

    async def __call__(self, again: Runner, run_id, spec, config):
        before, rows = COUNTS.snapshot(), EX51._counts(self.dsn)
        Store.refusing = True
        try:
            return await again.replay(run_id, spec, config)
        finally:
            Store.refusing = False
            after, rows_after = COUNTS.snapshot(), EX51._counts(self.dsn)
            self.done += 1
            moved = {k: after[k] - before[k] for k in after if after[k] != before[k]}
            if moved:
                self.moved.append(moved)
            if rows_after != rows:
                self.changed.append({t: (rows.get(t), rows_after.get(t)) for t in set(rows) | set(rows_after)
                                     if rows.get(t) != rows_after.get(t)})


def _end(result) -> str:
    div = result.divergence
    return (f"{result.status.value} {result.reason}"
            + ("" if div is None else f", diverged at turn {div.turn} ({div.subject})"))


async def recorded_runs(docker, tenant, live, again, replays):
    """Records each kind of run; returns [(kind, run_id, spec, config, witness)], the
    refusal of a run still running, and one model call's cost."""
    runs, early = [], {}

    def add(kind, result, spec, config, witness):
        runs.append((kind, result.run_id, spec, config, witness))

    done = await live.run(spec_of(), task("ex52-plain"), cfg(tenant))
    call_cost = done.cost_usd
    add("a plain run", done, spec_of(), cfg(tenant), (done.status is RunStatus.COMPLETED, done.status.value))

    tooled = spec_of("quick_a", "quick_b", "slow", "once")
    done = await live.run(tooled, task("ex52-tools"), cfg(tenant))
    add("tool turns with a parallel batch", done, tooled, cfg(tenant),
        (done.status is RunStatus.COMPLETED and sum(1 for e in done.events if e.event_type.value == "ToolCalled") == 4,
         f"{done.status.value}"))

    stopped = cfg(tenant, budget=BudgetPolicy(run_ceiling_usd=call_cost * Decimal("2.5")))
    done = await live.run(spec_of("quick_a"), task("ex52-budget"), stopped)
    calls = sum(1 for e in done.events if e.event_type.value == "ModelCalled")
    add("a run stopped by its model calls' cost", done, spec_of("quick_a"), stopped,
        (done.error == "budget_exceeded" and calls == 3, f"{done.error} after {calls} model calls"))

    done = await live.run(spec_of("quick_a"), task("ex52-error"), cfg(tenant))
    add("a run failed by a model error", done, spec_of("quick_a"), cfg(tenant),
        (done.status is RunStatus.FAILED and "provider is down" in (done.error or ""), f"{done.error}"))

    EX51.HELD["entered"] = asyncio.Event()
    handle = await live.start(spec_of("hold"), task("ex52-held"), cfg(tenant))
    await asyncio.wait_for(EX51.HELD["entered"].wait(), 30)
    # Refused while it runs, before anything runs; then cancelled, and re-run as recorded below.
    early["running refusal"] = await _refused(replays, again, handle.run_id, spec_of("hold"), cfg(tenant))
    handle.cancel("ex52 cancelled")
    done = await handle.result()
    add("a cancelled run", done, spec_of("hold"), cfg(tenant),
        (done.status is RunStatus.CANCELLED, done.status.value))

    # M65: a call refused at step 1 (no such tool), step 2 (its arguments) and step 3 (its permission).
    guarded = spec_of("strict", "once", permission_policy=AllowlistPermissionChecker({"strict"}))
    done = await live.run(guarded, task("ex52-refused"), cfg(tenant))
    errors = _errors(done)
    add("calls refused at steps 1, 2 and 3", done, guarded, cfg(tenant),
        (done.status is RunStatus.COMPLETED
         and errors == ["ToolNotFound", "ToolValidationError", "ToolPermissionDenied"], f"{errors}"))

    # Each decision's source, as its ApprovalDecided records it: the second call of the standing run is
    # decided by the standing decision, never by a person.
    for kind, answers, expected, sources in (
            ("an approval approved and one rejected", ("approve", "reject"), [None, "ToolApprovalRejected"],
             ["principal", "principal"]),
            ("a standing decision", ("sticky",), [None, None], ["principal", "standing"])):
        handle = await live.start(spec_of("ask"), task("ex52-approvals"), cfg(tenant))
        done = await asyncio.wait_for(_decide(live, handle, tenant, *answers), 120)
        errors = _errors(done)
        decided = [e.payload.get("source") for e in done.events if e.event_type.value == "ApprovalDecided"]
        add(kind, done, spec_of("ask"), cfg(tenant),
            (done.status is RunStatus.COMPLETED and errors == expected and decided == sources,
             f"{errors}, decided by {decided}"))

    done = await live.run(spec_of("checked"), task("ex52-check"), cfg(tenant))
    errors = _errors(done)
    add("a failed approval check", done, spec_of("checked"), cfg(tenant),
        (done.status is RunStatus.COMPLETED and errors == ["ToolApprovalCheckFailed"], f"{errors}"))

    # Unprepared: example 49's hook logs each before_tool, and it never sees `ask`.
    hooked_ask = sum(1 for c in EX49._calls(COUNTS.log) if c.get("hook") == "ask")
    EX51.HELD["entered"] = asyncio.Event()
    handle = await live.start(spec_of("hold", "ask"), task("ex52-held-ask"), cfg(tenant))
    await asyncio.wait_for(EX51.HELD["entered"].wait(), 30)
    handle.cancel("ex52 cancelled before the approval")
    done = await handle.result()
    errors = _errors(done)
    hooked_ask = sum(1 for c in EX49._calls(COUNTS.log) if c.get("hook") == "ask") - hooked_ask
    add("a run cancelled with a later call needing approval unprepared", done, spec_of("hold", "ask"), cfg(tenant),
        (done.status is RunStatus.CANCELLED and errors == ["ToolCancelled", "ToolCancelled"] and hooked_ask == 0,
         f"{errors}; before_tool saw `ask` {hooked_ask} times"))

    done = await live.run(working(docker), task("ex52-work"), cfg(tenant))
    add("a workspace run", done, working(docker), cfg(tenant),
        (done.status is RunStatus.COMPLETED and sum(1 for e in done.events
                                                    if e.event_type.value == "WorkspaceCommandEnded") == 2,
         done.status.value))

    priced = cfg(tenant, budget=BudgetPolicy(run_ceiling_usd=Decimal("1"), cpu_second_usd=Decimal("1000")))
    done = await live.run(working(docker), task("ex52-work"), priced)
    costs = [e.payload.get("cost_usd") for e in done.events if e.event_type.value == "WorkspaceCommandEnded"]
    calls = sum(1 for e in done.events if e.event_type.value == "ModelCalled")
    add("a run stopped by a workspace command's cost", done, working(docker), priced,
        (done.error == "budget_exceeded" and calls == 1 and len(costs) == 1 and costs[0] is not None,
         f"{done.error} after {calls} model call(s), command costs {costs}"))
    return runs, early, call_cost


async def _refused(replays, again, run_id, spec, config):
    """The reason a re-run is refused, or what it returned instead -- taken through the counting path."""
    try:
        result = await replays(again, run_id, spec, config)
        return f"not refused: {_end(result)}"
    except RunNotReplayable as exc:
        return exc.reason
    except RunNotFound as exc:
        return f"RunNotFound: {exc}"


async def postgres(dsn: str, docker: bool) -> list[tuple[str, bool | None, str | None]]:
    global COUNTS
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentsdk.telemetry import OpenTelemetryExporter

    checks: list[tuple[str, bool | None, str | None]] = []
    tenant, other = f"SYN-ex52-{uuid.uuid4().hex[:8]}", f"SYN-ex52-o{uuid.uuid4().hex[:7]}"
    Persistence.postgres(dsn, create_schema=True)
    ledger = EX51.Ledger(dsn, [tenant, other])
    work = Path(tempfile.mkdtemp(prefix="ex52-"))
    log = EX49._logging(str(work / "ex52.jsonl"))
    Path(log).touch()
    spans = InMemorySpanExporter()
    tracer = TracerProvider(shutdown_on_exit=False)
    tracer.add_span_processor(SimpleSpanProcessor(spans))
    exporter = OpenTelemetryExporter(tracer)
    COUNTS = Counts(log, spans)
    _count_children()
    shared = Provider(DockerProvider() if docker else FakeProvider(commands={"python": _burn}))
    replays = Replays(dsn)
    try:
        spec, general = EX49.agent(docker)
        await EX49._accept(dsn, docker, log, tenant, spec, general)  # FR-127: the MCP server's tools accepted
        ledger.record()
        live = runner(dsn, docker, log, shared=shared)
        again = runner(dsn, docker, log, shared=shared)
        SHARED.update(live=live, again=again)
        async with live, again:
            try:
                runs, early, call_cost = await recorded_runs(docker, tenant, live, again, replays)
            except Exception as exc:  # noqa: BLE001 - reported, the rest still run
                runs, early, call_cost = [], {}, None
                checks.append(("recorded: every run whose calls all ran", False, f"{type(exc).__name__}: {exc}"[:300]))
            ledger.record()
            by_kind = {kind: (run_id, spec_, config_) for kind, run_id, spec_, config_, _ in runs}

            # No change: no divergence and the recorded end.
            for kind, run_id, spec_, config_, (ok, why) in runs:
                result = await replays(again, run_id, spec_, config_)
                stored = await again.reconstruct(run_id, tenant, PROJECT)
                terminal = [e for e in stored.events if e["event_type"] in ("RunCompleted", "RunFailed", "RunCancelled")]
                status = (terminal[-1]["payload"].get("status") if terminal else None)
                reason = (terminal[-1]["payload"].get("reason") if terminal else None)
                checks.append((f"re-run with its own spec and config, no divergence, its recorded end: {kind}",
                               ok and result.divergence is None and (result.status.value, result.reason)
                               == (status, reason), f"recorded {status} {reason}; re-run {_end(result)}; {why}"))

            # One change at a time: the divergence where it first reaches.
            for label, kind, make, expected in _changes(docker, tenant, call_cost or Decimal("0.0015"), dsn, log,
                                                        shared):
                if kind not in by_kind:
                    checks.append((label, None, f"{kind} was not recorded"))
                    continue
                run_id, spec_, config_ = by_kind[kind]
                rerunner, spec_, config_ = make(spec_, config_)
                async with contextlib.AsyncExitStack() as stack:
                    if rerunner is not again:
                        await stack.enter_async_context(rerunner)
                    result = await replays(rerunner, run_id, spec_, config_)
                found = None if result.divergence is None else (result.divergence.turn, result.divergence.subject)
                checks.append((label, found == expected and (result.status, result.reason)
                               == (RunStatus.FAILED, "diverged"), f"expected {expected}, found {_end(result)}"))

            # The control: one live run through the same stand-ins makes every count rise.
            before = COUNTS.snapshot()
            control = spec  # example 49's general agent: its MCP server, workspace and delegation
            handle = await live.start(control, task("ex52-control"), EX49.config(general, tenant, "ex52-control"))
            exporter.export(handle)
            controlled = await handle.result()
            await asyncio.to_thread(exporter.flush, 30)
            after = COUNTS.snapshot()
            risen = {k: after[k] - before[k] for k in STAND_INS}
            checks.append(("a control run through the same stand-ins makes every count rise",
                           controlled.status is RunStatus.COMPLETED and all(risen[k] > 0 for k in STAND_INS),
                           f"{controlled.status.value} {controlled.error}; risen {risen}"))
            control_run = controlled.run_id
            child = [i for i in ledger.record() if i != control_run]

            # Refusals, each before anything runs.
            checks += await _refusals(dsn, docker, tenant, other, again, replays, ledger, early, control_run, child,
                                      control, general)

            # M66 (FR-214): compacted, recovered, abandoned and delegating runs.
            checks += await recovered(dsn, docker, work, tenant, ledger, replays, log)
        checks.append(("every re-run left every stand-in's count unchanged (a refusing store counts its refusals)",
                       None if replays.done == 0 else not replays.moved,
                       f"{replays.done} re-runs; moved {replays.moved[:3]}"))
        checks.append(("a re-run writes nothing: every table's rows unchanged around every re-run",
                       None if replays.done == 0 else not replays.changed,
                       f"{replays.done} re-runs; changed {replays.changed[:3]}"))
    finally:
        exporter.shutdown(10)
        ledger.record()
        EX51._remove(dsn, ledger.ids, [tenant, other])
        if docker:
            EX49._docker_clean([tenant, other])
        shutil.rmtree(work, ignore_errors=True)
    left = EX51._left(dsn, [tenant, other])
    checks.append(("every row this example wrote removed by its recorded ids", not left,
                   f"{len(ledger.ids)} runs removed; left {left}"))
    return checks


def _changes(docker, tenant, call_cost, dsn, log, shared):
    """Each change: (label, the run it is made on, make(spec, config) -> (Runner, spec, config), where it
    first diverges). A changed hook or tool needs a Runner of its own; the rest use the shared one."""
    def same(spec, config):
        return SHARED["again"], spec, config

    def hooked(what, at):
        return lambda spec, config: (runner(dsn, docker, log, hook=Changed(what, at), shared=shared), spec, config)

    def budget(usd):
        return lambda spec, config: (SHARED["again"], spec, replace(config, budget=replace(
            config.budget or BudgetPolicy(run_ceiling_usd=usd), run_ceiling_usd=usd)))

    return [
        ("changed instructions diverge at turn 1's request", "tool turns with a parallel batch",
         lambda spec, config: (SHARED["again"], replace(spec, instructions="act carefully"), config), (1, "request")),
        ("a tool's changed schema diverges at turn 1's request", "tool turns with a parallel batch",
         lambda spec, config: (runner(dsn, docker, log, described="once, described anew", shared=shared), spec, config),
         (1, "request")),
        ("a before_model hook changing turn 2's request diverges there", "tool turns with a parallel batch",
         hooked("before_model", 2), (2, "request")),
        ("an after_model hook changing turn 2's answer diverges at its message", "tool turns with a parallel batch",
         hooked("after_model", 2), (2, "message")),
        ("a budget lowered under turn 3 stops the re-run before the record ends", "tool turns with a parallel batch",
         budget(call_cost * Decimal("1.5")), (3, "end")),
        ("a budget raised over a model-cost stop asks for a call the record does not have",
         "a run stopped by its model calls' cost", budget(Decimal("10")), (4, "model call")),
        ("a budget raised over a workspace command's cost asks for a call the record does not have",
         "a run stopped by a workspace command's cost", budget(Decimal("100000")), (2, "model call")),
        # M65: the tool side.
        ("a before_tool hook changing turn 2's call diverges at its hash", "tool turns with a parallel batch",
         hooked("before_tool", 2), (2, "call")),
        ("a permission denying a call that ran diverges at its stage", "tool turns with a parallel batch",
         lambda spec, config: (SHARED["again"], replace(spec, permission_policy=AllowlistPermissionChecker(
             {"quick_a", "quick_b", "slow"})), config), (2, "stage")),
        ("a permission allowing a refused call diverges at its stage", "calls refused at steps 1, 2 and 3",
         lambda spec, config: (SHARED["again"], replace(spec, permission_policy=None), config), (3, "stage")),
        ("a tool that now needs approval, with no decision recorded, diverges at its approval",
         "tool turns with a parallel batch",
         lambda spec, config: (runner(dsn, docker, log, needs="once", shared=shared), spec, config), (2, "approval")),
    ]


SHARED: dict = {}


async def _refusals(dsn, docker, tenant, other, again, replays, ledger, early, control_run, child, control, general):
    checks = []

    async def refused(run_id, spec, config):
        before, rows = COUNTS.snapshot(), EX51._counts(dsn)
        said = await _refused(replays, again, run_id, spec, config)
        after, rows_after = COUNTS.snapshot(), EX51._counts(dsn)
        moved = {k: after[k] - before[k] for k in after if after[k] != before[k]}
        moved.update({t: rows_after.get(t, 0) - rows.get(t, 0) for t in set(rows) | set(rows_after)
                      if rows.get(t) != rows_after.get(t)})
        return (said if not moved else f"{said}; moved {moved}"), not moved

    checks.append(("a run still running is refused `not ended`, before anything runs",
                   early.get("running refusal") == "not ended", f"{early.get('running refusal')}"))

    said, unchanged = await refused(control_run, control, EX49.config(general, tenant, "ex52-control"))
    checks.append(("an MCP run is refused `mcp`, before anything runs", said == "mcp" and unchanged, said))
    if child:
        said, unchanged = await refused(child[0], control, cfg(tenant))
        checks.append(("a delegating run's child is refused `child`, before anything runs",
                       said == "child" and unchanged, said))
    else:
        checks.append(("a delegating run's child is refused `child`, before anything runs", None, "no child"))

    # A plan run (example 17's orchestrator) and its nodes.
    orchestrator = EX17.an_orchestrator("worker:scripted")
    planner = Runner({"planner": EX17.ScriptedPlanner(), "worker": EX17.ScriptedWorker()},
                     tools=[orchestrator.tool, *EX17.TOOLS], persistence=Persistence.postgres(dsn, create_schema=False))
    async with planner:
        with contextlib.redirect_stdout(io.StringIO()):
            planned = await planner.run(orchestrator.agent, "Release the new version.",
                                        orchestrator.config(tenant_id=tenant, project_id=PROJECT,
                                                            model_override="planner:scripted", max_turns=6))
    ledger.record()
    said, unchanged = await refused(planned.run_id, orchestrator.agent, cfg(tenant))
    checks.append(("a plan run is refused `plan`, before anything runs", said == "plan" and unchanged, said))

    # A top-level run given a caller's lease (a plan's reservation).
    lease = BudgetGovernor(BudgetPolicy(run_ceiling_usd=Decimal("1")), _plan()).lease("a")
    live = SHARED["live"]
    leased = await live.run(spec_of(), task("ex52-plain"), cfg(tenant, budget_lease=lease))
    ledger.record()
    said, unchanged = await refused(leased.run_id, spec_of(), cfg(tenant))
    checks.append(("a run given a caller's lease is refused `budget_lease`, before anything runs",
                   said == "budget_lease" and unchanged, said))

    # A run whose answers are not recorded (as one recorded before M63 is): its model_answers removed.
    bare = await live.run(spec_of(), task("ex52-plain"), cfg(tenant))
    ledger.record()
    EX51._rows(dsn, "DELETE FROM model_answers WHERE run_id = %s", bare.run_id)
    said, unchanged = await refused(bare.run_id, spec_of(), cfg(tenant))
    checks.append(("a run not recorded is refused `not recorded`, before anything runs",
                   said == "not recorded" and unchanged, said))

    # The caller's own: a lease, and a spec naming an MCP server.
    plain = await live.run(spec_of(), task("ex52-plain"), cfg(tenant))
    ledger.record()
    mine = BudgetGovernor.for_single_run(BudgetPolicy(run_ceiling_usd=Decimal("1"))).lease("run")
    said, unchanged = await refused(plain.run_id, spec_of(), cfg(tenant, budget_lease=mine))
    checks.append(("a caller's own lease is refused `budget_lease`, before anything runs",
                   said == "budget_lease" and unchanged, said))
    said, unchanged = await refused(plain.run_id, spec_of(f"{EX49.SERVER}__stamp"), cfg(tenant))
    checks.append(("a caller's spec naming an MCP server is refused `mcp`, before anything runs",
                   said == "mcp" and unchanged, said))

    # NFR-67: another tenancy's run is not found, its id named nowhere, as an unknown id reads.
    theirs = await live.run(spec_of(), task("ex52-plain"), cfg(other))
    ledger.record()
    said = []
    for run_id, tenant_ in ((theirs.run_id, tenant), (str(uuid.uuid4()), tenant)):
        found, _ = await refused(run_id, spec_of(), cfg(tenant_))
        said.append(found)
    named = [s for s in said if theirs.run_id in s or other in s]
    checks.append(("another tenancy's run raises RunNotFound naming nothing of it, as an unknown id does",
                   len(set(said)) == 1 and said[0].startswith("RunNotFound") and not named, f"{said}"))
    return checks


# --- M66: compacted, recovered, abandoned and delegating runs (FR-214) ----------------------------------
#
# Built on FakeProvider by example 49's processes, killed at its crash points and recovered here, as example
# 51 builds them -- but offering no MCP tool, since a run that offers one is refused `mcp` (P6-D36): its
# `input` and `mcp` points are left out, and `before-task` leaves no run.

KILLS = {"ex52-lost": "paused"}  # a new point killed at an example 49 point's boundary
COMPACTING = ("compaction", "ex52-compacted")
POINTS66 = [p for p in EX49.POINTS if p not in ("before-task", "input", "mcp")] + ["ex52-lost", "ex52-compacted"]
_AGENT49, _CONFIG49 = EX49.agent, EX49.config


def agent66():
    """Example 49's general agent, offering no MCP tool."""
    spec, general = _AGENT49(False)
    return replace(spec, tool_profile=tuple(t for t in spec.tool_profile
                                            if not t.startswith(f"{EX49.SERVER}__"))), general


def runner66(dsn, log, *, die_at=None, chosen=None) -> Runner:
    """Example 49's Runner with no MCP server."""
    return Runner({"m": EX49.ScriptedModel(die_at)}, tools=EX49.tools(), hook=EX49.Hooks(),
                  model_registry=EX49.registry(), workspace_provider=chosen or EX49.provider(False),
                  persistence=Persistence.postgres(dsn, create_schema=False), lease_seconds=EX49.LEASE)


def config66(general, tenant, point):
    return _CONFIG49(general, tenant, "compaction" if point in COMPACTING else point)


def _owner(point, tenant, log, recover, die):
    """This process as example 49's owner process, offering no MCP tool, killed at `point`."""
    from agentsdk import postgres
    from agentsdk.events import EventType

    kill_at = EX49._kill_at

    def killing(name):
        if name != "ex52-compacted":
            return kill_at(KILLS.get(name, name))
        real = postgres.PostgresSessionStore.append_with_event

        def after_compaction(self, *args, **kwargs):  # killed once its compaction is stored
            done = real(self, *args, **kwargs)
            if args[3] is EventType.CONTEXT_COMPACTED:
                os._exit(EX49.KILLED)
            return done
        postgres.PostgresSessionStore.append_with_event = after_compaction

    EX49.STATE["log"], EX49.STATE["die"] = log, die
    EX49.agent = lambda docker: agent66()
    EX49.runner = lambda dsn, docker, log_, die_at=None, chosen=None: runner66(dsn, log_, die_at=die_at, chosen=chosen)
    EX49.config, EX49._kill_at = config66, killing
    return asyncio.run(EX49.owner(point, tenant, False, log, recover))


def _spawn(point, tenant, log, recover=None):
    import subprocess

    argv = [sys.executable, __file__, "--owner", point, tenant, log, "--die", "recovering-model" if recover else point]
    done = subprocess.run(argv + (["--recover", recover] if recover else []), capture_output=True, text=True,
                          timeout=300)
    run_id = next((line.split()[1] for line in done.stdout.splitlines() if line.startswith("RUN ")), None)
    return done.returncode, run_id, done.stdout + done.stderr


async def _killed(dsn, work, tenant, point, shared):
    """A run of `point` started in its own process, killed at the point, and recovered here -- or, for
    `abandoned`, abandoned here. Returns its run_id."""
    log = EX49._logging(str(work / f"{point}.jsonl"))
    Path(log).touch()
    code, run_id, out = await asyncio.to_thread(_spawn, point, tenant, log)
    if code != EX49.KILLED or run_id is None or not await EX49._lapsed(dsn, run_id):
        raise RuntimeError(f"not killed and lapsed: exit {code}: {out[-300:]}")
    spec, general = agent66()
    async with runner66(dsn, log, chosen=shared) as resumer:
        if point == "abandoned":
            await resumer.abandon(run_id, tenant, PROJECT, reason="ex52 abandoned")
            return run_id
        if point == "recovering":  # its first recovery killed too
            code, _, out = await asyncio.to_thread(_spawn, point, tenant, log, run_id)
            if code != EX49.KILLED or not await EX49._lapsed(dsn, run_id):
                raise RuntimeError(f"the recovery was not killed: exit {code}: {out[-300:]}")
        handle = await resumer.resume(run_id, spec, config66(general, tenant, point))
        result, _ = await EX49._finish(resumer, tenant, handle)
    if result.status is not RunStatus.COMPLETED:
        raise RuntimeError(f"recovered {result.status.value}: {result.error}")
    return run_id


def _kinds(dsn, run_id):
    """The event kinds of a run, in order."""
    return [k for (k,) in EX51._rows(dsn, "SELECT event_type FROM run_events WHERE run_id = %s ORDER BY sequence_no",
                                     run_id)]


def _witness(dsn, point, run_id):
    """What a recovered run must hold for its re-run to show FR-214: (ok, why)."""
    kinds = _kinds(dsn, run_id)
    resumed = kinds.count("RunResumed")
    if point == "final":
        return resumed == 0, f"{resumed} RunResumed; finished from its stored terminal event"
    if point == "compaction":  # (h): its compaction cut off, made again after the resume
        cut = kinds.index("RunResumed") if resumed else 0
        early = kinds[:cut]
        ok = resumed == 1 and "ContextCompacted" not in early and kinds.count("ContextCompacted") == 1
        return ok, f"{resumed} RunResumed, ContextCompacted {kinds.count('ContextCompacted')}, none before the resume"
    if point == "ex52-compacted":
        cut = kinds.index("RunResumed") if resumed else 0
        ok = resumed == 1 and "ContextCompacted" in kinds[:cut]
        return ok, f"{resumed} RunResumed, compacted {kinds.count('ContextCompacted')} time(s), once before the resume"
    if point in ("between-turns", "ex52-lost"):
        notices = EX51._rows(dsn, "SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content = %s",
                             run_id, WORKSPACE_LOST)[0][0]
        asked = kinds.count("ApprovalDecided")
        ok = resumed == 1 and notices == 1 and (point != "ex52-lost" or asked == 1)
        return ok, f"{resumed} RunResumed, {notices} lost-workspace notice(s), {asked} decision(s)"
    if point == "recovering":
        return resumed == 2, f"{resumed} RunResumed"
    return resumed == 1, f"{resumed} RunResumed"


async def recovered_runs(dsn, work, tenant, ledger, shared):
    """M66's runs: [(kind, run_id, spec, config, (ok, why))], and the failures met building them."""
    runs, failed = [], []
    spec, general = agent66()
    log = EX49._logging(str(work / "ex52-m66.jsonl"))
    Path(log).touch()
    async with runner66(dsn, log, chosen=shared) as live:
        config = config66(general, tenant, "compaction")
        done = await live.run(spec, task("compaction"), config)
        kinds = _kinds(dsn, done.run_id)
        runs.append(("a compacted run", done.run_id, spec, config,
                     (done.status is RunStatus.COMPLETED and "ContextCompacted" in kinds,
                      f"{done.status.value}, compacted {kinds.count('ContextCompacted')} time(s)")))

        config = config66(general, tenant, "child")
        done = await live.run(spec, task("child"), config)
        children = EX51._rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", done.run_id)[0][0]
        runs.append(("a delegating run", done.run_id, spec, config,
                     (done.status is RunStatus.COMPLETED and children == 1, f"{done.status.value}, {children} child")))
        ledger.record()
        own = [Decimal(p["cost_usd"]) for p in EX49._events(dsn, done.run_id, "ModelCalled")]
        child = [Decimal(p["cost_usd"]) for (p,) in EX51._rows(
            dsn, "SELECT payload FROM run_events WHERE event_type = 'ModelCalled' AND run_id IN"
                 " (SELECT run_id FROM runs WHERE parent_run_id = %s)", done.run_id)]

        # The stop depends on the child's spend: under the ceiling with the parent's first call alone, over
        # it once the child's calls are charged.
        ceiling = own[0] + sum(child) / 2
        config = replace(config66(general, tenant, "ex52-delegated"),
                         budget=BudgetPolicy(run_ceiling_usd=ceiling))
        done = await live.run(spec, task("ex52-delegated"), config)
        calls = len(EX49._events(dsn, done.run_id, "ModelCalled"))
        runs.append(("a run whose budget stop depends on its child's spend", done.run_id, spec, config,
                     (done.error == "budget_exceeded" and calls == 1 and own[0] < ceiling,
                      f"{done.error} after {calls} model call(s); its own spend {own[0]} under {ceiling}")))
    ledger.record()

    for point in [*POINTS66, "abandoned"]:
        try:
            run_id = await _killed(dsn, work, tenant, point, shared)
        except Exception as exc:  # noqa: BLE001 - one point's failure is reported, the rest still run
            failed.append((f"built: a run killed at crash point {point}", False, f"{type(exc).__name__}: {exc}"[:300]))
            continue
        finally:
            ledger.record()
        if point == "abandoned":
            reasons = [p.get("reason") for p in EX49._events(dsn, run_id, "RunCancelled")]
            runs.append(("an abandoned run", run_id, spec, config66(general, tenant, point),
                         (reasons == ["ex52 abandoned"], f"cancelled {reasons}")))
            continue
        kind = {"ex52-lost": "a run recovered with its workspace lost, a call of its turn needing approval",
                "ex52-compacted": "a run killed after its compaction, before its next turn",
                "compaction": "a run killed at crash point (h), its compaction cut off"}.get(
            point, f"a run recovered at crash point {point}")
        runs.append((kind, run_id, spec, config66(general, tenant, point), _witness(dsn, point, run_id)))
    return runs, failed


def _changes66(dsn, docker, log, shared, by_kind):
    """M66's changes: (label, kind, make(spec, config) -> (Runner, spec, config), where it first diverges)."""
    first = {}
    for kind, at in (("a compacted run", "compaction"), ("a run recovered at crash point model-call", "resumed")):
        if kind in by_kind:
            payloads = EX49._events(dsn, by_kind[kind][0], "ModelCalled")
            turns = [p["turn"] for p in payloads if (p.get("purpose") == "compaction") == (at == "compaction")]
            first[kind] = turns[0] if at == "compaction" else turns[-1]

    def again(spec, config):
        return runner(dsn, docker, log, shared=shared), spec, config

    def raised(spec, config):
        return again(spec, replace(config, context_policy=replace(config.context_policy, context_window=1_000_000)))

    def asking(spec, config):
        return again(replace(spec, delegate=replace(spec.delegate, approval=ApprovalPolicy.REQUIRE_APPROVAL)), config)

    def after_resume(spec, config):
        at = first["a run recovered at crash point model-call"]
        return runner(dsn, docker, log, hook=Changed("before_model", at), shared=shared), spec, config

    return [
        ("the compaction policy's threshold raised asks for a turn's call where the record compacted",
         "a compacted run", raised, (first.get("a compacted run"), "purpose")),
        ("a before_model hook changing only the turn after a resume diverges at that turn's request",
         "a run recovered at crash point model-call", after_resume,
         (first.get("a run recovered at crash point model-call"), "request")),
        ("Delegation.approval now asking, with no decision recorded, diverges at the delegate_task call",
         "a delegating run", asking, (1, "approval")),
    ]


async def recovered(dsn, docker, work, tenant, ledger, replays, log):
    """FR-214: each M66 run re-run with its own spec and config, then with one change at a time."""
    checks = []
    shared = Provider(EX49.provider(False))
    try:
        runs, failed = await recovered_runs(dsn, work, tenant, ledger, shared)
    finally:
        EX49._logging(log)  # the tools log to this example's own file again
    checks += failed
    again = runner(dsn, docker, log, shared=shared)
    by_kind = {kind: (run_id, spec, config) for kind, run_id, spec, config, _ in runs}
    async with again:
        for kind, run_id, spec, config, (ok, why) in runs:
            result = await replays(again, run_id, spec, config)
            terminal = [k for k in _kinds(dsn, run_id) if k in ("RunCompleted", "RunFailed", "RunCancelled")]
            stored = EX51._rows(dsn, "SELECT payload FROM run_events WHERE run_id = %s AND event_type = %s"
                                     " ORDER BY sequence_no DESC LIMIT 1", run_id, terminal[-1])[0][0] if terminal else {}
            end = (stored.get("status"), stored.get("reason"))
            checks.append((f"re-run with its own spec and config, no divergence, its recorded end: {kind}",
                           ok and result.divergence is None and (result.status.value, result.reason) == end,
                           f"recorded {end}; re-run {_end(result)}; {why}"))
    for label, kind, make, expected in _changes66(dsn, docker, log, shared, by_kind):
        if kind not in by_kind:
            checks.append((label, None, f"{kind} was not recorded"))
            continue
        run_id, spec, config = by_kind[kind]
        rerunner, spec, config = make(spec, config)
        async with rerunner:
            result = await replays(rerunner, run_id, spec, config)
        found = None if result.divergence is None else (result.divergence.turn, result.divergence.subject)
        checks.append((label, found == expected and (result.status, result.reason) == (RunStatus.FAILED, "diverged"),
                       f"expected {expected}, found {_end(result)}"))
    return checks


def _plan():
    from agentsdk.plan import BudgetReservation, PlanNode, PlanVersion

    return PlanVersion(plan_id=str(uuid.uuid4()), version=1, run_id=str(uuid.uuid4()), nodes=(
        PlanNode(node_id="a", objective="x", assigned_role="worker",
                 budget_reservation=BudgetReservation(usd=Decimal("0.5"))),))


async def offline() -> list[tuple[str, bool | None, str | None]]:
    """In memory nothing is stored to re-run: replay is refused RunNotReplayable('in-memory store')."""
    held = Runner({"m": EX49.ScriptedModel()}, tools=EX49.tools(), model_registry=EX49.registry())
    label = "in memory, a re-run is refused: RunNotReplayable('in-memory store'), naming no run"
    run_id = str(uuid.uuid4())
    async with held:
        try:
            await held.replay(run_id, spec_of(), cfg("SYN-ex52-offline"))
            return [(label, False, "it was not refused")]
        except RunNotReplayable as exc:
            return [(label, exc.reason == "in-memory store" and run_id not in str(exc), exc.reason)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--postgres", action="store_true", help="PostgreSQL (DATABASE_URL), scripted models")
    mode.add_argument("--offline", action="store_true", help="in memory: what is refused")
    mode.add_argument("--owner", nargs=3, metavar=("POINT", "TENANT", "LOG"), help=argparse.SUPPRESS)
    parser.add_argument("--recover", help=argparse.SUPPRESS)
    parser.add_argument("--die", help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="the workspace runs on DockerProvider")
    args = parser.parse_args()
    if args.owner:
        return _owner(*args.owner, args.recover, args.die)
    if args.offline:
        failed = EX51.report(asyncio.run(offline()))
        print("[SKIP] runs re-run from the store need Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] --postgres needs DATABASE_URL")
        return 1
    os.environ["DATABASE_URL"] = dsn  # example 49's helpers read it
    return 1 if EX51.report(asyncio.run(postgres(dsn, args.docker))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
