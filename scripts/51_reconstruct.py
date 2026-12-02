"""51 - Rebuilding a run: a stored run read back turn by turn, and checked against its stored state.

On PostgreSQL `Runner.reconstruct` reads everything stored of one run in one REPEATABLE READ, READ
ONLY transaction and returns a `RunRecord`: its row, manifest, task, children, plans, and its turns,
each a model call with its assistant message, its calls with their results, events, keys,
interruptions and commands (FR-208). `RunRecord.check()` compares the rebuild with the run's stored
state, rule by rule -- results, usage and cost, the end, approvals, keys, turns, setup -- and counts
what each rule examined and exempted, so an empty report is never vacuous (FR-209).

The example builds a run of each kind the store holds -- a plain run, tool turns with a parallel
batch, a decided approval, calls refused at steps 1 to 3, a compaction, a delegating run and its
child, a child cancelled as an orphan by its parent's recovery, a plan run, an MCP run, an MCP run
whose server asks for input (answered once, cancelled once), a run with a workspace command, a
cancelled run, a `max_tokens` end, a budget-stopped run, runs recovered after kills at several of example 49's crash points, an
abandoned run, a run finished from its stored terminal event, and a run still running -- and
expects each rebuild to agree with the store. It then alters one stored fact at a time on
purpose-built runs and expects the discrepancy that names it; shows the snapshot with a barrier;
asks for another tenancy's run; and counts every table's rows around every rebuild. Each check
names its subject with a witness read from the store; a check never exercised fails.

Run it
  python scripts/51_reconstruct.py --postgres   # PostgreSQL (DATABASE_URL); scripted models, FakeProvider
  python scripts/51_reconstruct.py --offline    # in memory: the refusal that stays, then stops

The runs killed at crash points are example 49's, driven by its own processes and helpers.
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
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner  # noqa: E402
from agentsdk.budget import BudgetPolicy  # noqa: E402
from agentsdk.errors import RunNotFound, RunNotReplayable  # noqa: E402
from agentsdk.model import StopReason  # noqa: E402
from agentsdk.permissions import AllowlistPermissionChecker  # noqa: E402
from agentsdk.tools import Tool, ToolSpec  # noqa: E402


def _sibling(name: str, file: str):
    """An earlier example, loaded as a module: its run builders are reused, not rewritten."""
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


EX49 = _sibling("example49", "49_crash_recovery.py")
EX17 = _sibling("example17", "17_orchestrator.py")

PROJECT = EX49.PROJECT  # example 49's processes run in its project; the tenancies are this example's
APPROVER = EX49.APPROVER
RULES = ("results", "usage", "cost", "end", "approvals", "keys", "turns", "setup")
CRASH_POINTS = ("model-call", "parallel", "paused", "compaction", "child", "final", "recovering")
call = EX49.call

# This example's own plans, played by example 49's scripted model (`ex49:<plan>:` in the task).
EX49.PLANS.update({
    "ex51-plain": [],
    "ex51-tools": [[call("quick_a"), call("quick_b"), call("slow")], [call("once")]],
    "ex51-approval": [[call("ask")]],
    "ex51-refused": [[call("nosuch"), call("strict", n="not a number"), call("again"), call("quick_a")]],
    "ex51-input": [[call(f"{EX49.SERVER}__register")], [call(f"{EX49.SERVER}__register")]],
    "ex51-mcp": [[call(f"{EX49.SERVER}__stamp")]],
    "ex51-held": [[call("hold")]],
    "ex51-truncated": [[call("quick_a")]],
    "ex51-budget": [[call("quick_a")], [call("quick_a")], [call("quick_a")], [call("quick_a")]],
    "ex51-two": [[call("quick_a"), call("quick_b")], [call("quick_a")]],
    "ex51-command": [[call("run_command", argv=["sleep", "0"])]],
})
STRICT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
HELD = {"entered": None}


def extra_tools() -> list[Tool]:
    """A tool with a strict schema (a call refused at step 2), and one that holds until cancelled."""
    async def hold() -> str:
        HELD["entered"].set()
        await asyncio.sleep(3600)
        return "held"

    return [Tool(spec=ToolSpec(name="strict", description="strict", input_schema=STRICT), fn=lambda n: f"n={n}"),
            Tool(spec=ToolSpec(name="hold", description="hold", input_schema=EX49.SCHEMA), fn=hold)]


class Stopping:
    """Example 49's model with every answer's stop reason replaced: a `max_tokens` end."""

    def __init__(self, stop):
        self.inner, self.stop = EX49.ScriptedModel(), stop

    async def send(self, request):
        return replace(await self.inner.send(request), stop_reason=self.stop)


def spec_of(*profile, **fields) -> AgentSpec:
    return AgentSpec(id="ex51", instructions="act", preferred_model="m:scripted", tool_profile=tuple(profile), **fields)


def simple(dsn, model=None) -> Runner:
    """A Postgres Runner with example 49's tools, model and priced registry, and no MCP server."""
    return Runner({"m": model or EX49.ScriptedModel()}, tools=[*EX49.tools(), *extra_tools()],
                  model_registry=EX49.registry(), persistence=Persistence.postgres(dsn, create_schema=False),
                  lease_seconds=EX49.LEASE)


def task(plan: str) -> str:
    return f"ex49:{plan}:{uuid.uuid4().hex[:8]} do the steps"


def cfg(tenant, **fields) -> RunConfig:
    return RunConfig(**{"tenant_id": tenant, "project_id": PROJECT, "max_turns": 8, **fields})


# --- the store ---------------------------------------------------------------------------------------

def _rows(dsn, sql, *args):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        cursor = conn.execute(sql, args)
        return cursor.fetchall() if cursor.description is not None else []


def _tables(dsn) -> list[str]:
    return [r[0] for r in _rows(dsn, "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
                                     " ORDER BY tablename")]


def _counts(dsn) -> dict[str, int]:
    """Every table's rows."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in _tables(dsn)}


class Ledger:
    """The run ids this example wrote, recorded as each is built, and every rebuild's row counts."""

    def __init__(self, dsn, tenants):
        self.dsn, self.tenants, self.ids = dsn, tenants, []
        self.rebuilds, self.changed = 0, []

    def record(self) -> list[str]:
        """The runs of this example's tenancies not recorded yet, recorded now, oldest first."""
        found = [r[0] for r in _rows(self.dsn, "SELECT run_id::text FROM runs WHERE tenant_id = ANY(%s)"
                                               " ORDER BY started_at, run_id", list(self.tenants))]
        new = [i for i in found if i not in self.ids]
        self.ids += new
        return new

    async def rebuild(self, reader, run_id, tenant=None):
        """`reconstruct`, with every table's rows counted before and after (NFR-66)."""
        before = _counts(self.dsn)
        try:
            return await reader.reconstruct(run_id, tenant or self.tenants[0], PROJECT)
        finally:
            after = _counts(self.dsn)
            self.rebuilds += 1
            if after != before:
                self.changed.append({t: (before.get(t), after.get(t)) for t in set(before) | set(after)
                                     if before.get(t) != after.get(t)})


def _events(record, kind):
    return [e for e in record.events if e["event_type"] == kind]


# --- the runs of each kind ---------------------------------------------------------------------------

async def build_kinds(dsn, ledger, tenant, work, reader):
    """Builds a run of each kind; returns [(kind, run_id, witness)], witness(record) -> (ok, why),
    and the rebuilds that must be taken while the run is in a state it leaves (running)."""
    kinds: list = []
    early: dict = {}

    def add(kind, run_id, witness):
        kinds.append((kind, run_id, witness))

    EX49._logging(str(work / "ex51.jsonl"))
    Path(EX49.STATE["log"]).touch()
    plain_runner = simple(dsn)
    async with plain_runner:
        done = await plain_runner.run(spec_of(), task("ex51-plain"), cfg(tenant))
        ledger.record()
        add("a plain run", done.run_id, lambda r: (len(r.turns) == 1 and not r.turns[0].calls
                                                   and r.status == "completed", f"{len(r.turns)} turn(s)"))
        call_cost = done.cost_usd

        done = await plain_runner.run(spec_of("quick_a", "quick_b", "slow", "once"), task("ex51-tools"), cfg(tenant))
        ledger.record()
        add("tool turns with a parallel batch", done.run_id,
            lambda r: (max(len(t.calls) for t in r.turns) == 3 and all(c.result and c.tool_called for t in r.turns
                                                                       for c in t.calls),
                       f"calls per turn {[len(t.calls) for t in r.turns]}"))

        handle = await plain_runner.start(spec_of("ask"), task("ex51-approval"), cfg(tenant))
        done, approved = await EX49._finish(plain_runner, tenant, handle)
        ledger.record()
        add("a paused and decided approval", done.run_id,
            lambda r: ([i["decision"]["decision"] for t in r.turns for c in t.calls for i in c.interruptions]
                       == ["approve"], f"approved {len(approved)}"))

        refusing = spec_of("strict", "again", "quick_a",
                           permission_policy=AllowlistPermissionChecker({"strict", "quick_a"}))
        done = await plain_runner.run(refusing, task("ex51-refused"), cfg(tenant))
        ledger.record()

        def refused(r):
            kinds_ = [(c.tool_called[-1]["payload"].get("error_type") if c.tool_called else None)
                      for t in r.turns for c in t.calls]
            return kinds_[:3] == ["ToolNotFound", "ToolValidationError", "ToolPermissionDenied"], f"{kinds_}"
        add("calls refused at steps 1 to 3 (unknown tool, invalid arguments, permission)", done.run_id, refused)

        async with simple(dsn, Stopping(StopReason.MAX_TOKENS)) as truncating:
            done = await truncating.run(spec_of("quick_a"), task("ex51-truncated"), cfg(tenant))
        ledger.record()
        add("a max_tokens end", done.run_id,
            lambda r: ([e["payload"].get("stop_reason") for e in _events(r, "ModelCalled")] == ["max_tokens"]
                       and r.status == "failed", f"{r.status}"))

        ceiling = None if call_cost is None else call_cost * Decimal("2.5")
        done = await plain_runner.run(spec_of("quick_a"), task("ex51-budget"),
                                      cfg(tenant, budget=BudgetPolicy(run_ceiling_usd=ceiling)))
        ledger.record()
        add("a budget-stopped run", done.run_id,
            lambda r, err=done.error: (r.status == "failed" and err == "budget_exceeded", f"{r.status} {err}"))

        # Held in its call: rebuilt while running, then cancelled and rebuilt again.
        HELD["entered"] = asyncio.Event()
        handle = await plain_runner.start(spec_of("hold"), task("ex51-held"), cfg(tenant))
        await asyncio.wait_for(HELD["entered"].wait(), 30)
        ledger.record()
        early["a run still running"] = (handle.run_id, await ledger.rebuild(reader, handle.run_id),
                                        lambda r: (r.status == "running" and r.paused_turn is not None,
                                                   f"{r.status}, turn record {r.paused_turn is not None}"))
        handle.cancel("ex51 cancelled")
        done = await handle.result()
        add("a cancelled run", done.run_id,
            lambda r: (r.status == "cancelled" and len(_events(r, "RunCancelled")) == 1, r.status))

    # Example 49's general agent, its MCP server and FakeProvider: delegation, MCP, input, compaction.
    spec, general = EX49.agent(False)
    await EX49._accept(dsn, False, EX49.STATE["log"], tenant, spec, general)
    ledger.record()
    held = EX49.runner(dsn, False, EX49.STATE["log"])
    async with held:
        done = await held.run(spec, task("child"), EX49.config(general, tenant, "child"))
        [child] = [i for i in ledger.record() if i != done.run_id]
        add("a delegating run", done.run_id, lambda r, c=child: (r.children == [c], f"children {r.children}"))
        add("a delegating run's child", child,
            lambda r, p=done.run_id: (r.parent_run_id == p and r.status == "completed", f"{r.status}"))

        done = await held.run(spec, task("ex51-mcp"), EX49.config(general, tenant, "ex51-mcp"))
        ledger.record()
        add("an MCP run", done.run_id,
            lambda r: ([c.call["name"] for t in r.turns for c in t.calls] == [f"{EX49.SERVER}__stamp"]
                       and any(s.get("mcp") for s in (r.manifest or {}).get("tools_sent") or []),
                       f"{[c.call['name'] for t in r.turns for c in t.calls]}"))

        handle = await held.start(spec, task("ex51-input"), EX49.config(general, tenant, "ex51-input"))
        for action, content in (("accept", {"name": "Ada"}), ("cancel", None)):
            view = await _input(held, tenant, handle.run_id)
            await held.respond(tenant, PROJECT, view.interruption.interruption_id, action=action, content=content,
                               principal=APPROVER)
        done = await asyncio.wait_for(handle.result(), 120)
        ledger.record()
        add("an MCP run whose server asks for input, answered once and cancelled once", done.run_id,
            lambda r: (sorted(i["decision"]["decision"] for t in r.turns for c in t.calls for i in c.interruptions)
                       == ["accept", "cancel"], f"{done.status.value}"))

        done = await held.run(spec, task("compaction"), EX49.config(general, tenant, "compaction"))
        ledger.record()
        add("a compaction", done.run_id,
            lambda r: (any(t.compaction and t.summary is not None for t in r.turns), f"{len(r.turns)} turns"))

        # A workspace command: its row and its WorkspaceCommandEnded join its call (M62 r1 N6).
        done = await held.run(spec, task("ex51-command"), EX49.config(general, tenant, "ex51-command"))
        ledger.record()

        def commanded(r):
            joined = [(len(c.commands), len(c.commands_ended)) for t in r.turns for c in t.calls
                      if c.call["name"] == "run_command"]
            return joined == [(1, 1)] and r.status == "completed", f"{joined} {r.status}"
        add("a run with a workspace command", done.run_id, commanded)

    # A plan run: example 17's orchestrator, its planner and workers scripted.
    orchestrator = EX17.an_orchestrator("worker:scripted")
    planner = Runner({"planner": EX17.ScriptedPlanner(), "worker": EX17.ScriptedWorker()},
                     tools=[orchestrator.tool, *EX17.TOOLS], persistence=Persistence.postgres(dsn, create_schema=False))
    async with planner:
        with contextlib.redirect_stdout(io.StringIO()):
            done = await planner.run(orchestrator.agent, "Release the new version.",
                                     orchestrator.config(tenant_id=tenant, project_id=PROJECT,
                                                         model_override="planner:scripted", max_turns=6))
    nodes = [i for i in ledger.record() if i != done.run_id]
    add("a plan run", done.run_id, lambda r: (len(r.plans) == 2 and len(r.children) == len(nodes) > 0,
                                              f"{len(r.plans)} plan versions, {len(r.children)} children"))
    for node in nodes:
        add("a plan node's run", node, lambda r: (r.parent_run_id is not None, r.status))

    # Example 49's crash points: its own processes killed at each, recovered by another Runner.
    shared = EX49.provider(False)
    built = []
    for point in CRASH_POINTS:
        try:
            check = await EX49._point(dsn, False, work, tenant, spec, general, point, shared)
        except Exception as exc:  # noqa: BLE001 - one point's failure is reported, the rest still run
            check = (f"{point}: recovered", False, f"{type(exc).__name__}"[:200])
        built.append((f"built: killed at crash point {point}, " + check[0].split(": ", 1)[-1], check[1], check[2]))
        new = ledger.record()
        top = [i for i in new if not _rows(dsn, "SELECT 1 FROM runs WHERE run_id = %s AND parent_run_id IS NOT NULL", i)]
        for run_id in top:
            if point == "final":
                add("a run finished from its stored terminal event (crash point final)", run_id,
                    lambda r: (r.status == "completed" and not _events(r, "RunResumed") and r.cost_usd is None,
                               f"{r.status}, cost {r.cost_usd}"))
            else:
                add(f"a run recovered after a kill at crash point {point}", run_id,
                    lambda r: (r.status == "completed" and bool(_events(r, "RunResumed")), r.status))
        for run_id in [i for i in new if i not in top]:
            if point == "child":
                add("a child cancelled as an orphan by its parent's recovery", run_id,
                    lambda r: (r.status == "cancelled" and not [e for e in r.events if e["event_type"] in
                                                                ("RunCompleted", "RunFailed", "RunCancelled")],
                               r.status))
            else:
                add(f"a child of crash point {point}", run_id, lambda r: (True, r.status))

    # An abandoned run: killed, rebuilt while running and lapsed, then abandoned.
    log = EX49._logging(str(work / "abandoned.jsonl"))
    Path(log).touch()
    code, run_id, _ = EX49._spawn("abandoned", tenant, False, log)
    ledger.record()
    if code == EX49.KILLED and run_id and await EX49._lapsed(dsn, run_id):
        early["a run still running, its owner killed and its lease lapsed"] = (
            run_id, await ledger.rebuild(reader, run_id),
            lambda r: (r.status == "running" and r.paused_turn is not None, r.status))
        abandoner = EX49.runner(dsn, False, log, chosen=shared)
        async with abandoner:
            await abandoner.abandon(run_id, tenant, PROJECT, reason="ex51 abandoned")
        add("an abandoned run", run_id,
            lambda r: (r.status == "cancelled" and [e["payload"].get("reason") for e in _events(r, "RunCancelled")]
                       == ["ex51 abandoned"], r.status))
    else:
        built.append(("built: an abandoned run", False, f"killed with exit {code}"))
    ledger.record()
    return kinds, early, built


async def _input(runner, tenant, run_id, timeout=60.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        views = [v for v in await runner.interruptions(tenant, PROJECT, run_id=run_id, pending_only=True)
                 if v.interruption.kind.value != "tool_approval" and v.waiting]
        if views:
            return views[0]
        await asyncio.sleep(0.1)
    raise TimeoutError("no input request")


# --- the alterations ---------------------------------------------------------------------------------

def _alterations(dsn):
    """Each: (the fact altered, the plan its run plays, the profile, the change, the subject expected)."""
    def one(sql):
        def change(run_id):
            return _rows(dsn, sql, run_id)
        return change

    def events_of(run_id, kind):
        return _rows(dsn, "SELECT event_id::text, payload FROM run_events WHERE run_id = %s AND event_type = %s"
                          " ORDER BY sequence_no", run_id, kind)

    def duplicate_key(run_id):
        (_, first), (second, _) = events_of(run_id, "ToolCalled")[:2]
        _rows(dsn, "UPDATE run_events SET payload = jsonb_set(payload, '{idempotency_key}', to_jsonb(%s::text))"
                   " WHERE event_id = %s", first["idempotency_key"], second)

    def skip_turn(run_id):
        second = events_of(run_id, "ModelCalled")[1][0]
        _rows(dsn, "UPDATE run_events SET payload = jsonb_set(payload, '{turn}', to_jsonb((payload->>'turn')::int + 1))"
                   " WHERE event_id = %s", second)

    def event_after(run_id):
        _rows(dsn, "INSERT INTO run_events (event_id, schema_version, sequence_no, event_type, tenant_id, project_id,"
                   " run_id, payload) SELECT %s, 1, max(sequence_no) + 1, 'RunStarted', min(tenant_id),"
                   " min(project_id), run_id, '{}'::jsonb FROM run_events WHERE run_id = %s GROUP BY run_id",
              str(uuid.uuid4()), run_id)

    tool = "UPDATE messages SET tool_results = {} WHERE run_id = %s AND sequence_no = (SELECT min(sequence_no)" \
           " FROM messages WHERE run_id = %s AND role = 'tool')"
    return [
        ("a result removed", "ex51-two", ("quick_a", "quick_b"),
         lambda run_id: _rows(dsn, tool.format("tool_results - 1"), run_id, run_id), "results: turn of message"),
        ("a result out of order", "ex51-two", ("quick_a", "quick_b"),
         lambda run_id: _rows(dsn, tool.format("jsonb_build_array(tool_results->1, tool_results->0)"), run_id, run_id),
         "results: turn of message"),
        ("a usage column changed", "ex51-plain", (),
         one("UPDATE runs SET completion_tokens = completion_tokens + 7 WHERE run_id = %s"), "usage: completion_tokens"),
        ("a cost changed", "ex51-plain", (), one("UPDATE runs SET cost_usd = cost_usd + 0.5 WHERE run_id = %s"),
         "cost_usd"),
        ("the terminal event removed", "ex51-plain", (),
         one("DELETE FROM run_events WHERE run_id = %s AND event_type = 'RunCompleted'"), "end: no terminal event"),
        ("an event after the terminal event", "ex51-plain", (), event_after, "end: events after the terminal event"),
        ("a decision removed from a call that ran", "ex51-approval", ("ask",),
         one("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id FROM interruptions"
             " WHERE run_id = %s)"), "approvals: call t0-0 ran"),
        ("a duplicate key", "ex51-two", ("quick_a", "quick_b"), duplicate_key, "keys: carried by two calls"),
        ("a turn number skipped", "ex51-two", ("quick_a", "quick_b"), skip_turn, "turns"),
        ("the manifest removed", "ex51-plain", (), one("DELETE FROM execution_manifests WHERE run_id = %s"),
         "setup: manifest"),
        ("the task moved", "ex51-plain", (),
         lambda run_id: _rows(dsn, "UPDATE messages SET sequence_no = (SELECT max(sequence_no) + 1 FROM messages"
                                   " WHERE run_id = %s) WHERE run_id = %s AND sequence_no = (SELECT min(sequence_no)"
                                   " FROM messages WHERE run_id = %s)", run_id, run_id, run_id), "setup: task"),
    ]


async def alterations(dsn, ledger, tenant, reader):
    """One stored fact altered at a time, in place, on a run built for it and deleted by its id after."""
    checks = []
    runner_ = simple(dsn)
    async with runner_:
        for fact, plan, profile, change, subject in _alterations(dsn):
            if plan == "ex51-approval":
                handle = await runner_.start(spec_of(*profile), task(plan), cfg(tenant))
                done, _ = await EX49._finish(runner_, tenant, handle)
            else:
                done = await runner_.run(spec_of(*profile), task(plan), cfg(tenant))
            ledger.record()
            before = (await ledger.rebuild(reader, done.run_id)).check().discrepancies
            change(done.run_id)
            found = (await ledger.rebuild(reader, done.run_id)).check().discrepancies
            subjects = [d.subject for d in found]
            rule = subject.split(":")[0]
            ok = (not before and any(s.startswith(subject) for s in subjects)
                  and all(s.split(":")[0] == rule for s in subjects))
            checks.append((f"altered, {fact}: reported as {subject!r}", ok,
                           f"before {[d.subject for d in before]}, after {[(d.subject, d.expected, d.found) for d in found]}"))
            _remove(dsn, [done.run_id], [])
    return checks


# --- the snapshot and the tenancy --------------------------------------------------------------------

async def snapshot(dsn, ledger, tenant, reader):
    """FR-210: between two of the rebuild's reads a second connection commits a message to the run; the
    barrier fires exactly once, the rebuild does not see it, and a fresh rebuild does (as
    tests/test_reconstruct.py's test_a_rebuild_reads_one_snapshot)."""
    import psycopg

    from agentsdk import postgres

    runner_ = simple(dsn)
    async with runner_:
        done = await runner_.run(spec_of(), task("ex51-plain"), cfg(tenant))
    ledger.record()
    real, fired, late = postgres._checkout, [], f"late {uuid.uuid4().hex[:8]}"

    def commit_a_message():
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute("INSERT INTO messages (message_id, run_id, tenant_id, project_id, sequence_no, role, content)"
                          " SELECT %s, %s, %s, %s, max(sequence_no) + 1, 'user', %s FROM messages WHERE run_id = %s",
                          (str(uuid.uuid4()), done.run_id, tenant, PROJECT, late, done.run_id))

    class Proxy:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, *args, **kwargs):
            found = self._conn.execute(sql, *args, **kwargs)
            if str(sql).startswith("SELECT r.status") and not fired:
                fired.append(1)
                commit_a_message()
            return found

    class Wrapped:
        def __init__(self, dsn_):
            self._cm = real(dsn_)

        def __enter__(self):
            return Proxy(self._cm.__enter__())

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

    postgres._checkout = Wrapped
    try:
        first = await reader.reconstruct(done.run_id, tenant, PROJECT)
    finally:
        postgres._checkout = real
    fresh = await ledger.rebuild(reader, done.run_id)
    seen = [m["content"] for m in first.messages]
    return [("the snapshot: a message committed between two of the rebuild's reads is not seen; a fresh rebuild"
             " sees it", fired == [1] and late not in seen and late in [m["content"] for m in fresh.messages],
             f"barrier fired {len(fired)} time(s); first rebuild {len(first.messages)} messages,"
             f" fresh {len(fresh.messages)}")]


async def other_tenancy(dsn, ledger, tenant, other, reader):
    """NFR-67: another tenancy's run is not found, and the refusal names nothing of it; it reads as an
    unknown id does."""
    runner_ = simple(dsn)
    async with runner_:
        done = await runner_.run(spec_of(), task("ex51-plain"), cfg(other))
    ledger.record()
    said = []
    for run_id, tenant_ in ((done.run_id, tenant), (str(uuid.uuid4()), tenant), (done.run_id, f"{other}x")):
        try:
            await ledger.rebuild(reader, run_id, tenant_)
            said.append("rebuilt")
        except RunNotFound as exc:
            said.append(str(exc))
    named = [s for s in said if done.run_id in s or other in s]
    return [("another tenancy's run raises RunNotFound naming nothing of it, as an unknown id does",
             len(set(said)) == 1 and "rebuilt" not in said and not named, f"refusals {said}")]


# --- the demonstration -------------------------------------------------------------------------------

async def postgres(dsn: str) -> list[tuple[str, bool | None, str | None]]:
    checks: list[tuple[str, bool | None, str | None]] = []
    tenant, other = f"SYN-ex51-{uuid.uuid4().hex[:8]}", f"SYN-ex51-o{uuid.uuid4().hex[:7]}"
    Persistence.postgres(dsn, create_schema=True)
    ledger = Ledger(dsn, [tenant, other])
    work = Path(tempfile.mkdtemp(prefix="ex51-"))
    reader = simple(dsn)
    examined = {rule: 0 for rule in RULES}
    try:
        async with reader:
            try:
                kinds, early, built = await build_kinds(dsn, ledger, tenant, work, reader)
            except Exception as exc:  # noqa: BLE001 - reported, the rest still run
                kinds, early, built = [], {}, [("built: every kind of run", False, f"{type(exc).__name__}: {exc}"[:300])]
            checks += built
            rebuilt = [(kind, run_id, await ledger.rebuild(reader, run_id), witness) for kind, run_id, witness in kinds]
            rebuilt += [(kind, run_id, record, witness) for kind, (run_id, record, witness) in early.items()]
            for kind, run_id, record, witness in rebuilt:
                report = record.check()
                for rule, count in report.examined.items():
                    examined[rule] = examined.get(rule, 0) + count
                ok, why = witness(record)
                checks.append((f"rebuilt with no discrepancy: {kind}", not report.discrepancies and ok,
                               f"witness {ok}: {why}; discrepancies "
                               f"{[(d.subject, d.expected, d.found) for d in report.discrepancies]}"
                               f"; examined {report.examined}; exempted {report.exempted}"))
            for kind in EXPECTED_KINDS:
                if not any(k == kind for k, *_ in rebuilt):
                    checks.append((f"rebuilt with no discrepancy: {kind}", None, "never built"))
            checks.append(("over the set, every rule examined at least one subject",
                           all(examined.get(rule, 0) > 0 for rule in RULES) if rebuilt else None,
                           f"examined {examined} over {len(rebuilt)} runs"))
            for step in (alterations, snapshot):
                try:
                    checks += await step(dsn, ledger, tenant, reader)
                except Exception as exc:  # noqa: BLE001
                    checks.append((f"{step.__name__}: completed", False, f"{type(exc).__name__}: {exc}"[:300]))
            try:
                checks += await other_tenancy(dsn, ledger, tenant, other, reader)
            except Exception as exc:  # noqa: BLE001
                checks.append(("other tenancy: completed", False, f"{type(exc).__name__}: {exc}"[:300]))
        checks.append(("a rebuild writes nothing: every table's rows unchanged around every rebuild",
                       None if ledger.rebuilds == 0 else not ledger.changed,
                       f"{ledger.rebuilds} rebuilds; changed {ledger.changed[:3]}"))
    finally:
        ledger.record()
        _remove(dsn, ledger.ids, [tenant, other])
        shutil.rmtree(work, ignore_errors=True)
    left = _left(dsn, [tenant, other])
    checks.append(("every row this example wrote removed by its recorded ids", not left,
                   f"{len(ledger.ids)} runs removed; left {left}"))
    return checks


EXPECTED_KINDS = (
    "a plain run", "tool turns with a parallel batch", "a paused and decided approval",
    "calls refused at steps 1 to 3 (unknown tool, invalid arguments, permission)", "a compaction",
    "a delegating run", "a delegating run's child", "a child cancelled as an orphan by its parent's recovery",
    "a plan run", "an MCP run", "an MCP run whose server asks for input, answered once and cancelled once",
    "a cancelled run", "a max_tokens end", "a budget-stopped run", "a run with a workspace command",
    *[f"a run recovered after a kill at crash point {p}" for p in CRASH_POINTS if p != "final"],
    "an abandoned run", "a run finished from its stored terminal event (crash point final)", "a run still running",
)


def _remove(dsn, ids, tenants):
    """The rows of the runs recorded, by their ids; and the tenancy-keyed rows of this example's tenancies."""
    import psycopg

    ids = list(ids)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s::uuid[]))", (ids,))
        for table in ("interruptions", "standing_decisions", "workspace_commands", "paused_turns", "plan_node_states",
                      "plan_versions", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s::uuid[])", (ids,))
        if tenants:
            for table in ("workspace_snapshots", "workspace_connections", "workspace_commands", "artifacts",
                          "mcp_tool_acceptances", "mcp_tool_versions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s::uuid[])", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s::uuid[]) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


def _left(dsn, tenants) -> dict[str, int]:
    """Every table with a tenancy column, counted for this example's tenancies."""
    tables = [r[0] for r in _rows(dsn, "SELECT table_name FROM information_schema.columns WHERE table_schema ="
                                       " current_schema() AND column_name = 'tenant_id'")]
    left = {}
    for table in tables:
        n = _rows(dsn, f'SELECT count(*) FROM "{table}" WHERE tenant_id = ANY(%s)', tenants)[0][0]
        if n:
            left[table] = n
    return left


async def offline() -> list[tuple[str, bool | None, str | None]]:
    """In memory nothing is stored to rebuild: reconstruct is refused RunNotReplayable('in-memory store')."""
    held = Runner({"m": EX49.ScriptedModel()}, tools=EX49.tools(), model_registry=EX49.registry())
    label = "in memory, reconstruct is refused: RunNotReplayable('in-memory store'), naming no run"
    run_id = str(uuid.uuid4())
    async with held:
        try:
            await held.reconstruct(run_id, "SYN-ex51-offline", PROJECT)
            return [(label, False, "it was not refused")]
        except RunNotReplayable as exc:
            return [(label, exc.reason == "in-memory store" and run_id not in str(exc), exc.reason)]


def report(checks) -> list[str]:
    failed = []
    for label, passed, why in checks:
        if passed is None:
            print(f"[FAIL] not exercised: {label} ({why})")
            failed.append(label)
        else:
            print(f"[{'PASS' if passed else 'FAIL'}] {label}" + ("" if passed else f" -- {why}"))
            if not passed:
                failed.append(label)
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--postgres", action="store_true", help="PostgreSQL (DATABASE_URL), scripted models")
    mode.add_argument("--offline", action="store_true", help="in memory: what is refused")
    args = parser.parse_args()
    if args.offline:
        failed = report(asyncio.run(offline()))
        print("[SKIP] runs rebuilt from the store need Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] --postgres needs DATABASE_URL")
        return 1
    os.environ["DATABASE_URL"] = dsn  # example 49's processes and helpers read it
    return 1 if report(asyncio.run(postgres(dsn))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
