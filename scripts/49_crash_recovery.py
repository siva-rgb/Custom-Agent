"""49 - Crash recovery: a run killed while running is recovered by another process, or abandoned.

On PostgreSQL a top-level run records every tool turn as it goes (FR-202). When its process dies at
any point, another process lists it recoverable once its lease lapses, resumes it with the same spec
and configuration, and it completes from its last stored step (FR-204): a model call cut off is made
again; a finished call never runs again, nor a `before_tool` hook once its batch's prepare record was
written; a started call of an idempotent tool runs again with its same key and any other is
`OutcomeUnknown`; the cost is unknown from the crash on, and known after a clean pause. A run nobody
will recover is abandoned in one transaction (FR-205).

A process drives a general agent and kills itself (exit 17) at each crash point in turn, through a
store and event sink this script wraps around the SDK's in that process alone -- no seam in the SDK:

  before the task is written; during a model call; after the assistant message, before any call;
  while a batch is prepared; while a batch with a call awaiting approval is paused, and before its
  pause write; while a call of a tool not idempotent runs, and an idempotent one; in a parallel batch
  with some calls finished and one started; between two batches; after every call finished, before
  the TOOL message; between turns; during a compaction; while a delegated child runs; with an input
  request pending; during an MCP call; after a final answer, before the terminal write; and while
  being recovered.

Each check names its subject with a store witness: the turn record's rows at the kill, the calls
each tool and the MCP server record with their keys, the run's events, its row and its workspace.

Run it
  python scripts/49_crash_recovery.py --offline            # in memory: what is refused
  python scripts/49_crash_recovery.py --postgres           # PostgreSQL (DATABASE_URL), FakeProvider
  python scripts/49_crash_recovery.py --postgres --docker  # PostgreSQL and Docker

Docker needs the image below on the host:
  docker pull python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
"""

# No `from __future__ import annotations`: the MCP server below is built from its functions'
# annotations, which must evaluate where they are defined.
import argparse
import asyncio
import json
import os
import site
import statistics
import subprocess
import sys
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

SERVER = "intake"
KILLED = 17
PACKAGES = [p for p in site.getsitepackages() if p.endswith("site-packages")][0]


def serve() -> None:
    """The MCP server, in a child process: `stamp` (idempotent) records each key it receives, and
    `register` asks for input. Never imports the SDK."""
    packages = sys.argv[sys.argv.index("--serve") + 1]
    site.addsitedir(packages)
    # First on the path: the base interpreter's own, older `mcp` drops a request's metadata, the key.
    sys.path.insert(0, packages)
    log = sys.argv[sys.argv.index("--log") + 1]
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult, ToolAnnotations

    app = MCPServer(SERVER, log_level="WARNING")

    @app.tool(annotations=ToolAnnotations(idempotentHint=True))
    async def stamp(ctx: Context) -> str:
        """Stamp the record; safe to repeat."""
        meta = ctx.request_context.meta
        if meta is not None and not isinstance(meta, dict):
            meta = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else dict(meta)
        key = (meta or {}).get("agentsdk/idempotency_key")
        with open(log, "a", encoding="utf-8") as out:
            out.write(json.dumps({"tool": "intake__stamp", "key": key, "pid": os.getppid()}) + "\n")
        if os.path.exists(log + ".hang"):
            os.remove(log + ".hang")  # held once: the recovery's call returns
            await asyncio.sleep(30)  # bounded: a killed owner's server ends on its own
        return "stamped"

    @app.tool()
    async def register(ctx: Context) -> str | InputRequiredResult:
        """Register the person: asks who they are."""
        answer = (ctx.input_responses or {}).get("who")
        if answer is None:
            return InputRequiredResult(input_requests={"who": ElicitRequest(params=ElicitRequestFormParams(
                message="Who is joining?", requested_schema={"type": "object", "properties": {
                    "name": {"type": "string"}}, "required": ["name"]}))}, request_state="asked")
        return f"registered ({answer.action})"

    app.run()


if "--serve" in sys.argv:  # before any SDK import: the server process needs none
    serve()
    raise SystemExit(0)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentsdk import Persistence, RunStatus, Runner  # noqa: E402
from agentsdk.budget import BudgetPolicy  # noqa: E402
from agentsdk.context_policy import ContextPolicy  # noqa: E402
from agentsdk.delegation import DELEGATE_TOOL  # noqa: E402
from agentsdk.errors import RunNotResumable  # noqa: E402
from agentsdk.events import EventType  # noqa: E402
from agentsdk.hooks import HookOutcome, RuntimeHook  # noqa: E402
from agentsdk.identity import PrincipalContext  # noqa: E402
from agentsdk.mcp import StdioServer  # noqa: E402
from agentsdk.model import ModelResponse, StopReason, Usage  # noqa: E402
from agentsdk.presets import general_agent  # noqa: E402
from agentsdk.primitives import Message, Role, ToolCall  # noqa: E402
from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, ModelRegistry  # noqa: E402
from agentsdk.scope import ToolScope  # noqa: E402
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec  # noqa: E402
from agentsdk.workspace import DockerProvider, FakeProvider  # noqa: E402

LEASE = 5
PROJECT = "p-ex49"
IMAGE = "python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"
FAKE_IMAGE = "fake/workspace@sha256:" + "0" * 64
APPROVER = PrincipalContext(agent_principal="example-49", user_principal="approver")
NOTE = "written before the stop"
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}
BULK = "x" * 120_000  # a tool result large enough to make the next turn compact


def call(name, **arguments):
    return (name, arguments)


# Each crash point's turns, in order; a turn is the calls one assistant message makes. The run then
# answers. Its process is killed at the point's boundary (KILLS); `between_turns` is where a killed
# point's recovery is itself killed, for `recovering`.
PLANS = {
    "before-task": [],
    "model-call": [[call("quick_a")]],
    "after-assistant": [[call("once")]],
    "preparing": [[call("once")]],
    "paused": [[call("ask")]],
    "pause-unwritten": [[call("ask")]],
    "not-idempotent": [[call("once")]],
    "idempotent": [[call("again")]],
    "parallel": [[call("quick_a"), call("quick_b"), call("slow")]],
    "between-batches": [[call("quick_a"), call("quick_b"), call("once")]],
    "all-finished": [[call("quick_a")]],
    "between-turns": [[call("write_workspace_file", path="notes.txt", content=NOTE)],
                      [call("read_workspace_file", path="notes.txt")]],
    "compaction": [[call("quick_a")], [call("bulky")]],
    "child": [[call(DELEGATE_TOOL, objective="child49: answer ok", files=[])]],
    "input": [[call(f"{SERVER}__register")]],
    "mcp": [[call(f"{SERVER}__stamp")]],
    "final": [],
    "recovering": [[call("quick_a")], [call("quick_b")]],
    "command": [[call("run_command", argv=["sleep", "30"])], [call("run_command", argv=["sh", "-c", "sleep 4; echo survived"])]],
    "abandoned": [[call("quick_a"), call("once")]],
    "unrecorded": [[call("once")]],
    "reap": [[call("run_command", argv=["sleep", "0"])]],
}
POINTS = [p for p in PLANS if p not in ("command", "abandoned", "unrecorded", "reap")]
TOOLS = ("quick_a", "quick_b", "slow", "once", "again", "bulky", "ask")


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


class ScriptedModel:
    """Plays a point's plan, found by the `ex49:<point>:` marker in its task; the next turn is the one
    after the highest turn its call ids name, so a compacted history keeps its place. A compaction is
    summarised -- the task stays whole, so its request has no marker; a child answers at once."""

    def __init__(self, die_at=None):
        self.die_at = die_at  # (point, turn): this process is killed as that turn's model call is made

    async def send(self, request):
        text = "\n".join(m.content or "" for m in request.messages)
        if "child49" in text and "ex49:" not in text:
            if STATE["die"] == "child":
                os._exit(KILLED)
            return respond("ok")
        if text.startswith("--- turns to summarise"):
            return respond("summary of the earlier turns")
        marker = next(w for w in text.replace("\n", " ").split() if w.startswith("ex49:"))
        point = marker.split(":")[1]
        done = [int(c.id.split("-")[0][1:]) for m in request.messages for c in m.tool_calls]
        done += [int(r.tool_call_id.split("-")[0][1:]) for m in request.messages for r in m.tool_results]
        turn = max(done) + 1 if done else 0
        if self.die_at == (point, turn + 1):
            os._exit(KILLED)
        plan = PLANS[point]
        if turn < len(plan):
            return respond(calls=[ToolCall(id=f"t{turn}-{i}", name=name, arguments=args)
                                  for i, (name, args) in enumerate(plan[turn])])
        return respond(f"done {marker}")


# This process's own: the file its tools and hook record to, and, in an owner process, where it is
# killed. The driver's `die` stays None.
STATE: dict = {"log": None, "die": None}


def _logging(log):
    STATE["log"] = log
    return log


def _log(entry):
    with open(STATE["log"], "a", encoding="utf-8") as out:
        out.write(json.dumps({**entry, "pid": os.getpid()}) + "\n")


def tools() -> list[Tool]:
    """The example's own tools. Each records its call and key; in the owner process the one its point
    names kills it mid-call."""
    def make(name, idempotent=False, safe=False, policy=ApprovalPolicy.AUTO, cap=None):
        async def fn(*, scope: ToolScope) -> str:
            _log({"tool": name, "key": scope.idempotency_key, "run": scope.run_id})
            die = STATE["die"]
            if (die, name) in (("not-idempotent", "once"), ("idempotent", "again"), ("abandoned", "once"),
                               ("unrecorded", "once")):
                os._exit(KILLED)
            if die == "parallel" and name == "slow":
                await _finished(scope.run_id, 2)  # the others finished, this one started
                os._exit(KILLED)
            return BULK if name == "bulky" else f"{name} ran"
        fields = {} if cap is None else {"max_output_chars": cap}
        return Tool(spec=ToolSpec(name=name, description=name, input_schema=SCHEMA, idempotent=idempotent,
                                  concurrency_safe=safe, approval_policy=policy, **fields), fn=fn)

    return [make("quick_a", safe=True), make("quick_b", safe=True), make("slow", safe=True), make("once"),
            make("again", idempotent=True), make("bulky", cap=200_000),
            make("ask", policy=ApprovalPolicy.REQUIRE_APPROVAL)]


async def _finished(run_id, count):
    import psycopg

    while True:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
            row = conn.execute("SELECT finished FROM paused_turns WHERE run_id = %s", (run_id,)).fetchone()
        if row is not None and len(row[0]) >= count:
            return
        await asyncio.sleep(0.05)


class Hooks(RuntimeHook):
    """Records each before_tool; in the owner process at `preparing`, kills it in the first one."""

    def before_tool(self, tool_call):
        _log({"hook": tool_call.name})
        if STATE["die"] == "preparing":
            os._exit(KILLED)
        return HookOutcome()


def registry() -> ModelRegistry:
    pricing = ModelPricing(input=Decimal("0.0001"), output=Decimal("0.001"))
    return ModelRegistry([ModelEntry(provider="example", model_id="scripted", model_version="1",
                                     adapter_version="example/1",
                                     capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=pricing))])


def agent(docker: bool):
    general = general_agent(model="m:scripted", image=IMAGE if docker else FAKE_IMAGE,
                            budget=BudgetPolicy(run_ceiling_usd=Decimal("5")), registry=registry(), delegate=True,
                            max_turns=10, context_policy=ContextPolicy(compact_at=None))
    spec = replace(general.spec, tool_profile=(*general.spec.tool_profile, *TOOLS, f"{SERVER}__*"))
    return spec, general


def config(general, tenant, point):
    cfg = general.config(tenant_id=tenant, project_id=PROJECT)
    if point == "compaction":  # FR-78: this point's run compacts before its second turn
        cfg = replace(cfg, context_policy=ContextPolicy(context_window=20_000, keep_recent_turns=1))
    return cfg


async def _sleep(cmd):
    await asyncio.sleep(float(cmd.argv[1]))
    return 0


async def _sh(cmd):
    await asyncio.sleep(4)
    cmd.out("survived\n")
    return 0


def provider(docker: bool):
    return DockerProvider() if docker else FakeProvider(commands={"sleep": _sleep, "sh": _sh})


def server(log: str) -> StdioServer:
    """One configuration in every process: the manifest records it, and a resume compares it (NFR-36)."""
    return StdioServer(alias=SERVER, command=sys._base_executable,
                       args=(os.path.abspath(__file__), "--serve", PACKAGES, "--log", log), approval="never",
                       connect_timeout=120, trusted=True)


def runner(dsn, docker, log, *, die_at=None, chosen=None) -> Runner:
    return Runner({"m": ScriptedModel(die_at)}, tools=tools(), hook=Hooks(), model_registry=registry(),
                  workspace_provider=chosen or provider(docker), mcp_servers=[server(log)],
                  persistence=None if dsn is None else Persistence.postgres(dsn, create_schema=False),
                  lease_seconds=LEASE)


# --- the owner process: killed at its point ----------------------------------------------------------

def _kill_at(point: str) -> None:
    """Wraps the SDK's store and event sink, in this process only, to kill it at `point`'s boundary."""
    from agentsdk import postgres

    def wrap(cls, name, before=None, after=None):
        real = getattr(cls, name)

        def wrapped(self, *args, **kwargs):
            if before is not None and before(*args, **kwargs):
                os._exit(KILLED)
            result = real(self, *args, **kwargs)
            if after is not None and after(*args, **kwargs):
                os._exit(KILLED)
            return result
        setattr(cls, name, wrapped)

    finished = []
    rules = {
        "before-task": lambda: wrap(postgres.PostgresRunStore, "start_run", before=lambda *a, **k: True),
        "after-assistant": lambda: wrap(postgres.PostgresSessionStore, "append_turn",
                                        after=lambda run_id, message, *a, **k: bool(message.tool_calls)),
        "paused": lambda: wrap(postgres.PostgresInterruptionStore, "append_pause", after=lambda *a, **k: True),
        "pause-unwritten": lambda: wrap(postgres.PostgresInterruptionStore, "append_pause",
                                        before=lambda *a, **k: True),
        "between-batches": lambda: wrap(postgres.PostgresRunStore, "paused_call_finished",
                                        after=lambda *a, **k: finished.append(1) or len(finished) == 2),
        "all-finished": lambda: wrap(postgres.PostgresRunStore, "paused_call_finished", after=lambda *a, **k: True),
        "between-turns": lambda: wrap(postgres.PostgresSessionStore, "append",
                                      after=lambda run_id, message, **k: message.role is Role.TOOL),
        "recovering": lambda: wrap(postgres.PostgresSessionStore, "append",
                                   after=lambda run_id, message, **k: message.role is Role.TOOL),
        "compaction": lambda: wrap(postgres.PostgresSessionStore, "append_with_event",
                                   before=lambda *a, **k: a[3] is EventType.CONTEXT_COMPACTED),
        "final": lambda: wrap(postgres.PostgresRunStore, "finish_run", before=lambda *a, **k: True),
    }
    if point in rules:
        rules[point]()


def _watch(run_id: str, point: str, log: str) -> None:
    """For the points decided outside the SDK's calls: killed once its input request is stored, once
    the MCP server recorded its call, or once its command has started."""
    import psycopg

    def watching():
        while True:
            if point == "input":
                with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
                    if conn.execute("SELECT 1 FROM interruptions WHERE run_id = %s AND kind <> 'tool_approval'",
                                    (run_id,)).fetchone():
                        os._exit(KILLED)
            elif point == "mcp":
                if any(json.loads(line).get("tool") == f"{SERVER}__stamp" for line in Path(log).read_text().splitlines()):
                    os._exit(KILLED)
            elif point == "command":
                with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
                    if conn.execute("SELECT 1 FROM run_events WHERE run_id = %s AND event_type ="
                                    " 'WorkspaceCommandStarted'", (run_id,)).fetchone():
                        time.sleep(1)
                        os._exit(KILLED)
            time.sleep(0.05)
    threading.Thread(target=watching, daemon=True).start()


async def owner(point: str, tenant: str, docker: bool, log: str, recover: str | None) -> int:
    """Starts the point's run -- or, with `recover`, resumes that run -- and is killed at its point."""
    _kill_at(point if recover is None else "")
    spec, general = agent(docker)
    die_at = (point, 2) if point == "model-call" or recover is not None else None
    if point == "mcp" and recover is None:
        Path(log + ".hang").touch()  # the server holds this call, so the process is killed during it
    held = runner(os.environ["DATABASE_URL"], docker, log, die_at=die_at)
    cfg = config(general, tenant, point)
    if recover is not None:
        handle = await held.resume(recover, spec, cfg)
    else:
        handle = await held.start(spec, f"ex49:{point}:{uuid.uuid4().hex[:8]} do the steps", cfg)
    print(f"RUN {handle.run_id}", flush=True)
    _watch(handle.run_id, point, log)
    result = await handle.result()
    print(f"END {result.status.value} {result.error}", flush=True)
    return 0


# --- the store, read as the witness ----------------------------------------------------------------

def _rows(dsn, sql, *args):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        cursor = conn.execute(sql, args)
        return cursor.fetchall() if cursor.description is not None else []


def _record(dsn, run_id):
    found = _rows(dsn, "SELECT prepared, started, finished, paused FROM paused_turns WHERE run_id = %s", run_id)
    if not found:
        return None
    prepared, started, finished, paused = found[0]
    return {"prepared": sorted(int(i) for i in prepared), "started": sorted(started),
            "finished": sorted(int(i) for i in finished), "paused": paused}


def _written(dsn, run_id):
    """What a refusal must leave as it was."""
    return (_rows(dsn, "SELECT owner, lease_expires_at, status FROM runs WHERE run_id = %s", run_id),
            *[_rows(dsn, f"SELECT count(*) FROM {t} WHERE run_id = %s", run_id)[0][0]
              for t in ("run_events", "messages", "interruptions", "paused_turns")])


def _events(dsn, run_id, event_type):
    return [r[0] for r in _rows(dsn, "SELECT payload FROM run_events WHERE run_id = %s AND event_type = %s"
                                     " ORDER BY sequence_no", run_id, event_type)]


def _calls(log):
    return [json.loads(line) for line in Path(log).read_text(encoding="utf-8").splitlines() if line.strip()]


async def _lapsed(dsn, run_id):
    deadline = time.monotonic() + LEASE * 4
    while time.monotonic() < deadline:
        if _rows(dsn, "SELECT lease_expires_at < now() FROM runs WHERE run_id = %s", run_id)[0][0]:
            return True
        await asyncio.sleep(0.25)
    return False


def _spawn(point, tenant, docker, log, recover=None):
    argv = [sys.executable, __file__, "--owner", point, tenant, log, "--die",
            "recovering-model" if recover else point] + (["--docker"] if docker else [])
    if recover:
        argv += ["--recover", recover]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = proc.communicate(timeout=300)
    run_id = next((line.split()[1] for line in out.splitlines() if line.startswith("RUN ")), None)
    return proc.returncode, run_id, (out + err)


async def _finish(resumer, tenant, handle):
    """Drives a resumed run to its end, approving each tool approval it asks."""
    async def approving():
        while True:
            for view in await resumer.interruptions(tenant, PROJECT, run_id=handle.run_id, pending_only=True):
                if view.interruption.kind.value == "tool_approval":
                    approved.append(view.interruption.interruption_id)
                    await resumer.decide(tenant, PROJECT, view.interruption.interruption_id, approve=True,
                                         principal=APPROVER)
            await asyncio.sleep(0.05)

    approved: list[str] = []
    task = asyncio.ensure_future(approving())
    try:
        return await asyncio.wait_for(handle.result(), 300), approved
    finally:
        task.cancel()


# --- the demonstration -----------------------------------------------------------------------------

EXPECT = {
    # point: (tools that ran, in the owner and on recovery; tools reported OutcomeUnknown; the cost known)
    "model-call": ({"quick_a": 1}, set(), False),
    "after-assistant": ({"once": 1}, set(), False),
    "preparing": ({"once": 1}, set(), False),
    "paused": ({"ask": 1}, set(), True),
    "pause-unwritten": ({"ask": 1}, set(), False),
    "not-idempotent": ({"once": 1}, {"once"}, False),
    "idempotent": ({"again": 2}, set(), False),
    "parallel": ({"quick_a": 1, "quick_b": 1, "slow": 1}, {"slow"}, False),
    "between-batches": ({"quick_a": 1, "quick_b": 1, "once": 1}, set(), False),
    "all-finished": ({"quick_a": 1}, set(), False),
    "between-turns": ({}, set(), False),
    "compaction": ({"quick_a": 1, "bulky": 1}, set(), False),
    "child": ({}, {DELEGATE_TOOL}, False),
    "input": ({}, {f"{SERVER}__register"}, False),
    "mcp": ({f"{SERVER}__stamp": 2}, set(), False),
    "final": ({}, set(), False),
    "recovering": ({"quick_a": 1, "quick_b": 1}, set(), False),
}


async def postgres(dsn: str, docker: bool) -> list[tuple[str, bool | None, str | None]]:
    checks: list[tuple[str, bool | None, str | None]] = []
    tenant, other = f"SYN-ex49-{uuid.uuid4().hex[:8]}", f"SYN-ex49o-{uuid.uuid4().hex[:8]}"
    Persistence.postgres(dsn, create_schema=True)
    spec, general = agent(docker)
    work = Path(tempfile.mkdtemp(prefix="ex49-"))
    shared = provider(docker)
    try:
        log = _logging(str(work / "probe.jsonl"))
        Path(log).touch()
        await _accept(dsn, docker, log, tenant, spec, general)
        for point in POINTS:
            try:
                checks.append(await _point(dsn, docker, work, tenant, spec, general, point, shared))
            except Exception as exc:  # noqa: BLE001 - one point's failure is reported, the rest still run
                _raised(checks, point, exc)
        checks += await _abandoned_and_refused(dsn, docker, work, tenant, other, spec, general, shared)
        if docker:
            checks += await _command(dsn, docker, work, tenant, spec, general)
        checks.append(await _write_count(dsn, docker, work, tenant, spec, general))
        keys = [c["key"] for c in _calls_all(work) if c.get("key")]
        repeated = {k for k in keys if keys.count(k) > 1}
        tools_repeated = {c["tool"] for c in _calls_all(work) if c.get("key") in repeated}
        checks.append(("every key was distinct, but an idempotent call's run again",
                       bool(keys) and tools_repeated <= {"again", f"{SERVER}__stamp"},
                       f"{len(set(keys))} keys; repeated by {sorted(tools_repeated)}"))
    finally:
        _remove(dsn, [tenant, other])
        if docker:
            _docker_clean([tenant, other])
        shutil.rmtree(work, ignore_errors=True)  # M60 review A7: its work folder removed
    return checks


def _calls_all(work):
    return [c for f in sorted(work.glob("*.jsonl")) for c in _calls(str(f))]


async def _accept(dsn, docker, log, tenant, spec, general):
    """FR-127: the MCP server's tools are usable once a principal accepts their versions."""
    probe = runner(dsn, docker, log)
    async with probe:
        first = await probe.run(spec, "ex49:final:probe say which tools you have", config(general, tenant, "final"))
        hashes = [e.payload["tool_hash"] for e in first.events if e.event_type is EventType.MCP_TOOL_BLOCKED]
        if hashes:
            await probe.accept_tools(tenant, PROJECT, SERVER, hashes, principal=APPROVER)


async def _point(dsn, docker, work, tenant, spec, general, point, shared):
    log = _logging(str(work / f"{point}.jsonl"))
    Path(log).touch()
    before = _rows(dsn, "SELECT count(*) FROM runs WHERE tenant_id = %s", tenant)[0][0]
    code, run_id, err = _spawn(point, tenant, docker, log)
    if code != KILLED:
        return (f"{point}: killed at its point", False, f"exit {code}: {err[-400:]}")
    if point == "before-task":
        after = _rows(dsn, "SELECT count(*) FROM runs WHERE tenant_id = %s", tenant)[0][0]
        return (f"{point}: no run exists without its task", after == before,
                f"{after - before} run(s) written")
    if run_id is None:
        return (f"{point}: killed at its point", False, "it printed no run")
    if not await _lapsed(dsn, run_id):
        return (f"{point}: its lease lapsed", False, "never")
    record = _record(dsn, run_id)
    owner_calls = _calls(log)
    problems = _record_problems(point, record)
    resumer = runner(dsn, docker, log, chosen=shared)
    async with resumer:
        listed = [r for r in await resumer.recoverable(tenant, PROJECT) if r.run_id == run_id]
        if not listed or listed[0].refusal is not None or listed[0].paused != (point == "paused"):
            problems.append(f"listed {listed}")
        if point == "recovering":
            code, _, err = _spawn(point, tenant, docker, log, recover=run_id)
            if code != KILLED:
                problems.append(f"the recovering process was not killed (exit {code}) {err[-300:]}")
            await _lapsed(dsn, run_id)
        handle = await resumer.resume(run_id, spec, config(general, tenant, point))
        result, approved = await _finish(resumer, tenant, handle)
    calls = _calls(log)
    ran = {}
    for c in calls:
        if "tool" in c:
            ran[c["tool"]] = ran.get(c["tool"], 0) + 1
    want_ran, want_unknown, cost_known = EXPECT[point]
    if result.status is not RunStatus.COMPLETED:
        problems.append(f"ended {result.status.value}: {result.error}")
    for tool, count in want_ran.items():
        if ran.get(tool, 0) != count:
            problems.append(f"{tool} ran {ran.get(tool, 0)} times, not {count}")
    unknown = {e["tool"] for e in _events(dsn, run_id, "ToolOutcomeUnknown")}
    if unknown != want_unknown:
        problems.append(f"OutcomeUnknown for {sorted(unknown)}, not {sorted(want_unknown)}")
    if (result.cost_usd is not None) != cost_known:
        problems.append(f"cost {result.cost_usd}")
    resumed = _events(dsn, run_id, "RunResumed")
    if point == "final":
        # FR-204 (M60 review A1): killed after its RunCompleted, it is finished from it: the row only.
        row = _rows(dsn, "SELECT status, cost_usd, lease_expires_at FROM runs WHERE run_id = %s", run_id)
        if row != [("completed", None, None)] or not (result.output or "").startswith("done ex49:final"):
            problems.append(f"finished from its stored event: row {row}, output {result.output!r}")
    elif not resumed or resumed[-1].get("recovered") is cost_known:
        problems.append(f"RunResumed {resumed[-1:] if resumed else None}")
    problems += _hook_problems(point, owner_calls, calls, record)
    problems += _point_problems(dsn, docker, point, run_id, calls, approved)
    return (f"{point}: recovered by another process and completed", not problems,
            "; ".join(problems) or f"record {record}, cost {'known' if cost_known else 'unknown'}")


def _record_problems(point, record):
    """The turn record's rows at the kill (FR-202)."""
    expected = {
        "model-call": None, "after-assistant": {"prepared": [], "started": [], "finished": [], "paused": False},
        "preparing": {"prepared": [], "started": [], "finished": [], "paused": False},
        "paused": {"prepared": [0], "started": [], "finished": [], "paused": True},
        "pause-unwritten": {"prepared": [], "started": [], "finished": [], "paused": False},
        "not-idempotent": {"prepared": [0], "started": [0], "finished": [], "paused": False},
        "idempotent": {"prepared": [0], "started": [0], "finished": [], "paused": False},
        "parallel": {"prepared": [0, 1, 2], "started": [2], "finished": [0, 1], "paused": False},
        "between-batches": {"prepared": [0, 1], "started": [], "finished": [0, 1], "paused": False},
        "all-finished": {"prepared": [0], "started": [], "finished": [0], "paused": False},
        "between-turns": None, "compaction": None, "final": None, "recovering": None,
        "child": {"prepared": [0], "started": [0], "finished": [], "paused": False},
        "input": {"prepared": [0], "started": [0], "finished": [], "paused": False},
        "mcp": {"prepared": [0], "started": [0], "finished": [], "paused": False},
    }[point]
    return [] if record == expected else [f"turn record {record}, not {expected}"]


def _hook_problems(point, owner_calls, calls, record):
    """No before_tool hook ran again once its batch's prepare record was written; one whose batch had
    none ran again on recovery, declared (crash point d)."""
    owner_hooks = [c["hook"] for c in owner_calls if "hook" in c]
    hooks = [c["hook"] for c in calls if "hook" in c]
    again = len(hooks) - len(owner_hooks)
    if point == "preparing":
        return [] if owner_hooks == ["once"] and hooks == ["once", "once"] else [f"hooks {hooks}"]
    if record is not None and record["prepared"] and again:
        prepared_names = {"parallel": {"slow"}, "not-idempotent": {"once"}, "idempotent": {"again"},
                          "paused": {"ask"}, "child": {DELEGATE_TOOL}, "input": {f"{SERVER}__register"},
                          "mcp": {f"{SERVER}__stamp"}}.get(point, set())
        rerun = [h for h in hooks[len(owner_hooks):] if h in prepared_names]
        if rerun:
            return [f"a prepared call's before_tool hook ran again: {rerun}"]
    return []


def _point_problems(dsn, docker, point, run_id, calls, approved):
    problems = []
    if point in ("paused", "pause-unwritten"):
        # No call needing approval ran without its decision: ask ran only in the recovering process,
        # after the approval this script gave.
        if len(approved) != 1 or [c for c in calls if c.get("tool") == "ask" and c["pid"] != os.getpid()]:
            problems.append(f"ask approved {approved}, ran {[c for c in calls if c.get('tool') == 'ask']}")
    # FR-50, FR-204 (M60 review A1): one terminal event at every point -- one stored before the kill
    # ("final") is finished from, never written again.
    ends = sum(len(_events(dsn, run_id, kind)) for kind in ("RunCompleted", "RunFailed", "RunCancelled"))
    if ends != 1:
        problems.append(f"{ends} terminal events")
    if point == "final" and _events(dsn, run_id, "RunResumed"):
        problems.append("a run finished from its stored terminal event wrote RunResumed")
    if point in ("idempotent", "mcp"):
        keys = [c["key"] for c in calls if c.get("tool") in ("again", f"{SERVER}__stamp")]
        if len(keys) != 2 or keys[0] != keys[1] or keys[0] is None:
            problems.append(f"keys {keys}")
    if point == "model-call":
        turns = [e["turn"] for e in _events(dsn, run_id, "ModelCalled")]
        if turns != [1, 2]:
            problems.append(f"ModelCalled turns {turns}")
    if point == "compaction":
        own = [(e["turn"], e.get("purpose")) for e in _events(dsn, run_id, "ModelCalled")]
        if len(_events(dsn, run_id, "ContextCompacted")) != 1 or [t for t, p in own if p != "compaction"] != [1, 2, 3]:
            problems.append(f"ModelCalled {own}")
    if point == "child":
        children = _rows(dsn, "SELECT status FROM runs WHERE parent_run_id = %s", run_id)
        if not children or any(s != "cancelled" for (s,) in children):
            problems.append(f"children {children}")
    if point == "final":
        if _events(dsn, run_id, "ModelCalled").__len__() != 1:
            problems.append("a model call was made again")
    if point == "between-turns":
        [results] = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                              " ORDER BY sequence_no DESC LIMIT 1", run_id)]
        lost = _rows(dsn, "SELECT count(*) FROM workspaces WHERE run_id = %s AND removed_reason = 'lost'", run_id)
        notices = _rows(dsn, "SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content LIKE %s",
                        run_id, "%workspace was lost%")
        if docker and NOTE not in results[0]["content"]:
            problems.append(f"Docker: not reattached with its file: {results[0]['content'][:120]}")
        if not docker and (lost != [(1,)] or notices != [(1,)]):
            problems.append(f"FakeProvider: the loss recorded {lost}, its notice {notices}")
    return problems


async def _abandoned_and_refused(dsn, docker, work, tenant, other, spec, general, shared):
    """A run nobody will recover is abandoned in one transaction, with a complete record; one written
    before M55 (no lease) or before M59 (no turn record) is refused, listed with its refusal, and the
    refusals write nothing; no other tenancy sees it (NFR-63)."""
    checks = []
    runs = {}
    for point in ("abandoned", "unrecorded"):
        log = _logging(str(work / f"{point}.jsonl"))
        Path(log).touch()
        code, run_id, err = _spawn(point, tenant, docker, log)
        if code != KILLED or run_id is None or not await _lapsed(dsn, run_id):
            checks.append((f"{point}: killed", False, f"exit {code}: {err[-300:]}"))
            return checks
        runs[point] = run_id
    _rows(dsn, "UPDATE runs SET lease_expires_at = NULL WHERE run_id = %s", runs["abandoned"])  # as before M55
    _rows(dsn, "DELETE FROM paused_turns WHERE run_id = %s", runs["unrecorded"])  # as before M59
    resumer = runner(dsn, docker, str(work / "abandoned.jsonl"), chosen=shared)
    problems = []
    async with resumer:
        listed = {r.run_id: r.refusal for r in await resumer.recoverable(tenant, PROJECT)}
        if listed.get(runs["abandoned"]) != "no lease" or listed.get(runs["unrecorded"]) != "no turn record":
            problems.append(f"listed {listed}")
        if any(r.run_id in runs.values() for r in await resumer.recoverable(other, PROJECT)):
            problems.append("another tenancy listed them")
        for run_id, reason, cfg in ((runs["abandoned"], "no lease", config(general, tenant, "abandoned")),
                                    (runs["unrecorded"], "no turn record", config(general, tenant, "unrecorded")),
                                    (runs["unrecorded"], "unknown", config(general, other, "unrecorded"))):
            before = _written(dsn, run_id)
            try:
                await resumer.resume(run_id, spec, cfg)
                problems.append(f"{reason}: resumed")
            except RunNotResumable as exc:
                if exc.reason != reason or run_id in str(exc):
                    problems.append(f"refused {exc.reason!r}, not {reason!r}")
            if _written(dsn, run_id) != before:
                problems.append(f"{reason}: the refusal wrote")
        try:
            await resumer.abandon(runs["unrecorded"], other, PROJECT)
            problems.append("abandoned across tenancies")
        except RunNotResumable as exc:
            if exc.reason != "unknown":
                problems.append(f"abandon across tenancies refused {exc.reason!r}")
        checks.append(("refusals raise before anything is written, and are listed with their reasons", not problems,
                       "; ".join(problems) or "no lease, no turn record, another tenancy's unknown"))
        problems = []
        results = {}
        for point, run_id in runs.items():
            results[point] = await resumer.abandon(run_id, tenant, PROJECT, reason=f"ex49 {point}")
    for point, run_id in runs.items():
        result = results[point]
        row = _rows(dsn, "SELECT status, cost_usd, lease_expires_at FROM runs WHERE run_id = %s", run_id)
        [tool] = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'",
                                       run_id)] or [None]
        kinds = [e["error_type"] if e.get("is_error") else "ok" for e in _events(dsn, run_id, "ToolCalled")]
        cancelled = _events(dsn, run_id, "RunCancelled")
        want = ["ok", "OutcomeUnknown"] if point == "abandoned" else ["OutcomeUnknown"]
        if (result.status is not RunStatus.CANCELLED or row != [("cancelled", None, None)] or tool is None
                or kinds != want or [c["reason"] for c in cancelled] != [f"ex49 {point}"]
                or _rows(dsn, "SELECT count(*) FROM paused_turns WHERE run_id = %s", run_id) != [(0,)]):
            problems.append(f"{point}: {result.status.value} {row} {kinds} {cancelled}")
    checks.append(("abandon ends a lapsed or unleased run cancelled, with a complete record", not problems,
                   "; ".join(problems) or "a started call OutcomeUnknown, a finished one kept, cost unknown"))
    return checks


async def _command(dsn, docker, work, tenant, spec, general):
    """Docker: killed while its command runs, the spared workspace's containers are released by the
    next Runner's reaping while its volume survives; recovered, its next command survives another
    Runner's reaping."""
    log = _logging(str(work / "command.jsonl"))
    Path(log).touch()
    code, run_id, err = _spawn("command", tenant, docker, log)
    if code != KILLED or run_id is None:
        return [("Docker: killed while its command ran", False, f"exit {code}: {err[-300:]}")]
    # A dead owner: this host's process with a start time no process has.
    from agentsdk.workspace import owner as workspace_owner

    host, pid, start = workspace_owner.this_owner().rsplit(":", 2)
    _rows(dsn, "UPDATE runs SET owner = %s, lease_expires_at = now() - interval '1 second' WHERE run_id = %s",
          f"{host}:{pid}:{int(start) + 1}:runner:token", run_id)
    [(workspace_id,)] = _rows(dsn, "SELECT workspace_id::text FROM workspaces WHERE run_id = %s", run_id)
    reaper = runner(dsn, docker, log)
    async with reaper:
        await reaper.run(spec, "ex49:reap:first its workspace, which reaps", config(general, f"{tenant}-r", "reap"))
    containers = _docker(["ps", "-aq", "--filter", f"label=agentsdk.workspace={workspace_id}"])
    volumes = _docker(["volume", "ls", "-q", "--filter", f"label=agentsdk.workspace={workspace_id}"])
    checks = [("Docker: a spared workspace's dead containers released while its volume survives",
               not containers and bool(volumes), f"containers {containers}, volumes {volumes}")]
    resumer = runner(dsn, docker, log)
    async with resumer:
        handle = await resumer.resume(run_id, spec, config(general, tenant, "command"))
        await asyncio.sleep(1.5)  # its second command under way
        other = runner(dsn, docker, log)
        async with other:
            await other.run(spec, "ex49:reap:again its workspace, which reaps", config(general, f"{tenant}-r", "reap"))
        result, _ = await _finish(resumer, tenant, handle)
    [results] = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                          " ORDER BY sequence_no DESC LIMIT 1", run_id)]
    checks.append(("Docker: a recovered run's running command survives another Runner's reaping",
                   result.status is RunStatus.COMPLETED and "survived" in results[0]["content"],
                   f"{result.status.value}: {results[0]['content'][:160]}"))
    return checks


async def _write_count(dsn, docker, work, tenant, spec, general):
    """NFR-61: the turn record's store calls, counted exactly, their time measured over 200 or more."""
    from agentsdk import postgres

    counted: dict[str, list[float]] = {}
    wrapped = [(postgres.PostgresSessionStore, "append_turn"), (postgres.PostgresRunStore, "turn_prepared"),
               (postgres.PostgresRunStore, "paused_call_started"), (postgres.PostgresRunStore, "paused_call_finished"),
               (postgres.PostgresInterruptionStore, "append_pause"), (postgres.PostgresSessionStore, "append")]
    reals = {}
    for cls, name in wrapped:
        real = reals[(cls, name)] = getattr(cls, name)

        def timed(self, *args, _real=real, _name=name, **kwargs):
            if _name == "append" and args[1].role is not Role.TOOL:
                return _real(self, *args, **kwargs)
            started = time.perf_counter()
            try:
                return _real(self, *args, **kwargs)
            finally:
                counted.setdefault(_name, []).append((time.perf_counter() - started) * 1000)
        setattr(cls, name, timed)
    log = _logging(str(work / "count.jsonl"))
    Path(log).touch()
    turns = [[call("quick_a") for _ in range(12)] for _ in range(8)] + [[call("ask")]]
    PLANS["count"] = turns
    measured = runner(dsn, docker, log)
    try:
        async with measured:
            handle = await measured.start(spec, f"ex49:count:{uuid.uuid4().hex[:8]} do the steps",
                                          config(general, tenant, "count"))
            result, _ = await _finish(measured, tenant, handle)
    finally:
        for (cls, name), real in reals.items():
            setattr(cls, name, real)
    # Per tool turn: one combined write, one per batch before the first awaiting approval, two per call,
    # one per pause, one TOOL message; and the final answer's own combined write.
    want = {"append_turn": 10, "turn_prepared": 8, "paused_call_started": 97, "paused_call_finished": 97,
            "append_pause": 1, "append": 9}
    got = {name: len(times) for name, times in counted.items()}
    times = [t for ts in counted.values() for t in ts]
    median = statistics.median(times) if times else float("inf")
    return ("NFR-61: the turn record's writes are counted exactly and their median reported",
            result.status is RunStatus.COMPLETED and got == want and len(times) >= 200 and median < 50,
            f"{sum(got.values())} store calls {got}; median {median:.2f} ms over {len(times)}")


def _docker(args):
    out = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    return out.stdout.split()


def _docker_clean(tenants):
    for tenant in tenants + [f"{t}-r" for t in tenants]:
        for kind, listing in (("container", ["ps", "-aq"]), ("volume", ["volume", "ls", "-q"]),
                              ("network", ["network", "ls", "-q"])):
            found = _docker([*listing, "--filter", f"label=agentsdk.tenant={tenant}"])
            if found:
                subprocess.run(["docker", kind, "rm", "-f", *found], capture_output=True, timeout=120)


def _raised(checks, label, exc) -> None:
    checks.append((f"{label}: completed", False, f"{type(exc).__name__}: {exc}"[:400]))


def _remove(dsn, tenants):
    tenants = tenants + [f"{t}-r" for t in tenants]
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", (tenants,))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("interruptions", "standing_decisions", "workspace_commands"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM workspace_snapshots WHERE tenant_id = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM workspaces WHERE run_id = ANY(%s)", (ids,))
        for table in ("mcp_tool_acceptances", "mcp_tool_versions", "artifacts"):
            conn.execute(f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", (tenants,))
        for table in ("paused_turns", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


async def offline() -> list[tuple[str, bool | None, str | None]]:
    spec, general = agent(False)
    work = Path(tempfile.mkdtemp(prefix="ex49-"))
    log = str(work / "offline.jsonl")
    Path(log).touch()
    held = runner(None, False, log)
    checks = []
    async with held:
        for label, attempt in (("recoverable", held.recoverable("SYN-ex49", PROJECT)),
                               ("abandon", held.abandon(str(uuid.uuid4()), "SYN-ex49", PROJECT))):
            try:
                await attempt
                checks.append((f"in memory: {label} is refused", False, "it was not"))
            except RunNotResumable as exc:
                checks.append((f"in memory: {label} is refused", exc.reason == "in-memory store", exc.reason))
    shutil.rmtree(work, ignore_errors=True)  # M60 review A7
    return checks


def report(checks) -> list[str]:
    lines = []
    for label, ok, detail in checks:
        lines.append(f"{'PASS' if ok else 'FAIL'}  {label}" + (f" -- {detail}" if detail else ""))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="in memory: what is refused")
    mode.add_argument("--postgres", action="store_true", help="PostgreSQL, DATABASE_URL")
    mode.add_argument("--owner", nargs=3, metavar=("POINT", "TENANT", "LOG"), help=argparse.SUPPRESS)
    parser.add_argument("--recover", help=argparse.SUPPRESS)
    parser.add_argument("--die", help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="DockerProvider instead of FakeProvider")
    args = parser.parse_args()
    if args.owner:
        point, tenant, log = args.owner
        STATE["log"], STATE["die"] = log, args.die
        return asyncio.run(owner(point, tenant, args.docker, log, args.recover))
    if args.offline:
        checks = asyncio.run(offline())
    else:
        dsn = os.environ.get("DATABASE_URL")
        if not dsn:
            print("DATABASE_URL is not set")
            return 2
        from agentsdk.config import normalise_database_url

        os.environ["DATABASE_URL"] = normalise_database_url(dsn)
        checks = asyncio.run(postgres(os.environ["DATABASE_URL"], args.docker))
    for line in report(checks):
        print(line)
    return 0 if all(ok for _, ok, _ in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
