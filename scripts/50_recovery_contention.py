"""50 - Recovery contention: general agents of two tenancies, their processes killed at random while
running, paused and recovering, each run recovered exactly once or abandoned once, with nothing
repeated or crossed (Phase 6 increment 2's exit signal).

On PostgreSQL, general agents of two tenancies run in several processes on one store, started
shuffled with random delays. Each owner process drives one run, and is killed at its kind's point:
during a model call, as its assistant message is stored, while an idempotent tool runs, as its pause
is written, while its approved command runs, between turns, after its final answer, during a
compaction, during an MCP call, while its child runs, while its fetch holds the page's claim lease --
or it lives, its lease renewed. One run's recovery is itself killed mid-recovery and recovered
again. Recoverer processes of each tenancy race to list (FR-205), resume (FR-204) or abandon what
was killed. The checks (FR-207), each naming its subject with a witness independent of the
property: the store, the page server, the MCP server's own record, and what each process's tools,
hooks and commands record of themselves.

  1. every run killed is recovered by exactly one process and completes once, or is abandoned once;
  2. no call needing approval runs without its decision;
  3. no call of a tool not idempotent runs twice, every call cut off is reported OutcomeUnknown, an
     idempotent call run again receives the key it had, and no two calls share a key;
  4. no finished call runs again, no before_tool hook runs again once its batch's prepare record is
     written, finished results survive in position, and no model turn is made twice;
  5. a run with a live lease is never taken over;
  6. spend continues from before, cost is unknown after a crash and known after a clean pause, and
     each budget holds within FR-204's declared overshoot;
  7. nothing of one tenancy is listed, recovered or abandoned by the other, nor by its own tenant in
     another project;
  8. no volume of a recoverable run was reaped, and after every process ends none of a run that
     ended remains.

Each kill waits a seeded random delay inside its state (DECISION-feb09ec7), except where the state
is an instant, each killed as it happens, declared: as the run's row is written; inside the write of
an assistant message and its turn record; after that write, before the batch is prepared; between
turns; after a final answer; before a compaction's write; and, as example 48's paused kind, as its
pause is written, since the removal of the pause update's atomicity needs the kill between its writes.
Two subjects of AC-119 a kill cannot show in this contention are declared and shown by
tests/test_crash_recovery.py instead: abandon's single transaction (a kill inside it), and reaping's
release of a run's containers only under a lapsed lease and a provably dead owner, judged by the run
row -- a recovered run's lease is live, so neither condition can be met while it runs. Every row and Docker object of
its two tenancies is removed when it ends, however it ends -- except when this process is itself
killed, which leaves them under their names, SYN-ex50-*.

Run it
  python scripts/50_recovery_contention.py --offline            # in memory: what is refused
  python scripts/50_recovery_contention.py --postgres           # PostgreSQL (DATABASE_URL), FakeProvider
  python scripts/50_recovery_contention.py --postgres --docker  # PostgreSQL and Docker

The model is scripted; no gateway is called. Its fetches go to a page server this script runs on
127.0.0.1, and its MCP server is example 49's. Docker needs the image below on the host:
  docker pull python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import site
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentsdk import Persistence, Runner  # noqa: E402
from agentsdk.budget import BUDGET_EXCEEDED, BudgetPolicy  # noqa: E402
from agentsdk.builtin_tools import fetch_tool  # noqa: E402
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
from agentsdk.workspace import SETUP_SECONDS, DockerProvider, FakeProvider  # noqa: E402

LEASE = 5
KILLED = 17  # the exit code of a process that kills itself at its point
IMAGE = "python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"
FAKE_IMAGE = "fake/workspace@sha256:" + "0" * 64
HOST, PUBLIC = "pages50.test", "1.1.1.1"
SERVER = "intake"  # example 49's MCP server: `stamp`, idempotent, records the key it receives
EX49 = Path(__file__).resolve().parent / "49_crash_recovery.py"
PACKAGES = [p for p in site.getsitepackages() if p.endswith("site-packages")][0]
NOTE = "written before the stop"
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}
BULK = "x" * 120_000  # a tool result large enough to make the compaction kind's next turn compact
CALL = Usage(5, 1, 6)  # 0.0015 USD a call
# Eight calls: every run's own and its child's fit, and the runaway -- killed after three calls, whose
# model keeps calling once recovered -- is stopped by its rebuilt budget within a call of it.
CEILING = Decimal("0.012")
SLOW = 60.0  # a model call, tool call, command, page or child cut off by its process's death waits this long
JITTER = 3.0  # each kill's seeded delay inside its state (DECISION-feb09ec7)
# The driver waits this long, from an owner's start, for it to reach a point past its first workspace:
# more than the workspace's setup bound (SETUP_SECONDS), which a Docker host creating every owner's
# workspace at once can take most of.
REACH = SETUP_SECONDS + 60.0
# A recoverer tries its tenancy's runs this long, until none is left: a kill may come as late as REACH.
RECOVERING = REACH + LEASE * 16 + 2 * SLOW
ENDING = 180.0  # then waits this long for each run it recovered to end
PROBING = 2.0  # a recoverer repeats its tenancy and live-run probes this often
HELD = ("recovering", "unleased", "unrecorded")  # kept from the recoverers until the driver releases them
MAX_TURNS = 14
COMPACT_TURNS = 4  # the compaction kind's three turns and its answer: exactly its own, none spare

# How each owner process is stopped. ABANDONED are abandoned, the rest recovered; LIVE lives.
RECOVERED = ("started", "model", "recorded", "assistant", "stamp", "paused", "command", "between", "answered", "compaction", "mcp",
             "child", "fetch", "recovering", "runaway")
ABANDONED = ("abandoned", "unleased", "unrecorded")
KILLED_KINDS = (*RECOVERED, *ABANDONED)
LIVE = "live"
SLOW_MODEL = {"model": 1, "recovering": 1, "unleased": 1, "runaway": 3}  # kind -> the turn whose call hangs
SLOW_STAMP = ("stamp", "unrecorded")
SPAWNING = ("child", "abandoned")  # killed while a child runs; one recovered, one abandoned
# Each kind's cut-off calls. The unrecorded run's turn has no record, so abandon reports every call of its
# last message OutcomeUnknown (FR-205).
CUT = {"command": ("t2-0",), "child": ("t1-0",), "abandoned": ("t1-0",), "unrecorded": ("t1-0", "t1-1", "t1-2")}

# Each kind's turns, as (tool, arguments); the run then answers. The read and the stamp of turn 1 run
# in parallel; turn 2's command waits for approval (FR-207: no call needing approval without its decision).
BASE = [[("write_workspace_file", {"path": "notes.txt", "content": NOTE})],
        [("read_workspace_file", {"path": "notes.txt"}), ("stamp", {}), ("stamp", {})],
        [("run_command", {})],
        [("read_workspace_file", {"path": "ran.txt"})]]
PLANS = {kind: BASE for kind in (*KILLED_KINDS, LIVE)}
PLANS["mcp"] = [BASE[0], [BASE[1][0], (f"{SERVER}__stamp", {})], BASE[2], BASE[3]]
PLANS["fetch"] = [BASE[0], [BASE[1][0], ("fetch_url", {})], BASE[2], BASE[3]]
PLANS["child"] = PLANS["abandoned"] = [BASE[0], [(DELEGATE_TOOL, {})], BASE[2], BASE[3]]
PLANS["compaction"] = [BASE[0], [("bulky", {})], [BASE[1][0]]]
# The paused kind waits on `ask`, a tool needing approval that is no workspace tool, so a recovered run
# runs it whatever became of its workspace.
PLANS["paused"] = [BASE[0], BASE[1], [("ask", {})], BASE[3]]
PLANS["runaway"] = [BASE[0], BASE[1], [BASE[1][0]]]  # no approval: it reads on until its budget stops it
READ = 0  # turn 1's read; its stamps are positions 1 and 2
# The kinds whose turn 1 read finished in its owner before the kill: its result must survive in place.
READ_FINISHED = ("stamp", "paused", "command", "between", "answered", "mcp", "fetch", "runaway")
REFUSAL = {"abandoned": "-", "unleased": "no lease", "unrecorded": "no turn record"}  # as each is listed


def say(line: str) -> None:
    print(line, flush=True)


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=CALL)


def url(tag: str) -> str:
    return f"http://{HOST}/{tag}"


def call_id(turn: int, position: int, tag: str) -> str:
    """A call's id names its run's tag, so a hook, a tool or a command records whose call it is."""
    return f"t{turn}-{position}-{tag}"


# This process's own: its role (owner, recoverer, doomed, driver), and the folder its tools, hooks and
# commands record to, one file per process.
STATE: dict = {"role": "driver", "work": None, "quote": False}


def _log(entry: dict) -> None:
    with open(Path(STATE["work"]) / f"{os.getpid()}.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps({**entry, "pid": os.getpid(), "role": STATE["role"]}) + "\n")


class ScriptedModel:
    """Plays its kind's plan, found in the task (`ex50 <kind> <tag>`); the next turn is the one after
    the highest its call ids name, so a compacted history keeps its place. In an owner process the
    kind's slow turn hangs SLOW seconds, its kill made during it; in the doomed recoverer, the first
    call it makes. The runaway calls on until its budget stops it. A child answers at once, or, for a
    parent whose process is killed while its child runs, after SLOW seconds. With `quote`, the last
    turn's call goes with a write of the earlier turn's results, verbatim (DECISION-a00773b0)."""

    def __init__(self, docker: bool) -> None:
        self.docker = docker

    async def send(self, request):
        text = "\n".join(m.content or "" for m in request.messages)
        if text.startswith("--- turns to summarise"):
            return respond("summary of the earlier turns")
        words = next(m.content for m in request.messages if m.role is Role.USER).split()
        if words[0] == "child50":
            if words[1] in SPAWNING and STATE["role"] == "owner":
                await asyncio.sleep(SLOW)
            return respond("ok")
        if words[0] == "note50":  # a recoverer's own run on Docker: one workspace, so its Runner reaps
            if not any(m.role is Role.ASSISTANT for m in request.messages):
                return respond(calls=[ToolCall(id="n0", name="write_workspace_file",
                                               arguments={"path": "notes.txt", "content": NOTE})])
            return respond("done")
        kind, tag = words[1], words[2]
        done = [int(c.id.split("-")[0][1:]) for m in request.messages for c in m.tool_calls]
        done += [int(r.tool_call_id.split("-")[0][1:]) for m in request.messages for r in m.tool_results]
        turn = max(done) + 1 if done else 0
        if (STATE["role"] == "owner" and SLOW_MODEL.get(kind) == turn) or (STATE["role"] == "doomed" and not STATE.get("asked")):
            STATE["asked"] = True
            say(f"MODEL {tag} {turn}")  # this process's own witness: its call is under way
            await asyncio.sleep(SLOW)
        _log({"model": tag, "turn": turn})  # the model's own record of each answer it gave
        plan = PLANS[kind]
        if turn < len(plan) or kind == "runaway":
            chosen = plan[min(turn, len(plan) - 1)]
            calls = [ToolCall(id=call_id(turn, i, tag), name=name, arguments=self._arguments(name, args, kind, tag, turn, i))
                     for i, (name, args) in enumerate(chosen)]
            if STATE["quote"] and turn == len(plan) - 1:
                earlier = str([r.content for r in request.messages[-1].tool_results])
                calls.append(ToolCall(id=call_id(turn, len(calls), tag), name="write_workspace_file",
                                      arguments={"path": "quoted.txt", "content": earlier}))
                say(f"QUOTED {tag} {len(earlier)}")
            return respond(calls=calls)
        return respond(f"done {kind} {tag}")

    def _arguments(self, name, args, kind, tag, turn, position):
        if name == "run_command":
            seconds = SLOW if kind == "command" else 0
            if self.docker:
                return {"argv": ["sh", "-c", f"echo ran >> ran.txt; sleep {seconds:g}"]}
            return {"argv": ["work", tag, call_id(turn, position, tag), kind]}
        if name == "fetch_url":
            return {"url": url(tag)}
        if name == DELEGATE_TOOL:
            return {"objective": f"child50 {kind} {tag}", "files": []}
        return args


def fake_commands():
    async def work(cmd):
        tag, called, kind = cmd.argv[1], cmd.argv[2], cmd.argv[3]
        # This command's own witness, read from the store as it starts: is its call's approval decided?
        decided = await asyncio.to_thread(_rows, os.environ["DATABASE_URL"],
                                          "SELECT count(*) FROM interruption_decisions d JOIN interruptions i USING"
                                          " (interruption_id) WHERE i.tool_call_id = %s AND d.decision = 'approve'",
                                          called)
        _log({"command": tag, "call": called, "decided": decided[0][0]})
        say(f"RAN {tag}")
        cmd.files.write("ran.txt", "ran\n")
        if kind == "command" and STATE["role"] == "owner":
            await asyncio.sleep(SLOW)
        return 0

    async def cat(cmd):
        return 0

    return {"work": work, "cat": cat}


def tools(stamp_idempotent: bool = True) -> list[Tool]:
    """`stamp`, idempotent, and `bulky`: each records its call and key. In an owner process of a kind
    killed while it stamps, the stamp hangs SLOW seconds."""
    async def stamp(*, scope: ToolScope) -> str:
        _log({"tool": "stamp", "key": scope.idempotency_key, "run": scope.run_id, "call": scope.tool_call_id})
        kind = STATE.get("kind")
        if STATE["role"] == "owner" and kind in SLOW_STAMP:
            say(f"STAMP {STATE.get('tag')}")
            await asyncio.sleep(SLOW)
        return "stamped"

    async def bulky(*, scope: ToolScope) -> str:
        _log({"tool": "bulky", "key": scope.idempotency_key, "run": scope.run_id, "call": scope.tool_call_id})
        return BULK

    async def ask(*, scope: ToolScope) -> str:
        # Its own witness, read from the store as it runs: is its call's approval decided by a person?
        decided = await asyncio.to_thread(_rows, os.environ["DATABASE_URL"],
                                          "SELECT count(*) FROM interruption_decisions d JOIN interruptions i USING"
                                          " (interruption_id) WHERE i.run_id = %s AND i.tool_name = 'ask' AND"
                                          " d.decision = 'approve' AND d.source = 'principal'", scope.run_id)
        _log({"tool": "ask", "key": scope.idempotency_key, "run": scope.run_id, "call": scope.tool_call_id, "decided": decided[0][0]})
        return "asked"

    return [Tool(spec=ToolSpec(name="stamp", description="Stamp the record; safe to repeat.", input_schema=SCHEMA,
                               idempotent=stamp_idempotent, concurrency_safe=True), fn=stamp),
            Tool(spec=ToolSpec(name="ask", description="Needs a person's approval.", input_schema=SCHEMA,
                               approval_policy=ApprovalPolicy.REQUIRE_APPROVAL), fn=ask),
            Tool(spec=ToolSpec(name="bulky", description="A large result.", input_schema=SCHEMA,
                               max_output_chars=200_000), fn=bulky)]


class Hooks(RuntimeHook):
    """Records each before_tool, by its call's id, which names its run's tag."""

    def before_tool(self, tool_call):
        _log({"hook": tool_call.id})
        return HookOutcome()


def registry() -> ModelRegistry:
    pricing = ModelPricing(input=Decimal("0.0001"), output=Decimal("0.001"))
    return ModelRegistry([ModelEntry(provider="example", model_id="scripted", model_version="1",
                                     adapter_version="example/1",
                                     capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=pricing))])


def call_cost() -> Decimal:
    return CALL.prompt_tokens * Decimal("0.0001") + CALL.completion_tokens * Decimal("0.001")


@dataclass(frozen=True)
class Agent:
    """A general agent that also fetches, stamps and calls the MCP server: one spec for every run."""

    spec: object
    general: object

    def config(self, tenant: str, project: str, kind: str):
        if kind == "compaction":  # FR-78: compacts before its last turn; its turns exactly its own
            return self.general.config(tenant_id=tenant, project_id=project, max_turns=COMPACT_TURNS,
                                       context_policy=ContextPolicy(context_window=20_000, keep_recent_turns=1))
        return self.general.config(tenant_id=tenant, project_id=project)


def agent(docker: bool) -> Agent:
    general = general_agent(model="m:scripted", image=IMAGE if docker else FAKE_IMAGE,
                            budget=BudgetPolicy(run_ceiling_usd=CEILING), registry=registry(), delegate=True,
                            run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL, max_turns=MAX_TURNS,
                            context_policy=ContextPolicy(compact_at=None))
    profile = (*general.spec.tool_profile, "fetch_url", "stamp", "bulky", "ask", f"{SERVER}__*")
    return Agent(spec=replace(general.spec, tool_profile=profile), general=general)


def server(work: str) -> StdioServer:
    """One configuration in every process -- the manifest records it and a resume compares it -- so one
    record of every key the server received, for all of them."""
    return StdioServer(alias=SERVER, command=sys._base_executable,
                       args=(str(EX49), "--serve", PACKAGES, "--log", str(Path(work) / "mcp.jsonl")),
                       approval="never", connect_timeout=120, trusted=True)


def runner(dsn: str | None, docker: bool, port: int, work: str, *, stamp_idempotent: bool = True) -> tuple[Runner, object]:
    async def resolve(host, port_):
        return [PUBLIC]

    chosen = DockerProvider() if docker else FakeProvider(commands=fake_commands())
    fetch = fetch_tool([HOST], _resolve=resolve, _connect=lambda ip, port_: ("127.0.0.1", port))
    return Runner({"m": ScriptedModel(docker)}, tools=[fetch, *tools(stamp_idempotent)], hook=Hooks(), model_registry=registry(),
                  workspace_provider=chosen, mcp_servers=[server(work)],
                  persistence=None if dsn is None else Persistence.postgres(dsn, create_schema=False),
                  lease_seconds=LEASE,
                  # A recoverer may hold every killed run's workspace at once, its children's too: with
                  # fewer slots (FR-152) a reattach waits behind runs held by slow calls and approvals,
                  # and fails its setup bound.
                  max_concurrent_workspaces=2 * len(KILLED_KINDS)), chosen


# --- the owner process: killed at its point ---------------------------------------------------------

def _kill_at(kind: str) -> None:
    """The instants a process kills itself at: the SDK's store, wrapped in this process alone."""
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

    tools_written, prepares = [], []

    def started(scope, *args, **kwargs):
        # As its run's row is written, before anything else: its run named first, as a started owner does.
        if kwargs.get("parent_run_id") is None:
            say(f"RUN {STATE['tag']} {scope.run_id}")
            return True
        return False

    def recording(conn, run_id, sequence_no, finished, prepared, paused=True, merge=True, stages=None):
        if not merge:  # its turn 1 record, written with its assistant message: killed before it commits
            calls = conn.execute("SELECT jsonb_array_length(tool_calls) FROM messages WHERE run_id = %s AND"
                                 " sequence_no = %s", (run_id, sequence_no)).fetchone()
            if calls and calls[0] == len(BASE[1]):
                os._exit(KILLED)
        return real_record(conn, run_id, sequence_no, finished, prepared, paused, merge, stages=stages)

    real_record = postgres._insert_paused_turn

    def recorded():
        # Wherever the store's writers find it: the module, and the names any rewritten writer reads.
        postgres._insert_paused_turn = recording
        for writer in (postgres.PostgresSessionStore.append_turn, postgres.PostgresInterruptionStore.append_pause):
            writer.__globals__["_insert_paused_turn"] = recording

    rules = {
        "started": lambda: wrap(postgres.PostgresRunStore, "start_run", after=started),
        # As its turn 1 message and record are stored, before any of the batch is prepared.
        "assistant": lambda: wrap(postgres.PostgresRunStore, "turn_prepared",
                                  before=lambda *a, **k: prepares.append(1) or len(prepares) == 2),
        # Inside the write of its turn 1 message and record, before it commits.
        "recorded": recorded,
        # Between turns: its second TOOL message, turn 1's, stored.
        "between": lambda: wrap(postgres.PostgresSessionStore, "append",
                                after=lambda run_id, message, **k: message.role is Role.TOOL
                                and (tools_written.append(1) or len(tools_written) == 2)),
        # After its final answer, before anything else is written.
        "answered": lambda: wrap(postgres.PostgresSessionStore, "append_turn",
                                 after=lambda run_id, message, *a, **k: not message.tool_calls),
        "compaction": lambda: wrap(postgres.PostgresSessionStore, "append_with_event",
                                   before=lambda *a, **k: a[3] is EventType.CONTEXT_COMPACTED),
    }
    if kind in rules:
        rules[kind]()


async def owner(tenant: str, project: str, port: int, kind: str, tag: str, docker: bool) -> int:
    """Starts one run and drives it until this process is killed or the run ends."""
    STATE.update(role="owner", kind=kind, tag=tag)
    _kill_at(kind)
    general = agent(docker)
    held, chosen = runner(os.environ["DATABASE_URL"], docker, port, STATE["work"])
    handle = await held.start(general.spec, f"ex50 {kind} {tag} do the steps", general.config(tenant, project, kind))
    say(f"RUN {tag} {handle.run_id}")
    try:
        result = await handle.result()
        say(f"DONE {tag} {result.status.value} {result.usage.total_tokens} {result.cost_usd} {result.error or '-'}")
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        say(f"FAILED {tag} {type(exc).__name__}")
    finally:
        await held.aclose()
    await spaces(chosen, tenant, docker)
    return 0


async def spaces(chosen, tenant: str, docker: bool) -> None:
    """On FakeProvider, the provider's own listing of what this process still holds once it has closed:
    check 8's witness beside the store's rows. On Docker the example lists the containers itself."""
    if not docker:
        held = await chosen.list_owned({"agentsdk.tenant": tenant})
        say("SPACES " + json.dumps(sorted(str(h.labels.get("agentsdk.run")) for h in held)))


# --- the recoverer processes ------------------------------------------------------------------------

APPROVER = "recoverer"


async def recoverer(tenant: str, project: str, port: int, label: str, docker: bool) -> int:
    """Reads its work on stdin -- its tenancy's killed runs and their kinds, those to abandon, the live
    runs, the other tenancy's runs, and the runs held back -- then races the other recoverer of its
    tenancy: it lists, resumes or abandons each killed run until each has ended or been taken. A
    later line `release RUN` lets it at a run held back."""
    STATE["role"] = "recoverer"
    work = json.loads(await asyncio.to_thread(sys.stdin.readline))
    held = set(work["held"])

    def released():
        for line in sys.stdin:
            if line.startswith("release "):
                held.discard(line.split()[1])

    # A daemon thread: one blocked on stdin must not keep the process from ending.
    threading.Thread(target=released, daemon=True).start()
    dsn = os.environ["DATABASE_URL"]
    general = agent(docker)
    mine, chosen = runner(dsn, docker, port, STATE["work"])
    principal = PrincipalContext(agent_principal="example-50", user_principal=f"{APPROVER} {label}")
    kinds = work["kinds"]

    def cfg(run_id, project_=project, tenant_=tenant):
        return general.config(tenant_, project_, kinds.get(run_id, "model"))

    # A Runner whose `stamp` is declared not idempotent: each run it tries differs from its manifest there.
    changed, _ = runner(dsn, docker, port, STATE["work"], stamp_idempotent=False)
    elsewhere = project + "-elsewhere"
    said_once: set = set()

    def once(line: str) -> None:
        if line not in said_once:
            said_once.add(line)
            say(line)

    async def lapsed(run_id) -> str:
        # Its own bookkeeping: whether the row was claimable as it was tried, so a probe is judged where
        # there was something to take.
        row = await asyncio.to_thread(_rows, dsn, "SELECT status = 'running' AND (lease_expires_at IS NULL OR"
                                                  " lease_expires_at < now()) FROM runs WHERE run_id = %s", run_id)
        return "lapsed" if row and row[0][0] else "held"

    async def probes() -> None:
        # Every pass, so each is tried while its target is claimable as well as while it is leased.
        # Nothing of the other tenancy: neither resumed nor abandoned, its refusal naming no run of it.
        for run_id, kind in work["foreign"].items():
            state = await lapsed(run_id)
            cfg_ = general.config(tenant, project, kind)
            once(f"FOREIGN-RESUME {run_id} {state} {await _resume_reason(mine, run_id, general.spec, cfg_)}")
            once(f"FOREIGN-ABANDON {run_id} {state} {await _abandon_reason(mine, run_id, tenant, project)}")
        # Nor of its own tenant in another project: the project predicate alone keeps them from it.
        for run_id in work["runs"]:
            state = await lapsed(run_id)
            once(f"ELSEWHERE-RESUME {run_id} {state} {await _resume_reason(mine, run_id, general.spec, cfg(run_id, elsewhere))}")
            once(f"ELSEWHERE-ABANDON {run_id} {state} {await _abandon_reason(mine, run_id, tenant, elsewhere)}")
        once("ELSEWHERE-LISTED " + json.dumps(sorted(r.run_id for r in await mine.recoverable(tenant, elsewhere))))
        # A live owner's run, tried while its owner renews it: refused, never taken.
        for run_id in work["live"]:
            once(f"LIVE-RESUME {run_id} {await _resume_reason(mine, run_id, general.spec, cfg(run_id))}")
            once(f"LIVE-ABANDON {run_id} {await _abandon_reason(mine, run_id, tenant, project)}")

    await probes()
    probed_at = time.monotonic()
    say(f"PROBED {label}")  # the driver lets the live owners on once every recoverer has tried them
    rng = random.Random(label)
    pending, handles, listed_all, noted = list(work["runs"]), {}, set(), set()
    deadline = time.monotonic() + work["seconds"]
    while pending and time.monotonic() < deadline:
        listed = {r.run_id: r for r in await mine.recoverable(tenant, project)}
        listed_all |= set(listed)
        fresh = set(listed) - noted - held
        if docker and fresh:
            # On Docker, a workspace of this Runner's own, made while killed runs' owners are gone: its reaping
            # removes what dead owners left, and must keep every recoverable run's volume. One for each pass
            # that lists runs not listed before, so every killed run meets a reaping before its recovery.
            noted |= fresh
            result = await (await mine.start(general.spec, f"note50 {label}", general.config(tenant, project, "note"))).result()
            say(f"NOTED {' '.join(sorted(fresh))} {result.status.value}")
        rng.shuffle(pending)
        for run_id in list(pending):
            if run_id in held:
                continue
            row = listed.get(run_id)
            if row is None:
                # Not listed: taken by the other recoverer, still leased, or ended. Its own bookkeeping, read
                # from the row: an ended run is no longer this recoverer's to try.
                status = await asyncio.to_thread(_rows, dsn, "SELECT status FROM runs WHERE run_id = %s", run_id)
                if status and status[0][0] != "running":
                    pending.remove(run_id)
                continue
            try:
                if run_id in work["abandon"]:
                    if kinds.get(run_id) in ("unleased", "unrecorded"):
                        # As listed, `resume` refuses it, and writes nothing; then it is abandoned.
                        say(f"REFUSAL {run_id} {await _resume_reason(mine, run_id, general.spec, cfg(run_id))}")
                    result = await mine.abandon(run_id, tenant, project, reason=f"ex50 {label}")
                    say(f"ABANDONED {run_id} {result.status.value} {row.refusal or '-'}")
                else:
                    # FR-203: a tool's `idempotent` differing from its manifest's refuses the resume.
                    say(f"CHANGED {run_id} {await _resume_reason(changed, run_id, general.spec, cfg(run_id))}")
                    handles[run_id] = await mine.resume(run_id, general.spec, cfg(run_id))
                    say(f"RESUMED {run_id} {'paused' if row.paused else 'running'}")
                pending.remove(run_id)
            except RunNotResumable as exc:
                say(f"REFUSED {run_id} {exc.reason}")
                if exc.reason in ("ended", "claimed"):
                    pending.remove(run_id)
            except Exception as exc:  # noqa: BLE001 - check 1's
                say(f"FAILED-RECOVER {run_id} {type(exc).__name__}")
        await _approve(mine, tenant, project, handles, principal)
        if time.monotonic() > probed_at + PROBING:
            await probes()
            probed_at = time.monotonic()
        await asyncio.sleep(0.5)
    say("LISTED " + json.dumps(sorted(listed_all)))
    if pending:
        say("GAVE-UP " + json.dumps(sorted(pending)))
    for run_id, handle in handles.items():
        try:
            result = await _ended(mine, tenant, project, handle, principal)
            say(f"DONE {run_id} {result.status.value} {result.usage.total_tokens} {result.cost_usd} {result.error or '-'}")
        except Exception as exc:  # noqa: BLE001
            say(f"FAILED {run_id} {type(exc).__name__}")
    await changed.aclose()
    await mine.aclose()
    await spaces(chosen, tenant, docker)
    return 0


async def _approve(runner_, tenant, project, handles, principal) -> None:
    """Approves, as a person, each call of a run it recovered that its run is waiting on -- never one its
    run is not waiting for, so a call that should wait and does not runs undecided."""
    from agentsdk.interruptions import InterruptionAlreadyDecided

    for run_id in handles:
        for view in await runner_.interruptions(tenant, project, run_id=run_id, pending_only=True):
            if not view.waiting:
                continue
            try:
                await runner_.decide(tenant, project, view.interruption.interruption_id, approve=True, principal=principal)
                say(f"DECIDED {run_id} {view.interruption.tool_call_id}")
            except InterruptionAlreadyDecided:
                pass
            except Exception as exc:  # noqa: BLE001 - check 1's
                say(f"DECIDE-FAILED {run_id} {type(exc).__name__}")


async def _ended(runner_, tenant, project, handle, principal):
    deadline = time.monotonic() + ENDING
    task = asyncio.ensure_future(handle.result())
    while not task.done() and time.monotonic() < deadline:
        await _approve(runner_, tenant, project, {handle.run_id: handle}, principal)
        await asyncio.wait({task}, timeout=0.5)
    if not task.done():
        task.cancel()
        raise TimeoutError(handle.run_id)
    return task.result()


async def doomed(tenant: str, project: str, port: int, run_id: str, kind: str, docker: bool) -> int:
    """Recovers one run, and is killed during the first model call its recovery makes."""
    STATE["role"] = "doomed"
    general = agent(docker)
    mine, _ = runner(os.environ["DATABASE_URL"], docker, port, STATE["work"])
    handle = await mine.resume(run_id, general.spec, general.config(tenant, project, kind))
    say(f"RESUMED {run_id} running")
    await handle.result()
    say(f"ENDED {run_id}")  # never: killed during its model call
    return 0


async def _resume_reason(runner_, run_id, spec, cfg) -> str:
    """The refusal `resume` gives, or `resumed` -- and a resume made here is cancelled at once, a take
    the checks count against it."""
    try:
        handle = await runner_.resume(run_id, spec, cfg)
    except RunNotResumable as exc:
        return exc.reason
    except Exception as exc:  # noqa: BLE001
        return f"raised {type(exc).__name__}"
    say(f"PROBED-RESUMED {run_id}")
    handle.cancel()
    return "resumed"


async def _abandon_reason(runner_, run_id, tenant, project) -> str:
    try:
        await runner_.abandon(run_id, tenant, project)
    except RunNotResumable as exc:
        return exc.reason
    except Exception as exc:  # noqa: BLE001
        return f"raised {type(exc).__name__}"
    return "abandoned"


# --- the page server: slow where a fetch is to be cut off --------------------------------------------

class Pages:
    def __init__(self) -> None:
        self.slow: set[str] = set()
        self.requests: list[tuple[str, float]] = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            path = head.split(b" ", 2)[1].decode().strip("/")
            self.requests.append((path, time.monotonic()))
            if path in self.slow:
                self.slow.discard(path)  # cut off once; served at once to the recovery
                await asyncio.sleep(SLOW)
            body = f"page {path}".encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except Exception:  # noqa: BLE001 - a client gone mid-request
            pass
        finally:
            writer.close()


# --- the store, read as the witness -------------------------------------------------------------------

def _rows(dsn, sql, *args):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


@dataclass
class Proc:
    role: str
    tenant: str
    kind: str = ""
    tag: str = ""
    popen: subprocess.Popen | None = None
    lines: list[str] = field(default_factory=list)
    run_id: str | None = None
    seen: asyncio.Event = field(default_factory=asyncio.Event)
    delay: float = 0.0  # its kill's seeded delay within its state

    def said(self, prefix: str) -> list[str]:
        return [line for line in self.lines if line.startswith(prefix)]


async def _read(proc: Proc) -> None:
    """A process's lines, read by a thread of its own: some 25 processes each blocked in readline must
    not take the event loop's default executor, which the store reads and waits share."""
    loop, ended = asyncio.get_running_loop(), asyncio.Event()

    def reading():
        try:
            for line in proc.popen.stdout:
                loop.call_soon_threadsafe(_line, proc, line.strip())
        finally:
            loop.call_soon_threadsafe(ended.set)

    threading.Thread(target=reading, daemon=True).start()
    await ended.wait()


def _line(proc: Proc, line: str) -> None:
    proc.lines.append(line)
    proc.seen.set()


async def _said(proc: Proc, prefix: str, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = proc.said(prefix)
        if found:
            return found[0]
        proc.seen.clear()
        try:
            await asyncio.wait_for(proc.seen.wait(), max(0.05, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            pass
    return None


async def _until(probe, timeout: float, poll: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = await asyncio.to_thread(probe)
        if found:
            return found
        await asyncio.sleep(poll)
    return None


class NeverCame(Exception):
    """A moment a kill waits for never came: the kill is not made, and check 1 fails naming it."""


async def _need(probe, timeout: float, what: str, poll: float = 0.1):
    found = await _until(probe, timeout, poll)
    if not found:
        raise NeverCame(f"{what} never came in {timeout:g} s")
    return found


def _pending(dsn, run_id):
    return _rows(dsn, "SELECT i.interruption_id::text, i.tool_call_id FROM interruptions i WHERE i.run_id = %s"
                      " AND NOT EXISTS (SELECT 1 FROM interruption_decisions d WHERE d.interruption_id"
                      " = i.interruption_id)", run_id)


def _running(proc, run_id, docker) -> bool:
    """Its approved command is under way: its process said so (FakeProvider), or a container of its run
    runs (Docker; a container per command, which writes ran.txt first)."""
    if not docker:
        return bool(proc.said(f"RAN {proc.tag}"))
    out = subprocess.run(["docker", "ps", "-q", "--filter", f"label=agentsdk.run={run_id}", "--filter",
                          "status=running"], capture_output=True, text=True, timeout=60).stdout
    return bool(out.strip())


def _lapsed(dsn, run_id) -> bool:
    return bool(_rows(dsn, "SELECT lease_expires_at < now() FROM runs WHERE run_id = %s", run_id)[0][0])


def _kill(proc: Proc) -> None:
    proc.popen.kill()
    proc.popen.wait(30)


# --- the demonstration --------------------------------------------------------------------------------

def plan(rng: random.Random, tenants: tuple[str, str]) -> list[tuple[str, str]]:
    """(tenant, kind) for each owner process: each killed kind once, in a tenancy drawn at random -- each
    tenancy one recovered and one abandoned at least -- and three live owners, two in one tenancy."""
    recovered, abandoned = list(RECOVERED), list(ABANDONED)
    rng.shuffle(recovered)
    rng.shuffle(abandoned)
    first = list(tenants)
    rng.shuffle(first)
    placed = [(first[0], recovered[0]), (first[1], recovered[1]), (first[0], abandoned[0]), (first[1], abandoned[1])]
    placed += [(rng.choice(tenants), kind) for kind in recovered[2:] + abandoned[2:]]
    placed += [(first[0], LIVE), (first[0], LIVE), (first[1], LIVE)]
    rng.shuffle(placed)
    return placed


LAST: dict = {}  # the last run's process lines and work folder, for a test to read


async def postgres(dsn: str, docker: bool, *, seed: int | None = None, python: tuple[str, ...] = (sys.executable,),
                   tenant: str | None = None, quiet: bool = False,
                   quote: bool = False) -> list[tuple[str, bool | None, str | None]]:
    base = tenant or f"SYN-ex50-{uuid.uuid4().hex[:8]}"
    tenants = (base, base + "-other")
    work = tempfile.mkdtemp(prefix="ex50-")
    try:
        return await _postgres(dsn, docker, seed, python, tenants, quiet, quote, work)
    finally:
        _remove(dsn, tenants, docker)  # whatever happened part-way: every row and object of its tenancies
        shutil.rmtree(work, ignore_errors=True)


async def _postgres(dsn, docker, seed, python, tenants, quiet, quote, work, project=None):
    rng = random.Random(seed)
    # M67: example 53 names its project, so its own runs share the two tenancies with these.
    project = project or f"contention50-{uuid.uuid4().hex[:8]}"
    Persistence.postgres(dsn, create_schema=True)
    env = dict(os.environ, DATABASE_URL=dsn)
    STATE["work"] = work
    procs: list[Proc] = []
    readers: list[asyncio.Task] = []
    watch: dict = {}
    LAST.update(lines=[], logs=[], mcp=[])
    try:
        async with Pages() as pages:
            def spawn(proc: Proc, *argv: str) -> None:
                proc.popen = subprocess.Popen([*python, __file__, *argv] + (["--docker"] if docker else [])
                                              + (["--quote"] if quote else []) + ["--work", work],
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
                procs.append(proc)
                readers.append(asyncio.ensure_future(_read(proc)))

            await _accept(dsn, docker, pages.port, work, tenants, project)
            owners = []
            for n, (tenant_, kind) in enumerate(plan(rng, tenants)):
                tag = f"{kind}{n}"
                proc = Proc("owner", tenant_, kind, tag, delay=rng.uniform(0, JITTER))
                if kind == "fetch":
                    pages.slow.add(tag)
                if kind == "mcp":
                    Path(work, "mcp.jsonl.hang").touch()  # the server holds this one call SLOW... its own 30 s
                await asyncio.sleep(rng.uniform(0, 0.5))
                spawn(proc, "--owner", tenant_, project, str(pages.port), kind, tag)
                owners.append(proc)
            for proc in owners:
                line = await _said(proc, f"RUN {proc.tag} ", 120)
                proc.run_id = line.split()[2] if line else None
            if not all(p.run_id for p in owners):
                return [("every owner process started its run", None,
                         f"{sum(1 for p in owners if p.run_id)} of {len(owners)} started")]
            recoverers = []
            for tenant_ in tenants:
                for n in range(2):
                    recoverers.append(Proc("recoverer", tenant_, tag=f"recoverer{n}-{tenant_[-5:]}"))
            rng.shuffle(recoverers)
            for proc in recoverers:
                await asyncio.sleep(rng.uniform(0, 0.5))
                spawn(proc, "--recoverer", proc.tenant, project, str(pages.port), proc.tag)
                own = [p for p in owners if p.tenant == proc.tenant]
                proc.popen.stdin.write(json.dumps({
                    "runs": [p.run_id for p in own if p.kind in KILLED_KINDS],
                    "abandon": [p.run_id for p in own if p.kind in ABANDONED],
                    "live": [p.run_id for p in own if p.kind == LIVE],
                    "kinds": {p.run_id: p.kind for p in own},
                    "foreign": {p.run_id: p.kind for p in owners if p.tenant != proc.tenant and p.kind in KILLED_KINDS},
                    # Held back until the driver lets them go: the run whose recovery is killed, and the
                    # two whose rows the driver makes as before M55 and M59 once they are killed.
                    "held": [p.run_id for p in own if p.kind in HELD],
                    "seconds": RECOVERING}) + "\n")
                proc.popen.stdin.flush()
            principal = PrincipalContext(agent_principal="example-50", user_principal="driver")
            decider, _ = runner(dsn, False, pages.port, work)
            try:
                doomer = Proc("doomed", next(p.tenant for p in owners if p.kind == "recovering"), "recovering", "doomed")

                def doom(run_id):
                    spawn(doomer, "--doomed", doomer.tenant, project, str(pages.port), run_id, "recovering")

                await asyncio.gather(*(_drive(dsn, decider, principal, project, p, watch, pages, docker, doom, doomer,
                                              recoverers) for p in owners))
                for proc in (*recoverers, *(p for p in owners if p.kind == LIVE)):
                    own = sum(1 for p in owners if p.tenant == proc.tenant) if proc.role == "recoverer" else 0
                    try:
                        await asyncio.to_thread(proc.popen.wait, RECOVERING + ENDING * own + 60)
                    except subprocess.TimeoutExpired:
                        watch.setdefault("drive_errors", []).append(f"{proc.tag}: never ended")
            finally:
                await decider.aclose()
    finally:
        for proc in procs:
            if proc.popen.poll() is None:
                proc.popen.kill()
            await asyncio.to_thread(proc.popen.wait, 30)
        await asyncio.gather(*readers, return_exceptions=True)
        LAST["lines"] = [line for proc in procs for line in proc.lines]
        LAST["logs"] = _logs(work)
        LAST["mcp"] = _mcp(work)
    logs, mcp = LAST["logs"], LAST["mcp"]
    checks = await asyncio.to_thread(_checks, dsn, docker, owners, recoverers, pages, watch, logs, mcp)
    if not quiet:
        for proc in procs:
            for line in proc.lines:
                print(f"  {proc.role} {proc.tag}: {line}")
    return checks


async def _accept(dsn, docker, port, work, tenants, project):
    """FR-127: the MCP server's tools are usable once a principal accepts their versions, in each tenancy."""
    general = agent(False)
    probe, _ = runner(dsn, False, port, work)
    principal = PrincipalContext(agent_principal="example-50", user_principal="driver")
    async with probe:
        for tenant in tenants:
            first = await probe.run(general.spec, "note50 probe", general.config(tenant, project, "probe"))
            hashes = [e.payload["tool_hash"] for e in first.events if e.event_type is EventType.MCP_TOOL_BLOCKED]
            if hashes:
                await probe.accept_tools(tenant, project, SERVER, hashes, principal=principal)


async def _drive(dsn, decider, principal, project, proc: Proc, watch: dict, pages, docker, doom, doomer, recoverers):
    """Takes one owner to its point, and kills it there; records what the checks compare against. A
    step that raises is recorded, its type only, and fails check 1."""
    try:
        await _driven(dsn, decider, principal, project, proc, watch, pages, docker, doom, doomer, recoverers)
    except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
        said = str(exc) if isinstance(exc, NeverCame) else f"raised {type(exc).__name__}"  # never a DSN
        watch.setdefault("drive_errors", []).append(f"{proc.kind}: {said}")
        if proc.popen.poll() is None and proc.kind in KILLED_KINDS:
            _kill(proc)


async def _driven(dsn, decider, principal, project, proc: Proc, watch, pages, docker, doom, doomer, recoverers):
    run_id, kind = proc.run_id, proc.kind

    async def approve():
        await _need(lambda: _pending(dsn, run_id), REACH, "its command's approval asked")
        for interruption_id, _ in await asyncio.to_thread(_pending, dsn, run_id):
            await decider.decide(proc.tenant, project, interruption_id, approve=True, principal=principal)

    def release() -> None:
        for other in recoverers:
            if other.tenant == proc.tenant:
                other.popen.stdin.write(f"release {run_id}\n")
                other.popen.stdin.flush()

    async def itself() -> None:
        # It kills itself at its instant: its own exit code says that is how it ended.
        await asyncio.to_thread(proc.popen.wait, 120)
        if proc.popen.returncode != KILLED:
            raise NeverCame(f"its own kill (it exited {proc.popen.returncode})")

    if kind == LIVE:
        await _need(lambda: _pending(dsn, run_id), REACH, "its command's approval asked")
        await asyncio.sleep(2 * LEASE)  # paused longer than a lease: its renewer keeps it
        # Held there until every recoverer of its tenancy has tried to take it, its lease renewed past
        # several leases' time: none may.
        for other in recoverers:
            if other.tenant == proc.tenant:
                await _need(lambda other=other: other.said("PROBED "), 120, "a recoverer's live-run probes", poll=0.1)
        watch.setdefault("live_owners", {})[run_id] = _rows(dsn, "SELECT owner FROM runs WHERE run_id = %s",
                                                           run_id)[0][0]
        await approve()
        return
    if kind in SLOW_MODEL:
        await _need(lambda: proc.said(f"MODEL {proc.tag} "), REACH, "its slow model call", poll=0.05)
        await asyncio.sleep(proc.delay)
        _kill(proc)
    elif kind in SLOW_STAMP:
        await _need(lambda: proc.said(f"STAMP {proc.tag}"), REACH, "its stamp", poll=0.05)
        await asyncio.sleep(max(proc.delay, 0.5))  # its parallel read finished first, its result recorded
        _kill(proc)
    elif kind == "paused":
        # As its pause is written: killed at once (declared, an instant), as example 48's paused kind.
        await _need(lambda: _pending(dsn, run_id), REACH, "its pause", poll=0.01)
        _kill(proc)
    elif kind == "command":
        await approve()
        await _need(lambda: _running(proc, run_id, docker), 60, "its command running")
        await asyncio.sleep(max(proc.delay, 0.5) if docker else proc.delay)
        _kill(proc)
    elif kind in ("started", "recorded", "assistant", "between", "compaction"):
        await itself()
    elif kind == "answered":
        await approve()
        await itself()
        # Its model calls as it was killed, its final answer stored: its recovery makes none.
        watch["answered"] = (run_id, _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type ="
                                                " 'ModelCalled'", run_id)[0][0])
    elif kind == "mcp":
        await _need(lambda: any(e.get("tool") == f"{SERVER}__stamp" for e in _mcp(STATE["work"])), REACH,
                    "its MCP call", poll=0.05)
        await asyncio.sleep(proc.delay)
        _kill(proc)
    elif kind in SPAWNING:
        child = await _need(lambda: _rows(dsn, "SELECT run_id::text FROM runs WHERE parent_run_id = %s", run_id), REACH,
                            "its child")
        await asyncio.sleep(0.5 + proc.delay)  # its child's model call answers after SLOW seconds
        watch.setdefault("children", {})[run_id] = child[0][0]
        _kill(proc)
    elif kind == "fetch":
        # Killed holding the page's claim lease -- this tenancy's and project's key for its page.
        reach = json.dumps(["fetch", proc.tenant, project], ensure_ascii=False, separators=(",", ":"))[:-1] + ",%"
        await _need(lambda: _rows(dsn, "SELECT lock_key FROM claim_leases WHERE lock_key LIKE %s AND lock_key LIKE %s",
                                  reach, f'%"{url(proc.tag)}"%'), REACH, "its page's claim lease")
        await _need(lambda: any(path == proc.tag for path, _ in pages.requests), 30, "its page's request", poll=0.05)
        await asyncio.sleep(proc.delay)
        _kill(proc)
    if proc.popen.poll() is None:
        _kill(proc)
    if kind == "unleased":  # as a run written before M55: no lease at all
        _rows(dsn, "UPDATE runs SET lease_expires_at = NULL WHERE run_id = %s", run_id)
        release()
    elif kind == "unrecorded":  # as a run written before M59: no turn record
        _rows(dsn, "DELETE FROM paused_turns WHERE run_id = %s", run_id)
        release()
    elif kind == "recovering":
        # Its recovery killed in turn: once its lease lapses, a recoverer of its own resumes it and dies
        # during the model call its recovery makes; then the racing recoverers are let at it.
        await _need(lambda: _lapsed(dsn, run_id), LEASE * 4, "its lease lapsing", poll=0.2)
        doom(run_id)
        await _need(lambda: doomer.said("MODEL "), 120, "the doomed recovery's model call", poll=0.05)
        await asyncio.sleep(proc.delay)
        watch["doomed"] = (run_id, bool(doomer.said(f"RESUMED {run_id}")))
        _kill(doomer)
        release()


# --- the checks ----------------------------------------------------------------------------------------

CHECKS = (
    "every run killed was recovered by exactly one process and completed once, or was abandoned once",
    "no call needing approval ran without its decision",
    "no call of a tool not idempotent ran twice, every call cut off was reported OutcomeUnknown, an idempotent "
    "call run again received the key it had, no two calls shared a key, and a cut-off spawn's child ended cancelled",
    "no finished call ran again, no before_tool hook ran again once its batch's prepare record was written, "
    "finished results survived in position, and no model turn was made twice",
    "a run with a live lease was never taken over",
    "spend continued from before, cost was unknown after a crash and known after a clean pause, and each budget "
    "held within the declared overshoot",
    "nothing of one tenancy was listed, recovered or abandoned by the other, nor from another project",
    "no volume of a recoverable run was reaped (on Docker), and after every process ended none of a run that ended "
    "remains",
)


def _logs(work) -> list[dict]:
    found = []
    for path in sorted(Path(work).glob("*.jsonl")):
        if path.name != "mcp.jsonl":
            found += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return found


def _mcp(work) -> list[dict]:
    path = Path(work) / "mcp.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _events(dsn, run_id, event_type):
    return [r[0] for r in _rows(dsn, "SELECT payload FROM run_events WHERE run_id = %s AND event_type = %s"
                                     " ORDER BY sequence_no", run_id, event_type)]


def _checks(dsn, docker, owners, recoverers, pages, watch, logs, mcp):
    checks = []
    every = [line for proc in (*owners, *recoverers) for line in proc.lines]
    killed = [p for p in owners if p.kind in KILLED_KINDS]
    recovered = [p for p in killed if p.kind in RECOVERED]
    kinds_of = {p.run_id: p.kind for p in owners}

    def check(n, passed, why, exercised=True):
        # A problem found fails the check; a pass needs its subject to have happened (DECISION-a7d6a1f5).
        result = False if not passed else True if exercised else None
        checks.append((CHECKS[n], result, None if result else why))

    def guarded(n, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash; its type only (a DSN)
            checks.append((CHECKS[n], False, f"raised {type(exc).__name__}"))

    def done_lines(run_id):
        return [line for r in recoverers for line in r.said(f"DONE {run_id} ")]

    def one():
        problems = list(watch.get("drive_errors", []))
        for proc in killed:
            rid = proc.run_id
            resumed = [line for r in recoverers for line in r.said(f"RESUMED {rid} ")]
            probed = [line for r in recoverers for line in r.said(f"PROBED-RESUMED {rid}")]
            abandoned = [line for r in recoverers for line in r.said(f"ABANDONED {rid} ")]
            done = done_lines(rid)
            status = _rows(dsn, "SELECT status FROM runs WHERE run_id = %s", rid)[0][0]
            ends = sum(len(_events(dsn, rid, k)) for k in ("RunCompleted", "RunFailed", "RunCancelled"))
            if proc.kind in ABANDONED:
                # Listed with the refusal its row gives -- none, no lease, no turn record -- and abandoned once.
                refusals = [line.split(" ", 3)[3] for line in abandoned]
                if (len(abandoned) != 1 or resumed or probed or status != "cancelled" or ends != 1
                        or refusals != [REFUSAL[proc.kind]]):
                    problems.append(f"{proc.kind}: abandoned {len(abandoned)} listed {refusals}, resumed"
                                    f" {len(resumed)}, probed {len(probed)}, {status}, {ends} terminal events")
                continue
            # The runaway: stopped by its budget, and by nothing else.
            want = ("failed", BUDGET_EXCEEDED) if proc.kind == "runaway" else ("completed", "-")
            got = (done[0].split()[2], done[0].split()[5]) if len(done) == 1 else None
            if (len(resumed) != 1 or probed or abandoned or got != want or status != want[0] or ends != 1):
                problems.append(f"{proc.kind}: resumed {len(resumed)}, probed {len(probed)}, abandoned"
                                f" {len(abandoned)}, done {done}, {status}, {ends} terminal events")
        doomed_ = watch.get("doomed")
        if doomed_ is not None and not doomed_[1]:
            problems.append("recovering: its first recovery never began")
        # A resume differing from the run's manifest in a tool's `idempotent` is refused (FR-203); one that
        # lost a race to another recoverer is refused for that instead.
        raced = ("live lease", "claimed", "ended")
        mismatched = False
        for proc in recovered:
            for line in [line for r in recoverers for line in r.said(f"CHANGED {proc.run_id} ")]:
                reason = line.split(" ", 2)[2]
                mismatched = mismatched or reason == "mismatch: tools_sent"
                if reason != "mismatch: tools_sent" and reason not in raced:
                    problems.append(f"{proc.kind}: resumed with its stamp declared otherwise: {reason}")
        # Before it is abandoned, an unleased or unrecorded run is refused by resume, for its reason.
        expected_refusals = {"unleased": "no lease", "unrecorded": "no turn record"}
        refused_as_listed = set()
        for proc in killed:
            if proc.kind in expected_refusals:
                for line in [line for r in recoverers for line in r.said(f"REFUSAL {proc.run_id} ")]:
                    reason = line.split(" ", 2)[2]
                    if reason == expected_refusals[proc.kind]:
                        refused_as_listed.add(proc.kind)
                    elif reason != "ended":  # abandoned first by the other recoverer; nothing else claims it
                        problems.append(f"{proc.kind}: resume refused {reason}, not {expected_refusals[proc.kind]}")
        # Nothing went wrong unseen: no recovery or decision that raised, no refusal but a lost race.
        for r in recoverers:
            problems += [f"{r.tag}: {line}" for line in r.lines if line.startswith(("FAILED-RECOVER ", "DECIDE-FAILED "))]
            problems += [f"{r.tag}: {line}" for line in r.said("REFUSED ") if line.split(" ", 2)[2] not in raced]
        check(0, not problems, "; ".join(problems) or "no run was killed", bool(recovered) and doomed_ is not None
              and any(p.kind in ABANDONED for p in killed) and mismatched
              and refused_as_listed == set(expected_refusals))

    def two():
        # Every command waits for approval: each start of one comes after a person approved its call -- by
        # the database's clock, the command's start event against the decision's row; on FakeProvider also
        # by the command's own read of the store as it began.
        problems, commands, after_pause = [], 0, False
        for proc in owners:
            approved = dict(_rows(dsn, "SELECT i.tool_call_id, min(d.decided_at) FROM interruptions i JOIN"
                                       " interruption_decisions d USING (interruption_id) WHERE i.run_id = %s AND"
                                       " d.decision = 'approve' AND d.source = 'principal' GROUP BY i.tool_call_id",
                                  proc.run_id))
            started = _rows(dsn, "SELECT payload->>'tool_call_id', timestamp FROM run_events WHERE run_id = %s AND"
                                 " event_type = 'WorkspaceCommandStarted'", proc.run_id)
            for called, at in started:
                if called is None or not called.startswith("t2-"):
                    continue  # a recoverer's own note run writes no command
                commands += 1
                if called not in approved or approved[called] > at:
                    problems.append(f"{proc.kind}: its command {called} started with no approval before it")
            if not docker:
                problems += [f"{proc.kind}: its command ran with no approval decided" for e in logs
                             if e.get("command") == proc.tag and not e["decided"]]
            # `ask`, by its own read of the store as it ran: a person had approved it.
            for e in logs:
                if e.get("tool") == "ask" and e.get("run") == proc.run_id:
                    after_pause = after_pause or (proc.kind == "paused" and e["role"] == "recoverer")
                    if not e["decided"]:
                        problems.append(f"{proc.kind}: its ask ran with no approval decided")
        check(1, not problems, "; ".join(problems) or "no call ran after its run's pause was killed",
              commands > 0 and after_pause)

    def three():
        problems = []
        cut_seen = False
        for proc in owners:
            if docker:
                text = _final_read(dsn, proc.run_id)
                count = sum(1 for line in (text or "").splitlines() if line.strip() == "ran")
            else:
                count = sum(1 for e in logs if e.get("command") == proc.tag)
            if count > 1:
                problems.append(f"{proc.kind}: its command ran {count} times")
            children = _rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", proc.run_id)[0][0]
            if children > 1:
                problems.append(f"{proc.kind}: {children} children")
            for cut in CUT.get(proc.kind, ()):
                cut = cut + "-" + proc.tag
                # In the TOOL message the model is given, the result of its cut-off call is OutcomeUnknown.
                given = [r for results in _tool_results(dsn, proc.run_id) for r in results
                         if r.get("tool_call_id") == cut and "OutcomeUnknown" in str(r.get("content"))]
                cut_seen = True
                if not given:
                    problems.append(f"{proc.kind}: its cut-off call {cut} was not reported OutcomeUnknown")
        # The page the fetch kind was cut off fetching: fetched again by its recovery, an idempotent call
        # run again, by the page server's own count.
        fetcher = next((p for p in recovered if p.kind == "fetch"), None)
        fetched = sum(1 for path, _ in pages.requests if fetcher is not None and path == fetcher.tag)
        if fetcher is not None and fetched != 2:
            problems.append(f"fetch: its page fetched {fetched} times")
        for proc in owners:
            if proc.kind == "stamp":
                # Both stamps cut off in its owner and run again in its recovery, each with the key it had.
                for position in (1, 2):
                    cid = call_id(1, position, proc.tag)
                    keys = [e["key"] for e in logs if e.get("tool") == "stamp" and e.get("call") == cid]
                    if len(keys) != 2 or keys[0] != keys[1] or not keys[0]:
                        problems.append(f"stamp: {cid} run {len(keys)} times, keys {keys}")
            if proc.kind == "mcp":
                keys = [e.get("key") for e in mcp if e.get("tool") == f"{SERVER}__stamp"]
                if len(keys) != 2 or keys[0] != keys[1] or not keys[0]:
                    problems.append(f"mcp: run {len(keys)} times, keys {keys}")
        # A cut-off spawn's child, its parent recovered or abandoned, ended cancelled (FR-197, FR-205).
        children = watch.get("children") or {}
        for parent, child in children.items():
            status = _rows(dsn, "SELECT status FROM runs WHERE run_id = %s", child)[0][0]
            if status != "cancelled":
                problems.append(f"{kinds_of[parent]}: its orphan is {status}")
        cut_seen = cut_seen and len(children) == len(SPAWNING)
        # No two calls share a key: a key is one call's, of one tool in one run -- the two stamps of one
        # message included -- run again only as an idempotent call is, with the key it had. The MCP server's
        # keys are its calls', none a tool's.
        holders: dict[str, set] = {}
        for e in logs:
            if e.get("key"):
                holders.setdefault(e["key"], set()).add((e["tool"], e.get("run"), e.get("call")))
        problems += [f"the key {k} given to {sorted(map(str, h))}" for k, h in holders.items() if len(h) > 1]
        mcp_keys = [e.get("key") for e in mcp if e.get("key")]
        problems += [f"the MCP key {k} shared with a tool call" for k in set(mcp_keys) & set(holders)]
        check(2, not problems, "; ".join(problems) or "no call was cut off",
              cut_seen and any(p.kind == "stamp" for p in recovered) and bool(mcp_keys) and fetcher is not None)

    def four():
        problems = []
        hooks = Counter(e["hook"] for e in logs if "hook" in e)
        for proc in recovered:
            # A call its owner had started had its batch's hooks run there, before its prepare record was
            # written and any of its calls began: never again, by the hook's own record.
            started_here = [e for e in logs if e.get("role") == "owner" and e.get("tool") and e.get("run") == proc.run_id]
            for e in started_here:
                cid = _cid(e, proc)
                if cid is not None and hooks[cid] > 1:
                    problems.append(f"{proc.kind}: the hook of its started call {cid} ran {hooks[cid]} times")
            # Turn 1's read, finished in its owner: its result in its place, the note it read.
            results = _tool_results(dsn, proc.run_id)
            if proc.kind in READ_FINISHED:
                first = results[1] if len(results) > 1 else []
                if len(first) != len(PLANS[proc.kind][1]) or NOTE not in str(first[READ].get("content")):
                    problems.append(f"{proc.kind}: turn 1's results {[str(r.get('content'))[:40] for r in first]}")
            turns = [e.get("turn") for e in _events(dsn, proc.run_id, "ModelCalled") if e.get("purpose") != "compaction"]
            if sorted(turns) != list(range(1, len(turns) + 1)):
                problems.append(f"{proc.kind}: its model turns {turns}")
        # Finished calls never ran again: turn 0's write and turn 1's read, once each for a run killed later.
        for proc in recovered:
            if proc.kind in ("model", "recovering", "runaway"):
                continue
            writes = [e for e in _events(dsn, proc.run_id, "ToolCalled")
                      if e.get("tool_call_id") == call_id(0, 0, proc.tag)]
            if len(writes) != 1:
                problems.append(f"{proc.kind}: its finished write ran {len(writes)} times")
        # A command whose approval was asked in its owner, its batch's pause written: its hook ran there only.
        for proc in recovered:
            if proc.kind in ("paused", "command"):
                cid = call_id(2, 0, proc.tag)
                if hooks[cid] != 1:
                    problems.append(f"{proc.kind}: the hook of its approved command ran {hooks[cid]} times")
        # A final answer stored before the kill ends the run with no model call made again.
        answered = watch.get("answered")
        if answered is not None:
            calls = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'",
                          answered[0])[0][0]
            # And by the model's own record: no answer given to its recovery.
            tag = next(p.tag for p in owners if p.run_id == answered[0])
            again = [e for e in logs if e.get("model") == tag and e["role"] != "owner"]
            if calls != answered[1] or again:
                problems.append(f"answered: {calls} model calls after {answered[1]} at its kill, {len(again)} answers"
                                f" to its recovery")
        # FakeProvider: a recovered run's workspace is gone with its process. The unprepared read of the run
        # killed as its message was stored fails WorkspaceLost, the loss recorded once, its notice once.
        lost_seen = docker
        assistant = next((p for p in recovered if p.kind == "assistant"), None)
        if not docker and assistant is not None:
            results = _tool_results(dsn, assistant.run_id)
            first = results[1] if len(results) > 1 else []
            lost = _rows(dsn, "SELECT count(*) FROM workspaces WHERE run_id = %s AND removed_reason = 'lost'",
                         assistant.run_id)[0][0]
            notices = _rows(dsn, "SELECT count(*) FROM messages WHERE run_id = %s AND role = 'user' AND content"
                                 " LIKE %s", assistant.run_id, "%workspace was lost%")[0][0]
            failed_lost = bool(first) and "WorkspaceLost" in str(first[READ].get("provenance"))
            if not failed_lost or lost != 1 or notices != 1:
                problems.append(f"assistant: its read WorkspaceLost {failed_lost}, the loss recorded {lost}, told {notices}")
            lost_seen = True
        stamp = next((p for p in recovered if p.kind == "stamp"), None)
        if stamp is not None:
            reads = [e for e in _events(dsn, stamp.run_id, "ToolCalled") if e.get("tool_call_id") == call_id(1, READ, stamp.tag)]
            if len(reads) != 1:
                problems.append(f"stamp: its finished read ran {len(reads)} times")
        check(3, not problems, "; ".join(problems) or "no run recovered", bool(recovered) and stamp is not None
              and any(e.get("role") == "owner" for e in logs if "hook" in e) and answered is not None and lost_seen)

    def five():
        problems = []
        lives = watch.get("live_owners", {})
        for proc in owners:
            if proc.kind != LIVE:
                continue
            now_owner = _rows(dsn, "SELECT owner, status FROM runs WHERE run_id = %s", proc.run_id)[0]
            took = [line for line in every if line.startswith(f"RESUMED {proc.run_id} ")
                    or line == f"PROBED-RESUMED {proc.run_id}" or line.startswith(f"ABANDONED {proc.run_id} ")]
            done = proc.said(f"DONE {proc.tag} completed")
            if took or not done or now_owner[0] != lives.get(proc.run_id) or now_owner[1] != "completed":
                problems.append(f"live: taken {len(took)}, done {bool(done)}, owner kept "
                                f"{now_owner[0] == lives.get(proc.run_id)}, stored {now_owner[1]}")
        # Nor listed recoverable while its owner renewed it.
        for r in recoverers:
            for line in r.said("LISTED "):
                problems += [f"{r.tag}: listed live run {rid}" for rid in json.loads(line[len("LISTED "):]) if rid in lives]
        tried = [line for line in every if line.startswith(("LIVE-RESUME ", "LIVE-ABANDON "))]
        # Refused, for whatever reason, is not taken; resumed or abandoned is, and one that raised is unjudged.
        problems += [line for line in tried if line.split(" ", 2)[2] in ("resumed", "abandoned")
                     or line.split(" ", 2)[2].startswith("raised")]
        refused = [line for line in tried if line.endswith("live lease")]
        check(4, not problems, "; ".join(problems) or "no recoverer was refused a live owner's run",
              len(lives) == 3 and bool(refused))

    def six():
        problems = []
        for proc in recovered:
            done = done_lines(proc.run_id)
            calls = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'",
                          proc.run_id)[0][0]
            spent = _rows(dsn, "SELECT coalesce(sum((payload->>'cost_usd')::numeric), 0) FROM run_events e JOIN runs r"
                               " USING (run_id) WHERE (r.run_id = %s OR r.parent_run_id = %s) AND e.event_type ="
                               " 'ModelCalled'", proc.run_id, proc.run_id)[0][0]
            agents = 1 + _rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", proc.run_id)[0][0]
            if not done:
                continue  # check 1's
            fields = done[0].split()
            tokens, cost = int(fields[3]), fields[4]
            # The declared overshoot (FR-204): a call per running agent, and one call per crash unrecorded.
            limit = CEILING + (agents + 1) * call_cost()
            # Its usage continues from before the kill: every ModelCalled it stored, the owner's and its own.
            if tokens != CALL.total_tokens * calls:
                problems.append(f"{proc.kind}: {tokens} tokens for {calls} calls")
            if Decimal(spent) > limit:
                problems.append(f"{proc.kind}: spent {spent} over {limit}")
            clean = proc.kind == "paused"
            row_cost = _rows(dsn, "SELECT cost_usd FROM runs WHERE run_id = %s", proc.run_id)[0][0]
            if (cost != "None") != clean or (row_cost is not None) != clean:
                problems.append(f"{proc.kind}: cost {cost}, its row's {row_cost}, after"
                                f" {'a clean pause' if clean else 'a crash'}")
            if proc.kind == "runaway" and fields[5] != BUDGET_EXCEEDED:
                problems.append(f"runaway: recovered, it ended {fields[2:]}, not stopped by its budget")
        runaway = [line for p in recovered if p.kind == "runaway" for line in done_lines(p.run_id)]
        paused = [line for p in recovered if p.kind == "paused" for line in done_lines(p.run_id)]
        check(5, not problems, "; ".join(problems) or "the runaway or the paused run never ended after recovery",
              bool(runaway) and bool(paused))

    def seven():
        problems = []
        for proc in recoverers:
            foreign = {p.run_id for p in owners if p.tenant != proc.tenant}
            # `KIND run state reason`: refused `unknown`, whether the run was claimable or leased as it was tried.
            for line in (*proc.said("FOREIGN-"), *proc.said("ELSEWHERE-RESUME "), *proc.said("ELSEWHERE-ABANDON ")):
                if line.split(" ", 3)[3] != "unknown":
                    problems.append(f"{proc.tag}: {line}")
            listed = proc.said("LISTED ")
            if not listed:
                problems.append(f"{proc.tag}: never listed its tenancy's runs")
            elif set(json.loads(listed[0][len("LISTED "):])) & foreign:
                problems.append(f"{proc.tag}: listed another tenancy's runs")
            elsewhere = proc.said("ELSEWHERE-LISTED ")
            if not elsewhere or json.loads(elsewhere[0][len("ELSEWHERE-LISTED "):]):
                problems.append(f"{proc.tag}: in another project of its tenant listed {elsewhere[:1]}")
            took = [line.split()[1] for line in proc.lines if line.startswith(("RESUMED ", "ABANDONED ", "DONE "))]
            problems += [f"{proc.tag}: took another tenancy's run {r}" for r in took if r in foreign]
        # Judged only where there was something to take: a run tried from the other tenancy, and from another
        # project, while its lease had lapsed by the database's clock -- claimable then by its own tenancy.
        lapsed_tries = {(line.split()[0], line.split()[1]) for p in recoverers for line in p.lines
                        if line.startswith(("FOREIGN-", "ELSEWHERE-RESUME ", "ELSEWHERE-ABANDON "))
                        and line.split()[2] == "lapsed"}
        crossed = {kind for kind, _ in lapsed_tries}
        check(6, not problems, "; ".join(problems) or "no run of the other tenancy or project tried while claimable",
              {"FOREIGN-RESUME", "FOREIGN-ABANDON", "ELSEWHERE-RESUME", "ELSEWHERE-ABANDON"} <= crossed)

    def eight():
        problems = []
        notes = [line for proc in recoverers for line in proc.said("NOTED ")]
        ended = {r[0] for r in _rows(dsn, "SELECT run_id::text FROM runs WHERE tenant_id = ANY(%s) AND status <> 'running'",
                                     sorted({p.tenant for p in owners}))}
        if docker:
            left = _docker_runs(sorted({p.tenant for p in owners}))
            problems += [f"a workspace of ended run {r} remains" for r in left & ended]
            problems += [f"a recoverer's own run {line.split()[-1]}" for line in notes if line.split()[-1] != "completed"]
        # P6-D28: reaping spares every running top-level run with a lease until it ends -- so judged are
        # the killed runs with a lease (an unleased run, written as before M55, has none to spare it, and
        # can only be abandoned), and a reaping while the run was still running.
        reaped = _rows(dsn, "SELECT w.run_id::text FROM workspaces w JOIN runs r USING (run_id) WHERE w.run_id ="
                            " ANY(%s::uuid[]) AND w.removed_reason = 'reaped' AND (r.completed_at IS NULL OR"
                            " w.removed_at < r.completed_at)",
                       [p.run_id for p in killed if p.kind != "unleased"])
        problems += [f"recoverable run {r[0]}'s workspace was reaped" for r in reaped]
        kept = []
        if docker:
            # And by the volume itself: a run killed after writing its notes, whose turn 1 read runs only in its
            # recovery, reads them back -- its volume was there to reattach, every reaping before it notwithstanding.
            for proc in recovered:
                if proc.kind in ("model", "recorded", "assistant", "recovering"):
                    results = _tool_results(dsn, proc.run_id)
                    first = results[1] if len(results) > 1 else []
                    kept.append(proc.kind)
                    if not first or NOTE not in str(first[READ].get("content")):
                        problems.append(f"{proc.kind}: its recovery read {str(first[:1])[:100]}, not its notes")
        # On FakeProvider an abandoned run's workspace was its dead owner's, gone with that process, and no
        # provider holds it to remove: its row is judged on Docker only, where reaping removes it (declared).
        judged = ended if docker else ended - {p.run_id for p in owners if p.kind in ABANDONED}
        open_rows = _rows(dsn, "SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[]) AND removed_at"
                               " IS NULL", sorted(judged))
        problems += [f"ended run {r[0]}'s workspace is recorded open" for r in open_rows]
        if not docker:
            held = {r for p in (*owners, *recoverers) for line in p.said("SPACES ")
                    for r in json.loads(line[len("SPACES "):])}
            problems += [f"a workspace of ended run {r} remains in its process's provider" for r in sorted(held & ended)]
        recorded = _rows(dsn, "SELECT count(DISTINCT run_id) FROM workspaces WHERE run_id = ANY(%s::uuid[])",
                         [p.run_id for p in killed])[0][0]
        # On FakeProvider a workspace lives in its process alone, so no reaping can reach another's: the
        # reaping half is judged on Docker only (declared), the ended-runs half on both.
        check(7, not problems, "; ".join(problems) or "no killed run's workspace was recorded, or no Runner reaped",
              bool(ended) and recorded > 0
              and (bool(notes) and len(kept) == 4 if docker else all(p.said("SPACES ") for p in recoverers)))

    for n, fn in enumerate((one, two, three, four, five, six, seven, eight)):
        guarded(n, fn)
    return checks


def _cid(entry, proc) -> str | None:
    """The call id a tool recorded of itself."""
    return entry.get("call")


def _tool_results(dsn, run_id) -> list[list[dict]]:
    return [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                     " ORDER BY sequence_no", run_id)]


def _final_read(dsn, run_id) -> str | None:
    rows = _tool_results(dsn, run_id)
    return str(rows[3][0].get("content")) if len(rows) > 3 and rows[3] else None


def _docker_runs(tenants) -> set[str]:
    found = set()
    for tenant in tenants:
        for listing in (["ps", "-a", "--format", '{{.Label "agentsdk.run"}}'],
                        ["volume", "ls", "--format", '{{.Label "agentsdk.run"}}']):
            out = subprocess.run(["docker", *listing[:-2], "--filter", f"label=agentsdk.tenant={tenant}", *listing[-2:]],
                                 capture_output=True, text=True, timeout=60).stdout
            found |= {line.strip() for line in out.splitlines() if line.strip()}
    return found


def _remove(dsn, tenants, docker):
    """Every row and Docker object of this demonstration's own tenancies, by their names."""
    if docker:
        for tenant in tenants:
            for kind, listing in (("container", ["ps", "-aq"]), ("volume", ["volume", "ls", "-q"]),
                                  ("network", ["network", "ls", "-q"])):
                found = subprocess.run(["docker", *listing, "--filter", f"label=agentsdk.tenant={tenant}"],
                                       capture_output=True, text=True, timeout=60).stdout.split()
                if found:
                    subprocess.run(["docker", kind, "rm", "-f", *found], capture_output=True, timeout=120)
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", (list(tenants),))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("workspace_snapshots", "workspace_connections", "workspace_commands", "workspaces", "artifacts",
                      "mcp_tool_acceptances", "mcp_tool_versions"):
            conn.execute(f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", (list(tenants),))
        for table in ("interruptions", "standing_decisions", "paused_turns", "plan_node_states", "plan_versions",
                      "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM claim_citations WHERE contribution_id IN (SELECT contribution_id FROM"
                     " claim_contributions WHERE run_id = ANY(%s))", (ids,))
        conn.execute("DELETE FROM claim_contributions WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM claims WHERE ledger_run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM source_versions WHERE source_run = ANY(%s)", (ids,))
        # Its tenancies' own fetch keys, `["fetch","<tenant>",...`, exactly: no other tenancy's.
        prefixes = [json.dumps(["fetch", t], ensure_ascii=False, separators=(",", ":"))[:-1] + "," for t in tenants]
        conn.execute("DELETE FROM claim_leases WHERE EXISTS (SELECT 1 FROM unnest(%s::text[]) p"
                     " WHERE starts_with(lock_key, p))", (prefixes,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS"
                           " (SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


# --- offline --------------------------------------------------------------------------------------------

async def offline() -> list[tuple[str, bool | None, str | None]]:
    """In memory a run is bound to its process: nothing is listed, resumed or abandoned by another Runner."""
    work = tempfile.mkdtemp(prefix="ex50-")
    STATE["work"] = work
    general = agent(False)
    held, _ = runner(None, False, 9, work)
    label = "in memory, nothing is listed, resumed or abandoned: RunNotResumable('in-memory store')"
    reasons = []
    try:
        async with held:
            for attempt in (held.recoverable("SYN-ex50-offline", "contention50-offline"),
                            held.resume(str(uuid.uuid4()), general.spec, general.config("SYN-ex50-offline",
                                                                                         "contention50-offline", "model")),
                            held.abandon(str(uuid.uuid4()), "SYN-ex50-offline", "contention50-offline")):
                try:
                    await attempt
                    reasons.append("allowed")
                except RunNotResumable as exc:
                    reasons.append(exc.reason)
        return [(label, reasons == ["in-memory store"] * 3, f"refused {reasons}")]
    except Exception as exc:  # noqa: BLE001
        return [(label, False, f"raised {type(exc).__name__}")]
    finally:
        shutil.rmtree(work, ignore_errors=True)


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
    mode.add_argument("--postgres", action="store_true", help="PostgreSQL (DATABASE_URL), a scripted model")
    mode.add_argument("--offline", action="store_true", help="in memory: what is refused")
    mode.add_argument("--owner", nargs=5, metavar=("TENANT", "PROJECT", "PORT", "KIND", "TAG"), help=argparse.SUPPRESS)
    mode.add_argument("--recoverer", nargs=4, metavar=("TENANT", "PROJECT", "PORT", "LABEL"), help=argparse.SUPPRESS)
    mode.add_argument("--doomed", nargs=5, metavar=("TENANT", "PROJECT", "PORT", "RUN", "KIND"), help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="with --postgres: workspaces on Docker")
    parser.add_argument("--seed", type=int, default=None, help="the random order and kill points")
    parser.add_argument("--quote", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--work", default=None, help=argparse.SUPPRESS)  # the run's folder, for its processes
    args = parser.parse_args()
    STATE["quote"], STATE["work"] = args.quote, args.work
    if args.owner:
        tenant, project, port, kind, tag = args.owner
        return asyncio.run(owner(tenant, project, int(port), kind, tag, args.docker))
    if args.recoverer:
        tenant, project, port, label = args.recoverer
        return asyncio.run(recoverer(tenant, project, int(port), label, args.docker))
    if args.doomed:
        tenant, project, port, run_id, kind = args.doomed
        return asyncio.run(doomed(tenant, project, int(port), run_id, kind, args.docker))
    if args.offline:
        failed = report(asyncio.run(offline()))
        print("[SKIP] processes killed and recovered need Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] --postgres needs DATABASE_URL")
        return 1
    return 1 if report(asyncio.run(postgres(dsn, args.docker, seed=args.seed))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
