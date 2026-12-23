"""48 - Durable contention: general agents of two tenancies, their processes killed at random, each
paused run resumed exactly once with nothing repeated or crossed (Phase 6 increment 1's exit signal).

On PostgreSQL, general agents of two tenancies run in several processes on one store, started
shuffled with random delays. Each owner process drives one run, which pauses on approval of its
command and its spawn; the processes are stopped at random points -- while the run is paused, while
its approved command runs, while its fetch holds the page's claim lease, while its child runs, by
`aclose()` while its command runs, or by the example replacing the run's owner in the store -- and
live owners are left to finish, their leases renewed. Resumer processes of each tenancy race to
decide and resume what was stopped. The checks (FR-201), each naming its subject with a witness
independent of the property: the store, the page server, and each process's own output.

  1. every pause stopped with its process is decided by another process and resumed by exactly
     one, with the same spec and configuration, and each resumed run completes once;
  2. no call of a tool not idempotent runs twice, every call cut off is reported OutcomeUnknown,
     and a cut-off spawn's child ends cancelled;
  3. the results of a paused turn's earlier calls survive, in position; a call whose workspace was
     lost fails WorkspaceLost, the model told;
  4. a live owner's run is never taken over, and a run whose owner the example replaces in the store
     runs no call and writes nothing after;
  5. a killed claim holder's key is taken -- by a run of its tenancy started at once to fetch the same
     page, which waits on it -- only after its lease lapses, and its stale write is refused; a live
     holder's key is never taken while the other live owner waits on it;
  6. spend after resume continues from before, within one call per running agent of its ceiling: the
     paused run's model, once resumed, calls on until its rebuilt budget stops it;
  7. nothing of one tenancy is listed, decided or resumed by the other, nor by its own tenant in
     another project;
  8. after every process ends, no workspace of a run that ended remains -- on FakeProvider by the
     store's rows and each closing process's own provider listing -- and, on Docker, no workspace
     of a paused run was reaped: each resumer, meeting its first pause whose owner is gone, first
     runs a run of its own, whose first workspace makes its Runner reap.

Each stop is made after a seeded random delay inside its state; a paused process is killed as its
pause's writes end (DECISION-feb09ec7). Every row and Docker object of its two tenancies is removed
when it ends, however it ends -- except when this process is itself killed, which leaves them under
their names, SYN-ex48-*.

Run it
  python scripts/48_durable_contention.py --offline            # in memory: what stays, then stops
  python scripts/48_durable_contention.py --postgres           # PostgreSQL (DATABASE_URL), FakeProvider
  python scripts/48_durable_contention.py --postgres --docker  # PostgreSQL and Docker

The model is scripted; no gateway is called. Its fetches go to a page server this script runs on
127.0.0.1. Docker needs the image below on the host:
  docker pull python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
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
from agentsdk.delegation import DELEGATE_TOOL  # noqa: E402
from agentsdk.errors import RunDetached, RunLeaseLost, RunNotResumable  # noqa: E402
from agentsdk.identity import PrincipalContext  # noqa: E402
from agentsdk.loop import WORKSPACE_LOST  # noqa: E402
from agentsdk.model import ModelResponse, StopReason, Usage  # noqa: E402
from agentsdk.presets import general_agent  # noqa: E402
from agentsdk.primitives import Message, Role, ToolCall  # noqa: E402
from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, ModelRegistry  # noqa: E402
from agentsdk.tools import ApprovalPolicy  # noqa: E402
from agentsdk.workspace import DockerProvider, FakeProvider  # noqa: E402

LEASE = 5
IMAGE = "python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"
FAKE_IMAGE = "fake/workspace@sha256:" + "0" * 64
HOST, PUBLIC = "pages48.test", "1.1.1.1"
NOTE = "written before the stop"
CALL = Usage(5, 1, 6)  # 0.0015 USD a call
# Six calls: a run's own four and its child's one fit, and the runaway -- the paused kind, whose model
# keeps calling once resumed -- is stopped by its resumed budget within a call of it (DECISION-1450acad).
CEILING = Decimal("0.009")
RUNAWAY = "paused"
LAPSED = LEASE + 2.0  # a closed run's lease lapses within this of its close: renewed no more
# How each owner process is stopped. The first five leave a pause a resume continues.
KILLED = ("paused", "command", "fetch", "child")
STOPPED = (*KILLED, "closed")
KINDS = (*STOPPED, "replaced")
SHARED = "shared"  # the page two live owners of one tenancy fetch at once
SLOW = 60.0  # a page or a command cut off by its process's death waits this long
HELD = 2.0 * LEASE  # the shared page: longer than a lease, within fetch_url's 15 s
# Each stop waits a seeded random delay up to this inside its state before it is made, each state lasting
# SLOW, or STUBBORN past it (DECISION-feb09ec7); a paused process is killed at once, as its pause's writes end.
JITTER = 5.0
STUBBORN = 2.0 * LEASE + JITTER  # a closed process's command outlives aclose()'s detach 2 leases at least
RESUMING = LEASE * 12 + 60  # a resumer tries its tenancy's runs this long
ENDING = 180.0  # then waits this long for each run it resumed to end
# The paused turn: a read (an earlier batch, finished before the pause), then a command and a spawn,
# each waiting for approval, with a fetch between them. Once both are decided they run in this order.
READ, COMMAND, FETCH, SPAWN = range(4)


def say(line: str) -> None:
    print(line, flush=True)


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=CALL)


def url(tag: str) -> str:
    return f"http://{HOST}/{tag}"


class ScriptedModel:
    """A parent writes its notes; then reads them, runs its command, fetches its page and spawns a
    child; then reads what its command left; then answers -- the runaway reads on until its budget
    stops it. A child answers at once, or, for a parent whose process is to be killed while its child
    runs, only after SLOW seconds. With `quote`, the read of what the command left goes with a write of
    the earlier turn's results, verbatim (DECISION-a00773b0)."""

    def __init__(self, docker: bool, quote: bool = False) -> None:
        self.docker, self.quote = docker, quote

    async def send(self, request):
        task = next(m.content for m in request.messages if m.role is Role.USER)
        words = task.split()
        if words[0] == "child48":
            if words[2] == "child":
                await asyncio.sleep(SLOW)
            return respond("ok")
        if words[0] == "note48":  # a resumer's own run: one workspace, so its Runner reaps first
            if not any(m.role is Role.ASSISTANT for m in request.messages):
                return respond(calls=[ToolCall(id="n0", name="write_workspace_file",
                                               arguments={"path": "notes.txt", "content": NOTE})])
            return respond("done")
        if words[0] == "wait48":  # the waiting fetcher: the dead holder's page, while its lease holds
            if not any(m.role is Role.ASSISTANT for m in request.messages):
                return respond(calls=[ToolCall(id="w0", name="fetch_url", arguments={"url": url(words[1])})])
            return respond("done")
        tag, page = words[1], words[3]
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        turns = [
            [("write_workspace_file", {"path": "notes.txt", "content": NOTE})],
            [("read_workspace_file", {"path": "notes.txt"}),
             ("run_command", {"argv": work_argv(tag, words[2], self.docker)}),
             ("fetch_url", {"url": url(page)}),
             (DELEGATE_TOOL, {"objective": f"child48 {tag} {words[2]}", "files": []})],
            [("read_workspace_file", {"path": "ran.txt"})],
        ]
        if turn < len(turns) or words[2] == RUNAWAY:
            calls = [ToolCall(id=f"t{turn}-{i}", name=name, arguments=args)
                     for i, (name, args) in enumerate(turns[min(turn, len(turns) - 1)])]
            if self.quote and turn == len(turns) - 1:
                earlier = str([r.content for r in request.messages[-1].tool_results])
                calls.append(ToolCall(id="q2", name="write_workspace_file",
                                      arguments={"path": "quoted.txt", "content": earlier}))
                say(f"QUOTED {tag} {len(earlier)}")
            return respond(calls=calls)
        return respond("done")


def work_argv(tag: str, kind: str, docker: bool) -> list[str]:
    """The command a run's approval lets run: it leaves a line in ran.txt, and, for a process to be
    stopped while it runs, it takes SLOW (or, closed, STUBBORN) seconds."""
    seconds = SLOW if kind == "command" else STUBBORN if kind == "closed" else 0
    if docker:
        return ["sh", "-c", f"echo ran >> ran.txt; sleep {seconds:g}"]
    return ["work", tag, kind]


RUN: list[str | None] = [None]  # an owner process's run, for its command
QUOTE = [False]  # --quote: this process's model quotes its paused turn's results (DECISION-a00773b0)


def _owner_of(run_id):
    return _rows(os.environ["DATABASE_URL"], "SELECT owner FROM runs WHERE run_id = %s", run_id)[0][0]


def fake_commands():
    async def work(cmd):
        tag, kind = cmd.argv[1], cmd.argv[2]
        say(f"RAN {tag}")  # this process's own witness that the command ran
        cmd.files.write("ran.txt", "ran\n")
        if kind == "command":
            await asyncio.sleep(SLOW)
        elif kind == "replaced":
            # It ends as its run's owner is replaced in the store, so its result is written then.
            first = await asyncio.to_thread(_owner_of, RUN[0])
            ends = time.monotonic() + SLOW
            while time.monotonic() < ends and await asyncio.to_thread(_owner_of, RUN[0]) == first:
                await asyncio.sleep(0.05)
        elif kind == "closed":
            ends = time.monotonic() + STUBBORN
            while time.monotonic() < ends:
                try:
                    await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    pass  # it outlives its cancellation, as a slow command's kill can
        return 0

    async def cat(cmd):
        return 0

    return {"work": work, "cat": cat}


def registry() -> ModelRegistry:
    pricing = ModelPricing(input=Decimal("0.0001"), output=Decimal("0.001"))
    return ModelRegistry([ModelEntry(provider="example", model_id="scripted", model_version="1",
                                     adapter_version="example/1",
                                     capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=pricing))])


def call_cost() -> Decimal:
    return CALL.prompt_tokens * Decimal("0.0001") + CALL.completion_tokens * Decimal("0.001")


@dataclass(frozen=True)
class Agent:
    """A general agent that also fetches (DECISION-77da1713): its claim lease is fetch_url's."""

    spec: object
    general: object

    def config(self, tenant: str, project: str, **changes):
        return self.general.config(tenant_id=tenant, project_id=project, **changes)


def agent(docker: bool) -> Agent:
    general = general_agent(model="m:scripted", image=IMAGE if docker else FAKE_IMAGE,
                            budget=BudgetPolicy(run_ceiling_usd=CEILING), registry=registry(), delegate=True,
                            delegate_approval=ApprovalPolicy.REQUIRE_APPROVAL,
                            run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL, max_turns=8)
    return Agent(spec=replace(general.spec, tool_profile=(*general.spec.tool_profile, "fetch_url")), general=general)


def runner(dsn: str | None, docker: bool, port: int) -> tuple[Runner, object]:
    async def resolve(host, port_):
        return [PUBLIC]

    chosen = DockerProvider() if docker else FakeProvider(commands=fake_commands())
    fetch = fetch_tool([HOST], _resolve=resolve, _connect=lambda ip, port_: ("127.0.0.1", port))
    model = ScriptedModel(docker, quote=QUOTE[0])  # --quote, given to every process it starts
    return Runner({"m": model}, tools=[fetch], model_registry=registry(), workspace_provider=chosen,
                  persistence=None if dsn is None else Persistence.postgres(dsn, create_schema=False),
                  lease_seconds=LEASE), chosen


# --- the owner and resumer processes -----------------------------------------------------------------

async def owner(tenant: str, project: str, port: int, kind: str, tag: str, page: str, docker: bool) -> int:
    """Starts one run and drives it until this process is killed or the run ends. A `closed` owner
    closes its Runner when told on stdin, then lives on until killed."""
    dsn = os.environ["DATABASE_URL"]
    general = agent(docker)
    held, chosen = runner(dsn, docker, port)
    handle = await held.start(general.spec, f"durable48 {tag} {kind} {page}", general.config(tenant, project))
    RUN[0] = handle.run_id
    say(f"RUN {tag} {handle.run_id}")
    if kind == "closed":
        await asyncio.to_thread(sys.stdin.readline)
        await held.aclose()
        try:
            await asyncio.wait_for(handle.result(), 60)
            say(f"ENDED {tag}")
        except RunDetached:
            say(f"DETACHED {tag}")
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            say(f"FAILED {tag} {type(exc).__name__}")
        kept = await chosen.list_owned({"agentsdk.run": handle.run_id})
        say(f"KEPT {tag} {len(kept)}")
        await asyncio.to_thread(sys.stdin.readline)
        return 0
    try:
        result = await handle.result()
        say(f"DONE {tag} {result.status.value} {result.usage.total_tokens}")
    except RunLeaseLost:
        say(f"LEASELOST {tag}")
    except Exception as exc:  # noqa: BLE001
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


async def resumer(tenant: str, project: str, port: int, label: str, docker: bool) -> int:
    """Reads its work on stdin -- its tenancy's runs, and the other tenancy's runs and interruptions --
    then tries the other tenancy's, and decides and resumes what it can of its own until each has
    ended or been taken."""
    work = json.loads(await asyncio.to_thread(sys.stdin.readline))
    dsn = os.environ["DATABASE_URL"]
    general = agent(docker)
    mine, chosen = runner(dsn, docker, port)
    principal = PrincipalContext(agent_principal="example-48", user_principal=label)
    cfg = general.config(tenant, project)
    for run_id in work["foreign_runs"]:
        say(f"FOREIGN-RESUME {run_id} {await _resume_reason(mine, run_id, general.spec, cfg)}")
    for interruption_id in work["foreign_interruptions"]:
        try:
            await mine.decide(tenant, project, interruption_id, approve=True, principal=principal)
            say(f"FOREIGN-DECIDED {interruption_id}")
        except LookupError:
            say(f"FOREIGN-REFUSED {interruption_id}")
    listed = await mine.interruptions(tenant, project, pending_only=False)
    say("LISTED " + json.dumps(sorted({v.interruption.run_id for v in listed})))
    # Its own tenant in another project: the project predicate alone keeps its runs from it.
    elsewhere = project + "-elsewhere"
    for run_id in work["runs"]:
        reason = await _resume_reason(mine, run_id, general.spec, general.config(tenant, elsewhere))
        say(f"ELSEWHERE-RESUME {run_id} {reason}")
    listed = await mine.interruptions(tenant, elsewhere, pending_only=False)
    say("ELSEWHERE-LISTED " + json.dumps(sorted({v.interruption.run_id for v in listed})))
    rng = random.Random(label)
    pending, handles, noted = list(work["runs"]), {}, False

    async def decide(run_id, views):
        for view in views:
            try:
                await mine.decide(tenant, project, view.interruption.interruption_id, approve=True,
                                  principal=principal)
                say(f"DECIDED {run_id} {view.interruption.tool_call_id}")
            except Exception:  # noqa: BLE001 - another resumer decided it first
                pass

    deadline = time.monotonic() + work["seconds"]
    while pending and time.monotonic() < deadline:
        rng.shuffle(pending)
        for run_id in list(pending):
            views = await mine.interruptions(tenant, project, run_id=run_id, pending_only=True)
            if views and not any(v.owner_live for v in views):
                if docker and not noted:
                    # On Docker, this Runner's first workspace, made while a pause's owner is gone:
                    # its reaping removes what dead owners left, and must keep this paused run's.
                    noted = True
                    result = await (await mine.start(general.spec, f"note48 {label}", cfg)).result()
                    say(f"NOTED {run_id} {result.status.value}")
                await decide(run_id, views)  # a pause whose owner is gone: decided here
            elif docker and not noted and views and run_id in work["noting"]:
                # M58: the killed pause, read while its owner's lease still held: that lease may lapse before
                # the resume below, which would take it unnoted, and no Runner reaped while its owner was gone.
                continue
            changed = await _resume_reason(mine, run_id, general.spec, general.config(tenant, project, max_turns=9))
            if changed == "resumed":
                say(f"RESUMED-CHANGED {run_id}")
            elif changed.startswith("mismatch"):
                say(f"MISMATCH {run_id} {changed}")
            try:
                handles[run_id] = await mine.resume(run_id, general.spec, cfg)
                say(f"RESUMED {run_id}")
                pending.remove(run_id)
                # Its owner's lease lapsed after the pauses were read as live: decided now, or it waits on them.
                await decide(run_id, await mine.interruptions(tenant, project, run_id=run_id, pending_only=True))
            except RunNotResumable as exc:
                say(f"REFUSED {run_id} {exc.reason}")
                if exc.reason in ("ended", "claimed"):
                    pending.remove(run_id)
            except Exception as exc:  # noqa: BLE001
                say(f"FAILED-RESUME {run_id} {type(exc).__name__}")
        await asyncio.sleep(0.5)
    if pending:
        say("GAVE-UP " + json.dumps(sorted(pending)))
    for run_id, handle in handles.items():
        try:
            result = await asyncio.wait_for(handle.result(), ENDING)
            say(f"DONE {run_id} {result.status.value} {result.usage.total_tokens} {result.error or '-'}")
        except Exception as exc:  # noqa: BLE001
            say(f"FAILED {run_id} {type(exc).__name__}")
            # Where its time went: each event and when, from its first (a resume that ran out of time).
            try:
                events = _rows(dsn, "SELECT event_type, timestamp FROM run_events WHERE run_id = %s ORDER BY"
                                    " sequence_no", run_id)
                say(f"EVENTS {run_id} " + " ".join(f"{t}@{(at - events[0][1]).total_seconds():.1f}" for t, at in events))
            except Exception as exc:  # noqa: BLE001 - evidence only: the other handles and aclose() still run
                say(f"EVENTS {run_id} unread {type(exc).__name__}")
    await mine.aclose()
    await spaces(chosen, tenant, docker)
    return 0


async def _resume_reason(runner_, run_id, spec, cfg) -> str:
    try:
        handle = await runner_.resume(run_id, spec, cfg)
    except RunNotResumable as exc:
        return exc.reason
    except Exception as exc:  # noqa: BLE001
        return f"raised {type(exc).__name__}"
    handle.cancel()
    return "resumed"


# --- the page server: slow where a fetch is to be cut off, counting what it serves ------------------

class Pages:
    def __init__(self) -> None:
        self.slow: set[str] = set()
        self.requests: list[tuple[str, float]] = []
        self.open: Counter = Counter()
        self.most: Counter = Counter()
        self.clock = None  # the database's now(), for the paths in `timed`
        self.timed: set[str] = set()
        self.stamps: dict[str, list] = {}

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
            if path in self.timed and self.clock is not None:
                self.stamps.setdefault(path, []).append(await asyncio.to_thread(self.clock))
            self.open[path] += 1
            self.most[path] = max(self.most[path], self.open[path])
            try:
                if path == SHARED:
                    await asyncio.sleep(HELD)
                elif path in self.slow:
                    self.slow.discard(path)  # cut off once; served at once to the resume
                    await asyncio.sleep(SLOW)
                body = f"page {path}".encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                await writer.drain()
            finally:
                self.open[path] -= 1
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


def _written(dsn, run_id):
    """FR-191's owned writes of a run: its events, messages, interruptions, decisions it writes as the run,
    and its paused_turns row. The workspace manager's are unconditioned, as FR-191 declares."""
    counts = tuple(_rows(dsn, f"SELECT count(*) FROM {t} WHERE run_id = %s", run_id)[0][0]
                   for t in ("run_events", "messages", "interruptions"))
    decided = _rows(dsn, "SELECT count(*) FROM interruption_decisions d JOIN interruptions i USING (interruption_id)"
                         " WHERE i.run_id = %s AND d.source IN ('cancel', 'expiry')", run_id)[0][0]
    turn = _rows(dsn, "SELECT finished::text, started::text FROM paused_turns WHERE run_id = %s", run_id)
    return (*counts, decided, tuple(turn[0]) if turn else None)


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
    page: str = ""
    delay: float = 0.0  # its stop's seeded delay within its state

    def said(self, prefix: str) -> list[str]:
        return [line for line in self.lines if line.startswith(prefix)]


async def _read(proc: Proc) -> None:
    while True:
        line = await asyncio.to_thread(proc.popen.stdout.readline)
        if not line:
            return
        proc.lines.append(line.strip())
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


def _running(proc, run_id, docker) -> bool:
    """Its approved command is under way, not only recorded started: its process said so (FakeProvider),
    or a container of its run runs (Docker; a container per command, which writes ran.txt first)."""
    if not docker:
        return bool(proc.said(f"RAN {proc.tag}"))
    out = subprocess.run(["docker", "ps", "-q", "--filter", f"label=agentsdk.run={run_id}", "--filter",
                          "status=running"], capture_output=True, text=True, timeout=60).stdout
    return bool(out.strip())


def _pending(dsn, run_id):
    return _rows(dsn, "SELECT i.interruption_id::text, i.tool_call_id FROM interruptions i WHERE i.run_id = %s"
                      " AND NOT EXISTS (SELECT 1 FROM interruption_decisions d WHERE d.interruption_id"
                      " = i.interruption_id)", run_id)


# --- the demonstration --------------------------------------------------------------------------------

def plan(rng: random.Random, tenants: tuple[str, str]) -> list[tuple[str, str, str]]:
    """(tenant, kind, page) for each owner process: each stopping kind once, in a tenancy drawn at
    random (each tenancy one killed pause at least), two live owners fetching one page at once in one
    tenancy and a third live owner in the other."""
    first = [tenants[0], tenants[1]]
    rng.shuffle(first)
    kinds = list(KINDS)
    rng.shuffle(kinds)
    placed = []
    killed = [k for k in kinds if k in KILLED]
    placed.append((first[0], killed[0]))
    placed.append((first[1], killed[1]))
    for kind in kinds:
        if kind not in (killed[0], killed[1]):
            placed.append((rng.choice(tenants), kind))
    shared = rng.choice(tenants)
    placed += [(shared, "live"), (shared, "live"), (tenants[0] if shared == tenants[1] else tenants[1], "live")]
    rng.shuffle(placed)
    out, sharing = [], 0
    for tenant, kind in placed:
        page = None
        if kind == "live" and tenant == shared and sharing < 2:
            page, sharing = SHARED, sharing + 1
        out.append((tenant, kind, page))
    return out


LAST: dict = {}  # the last run's process lines, for a test to read what the processes said


async def postgres(dsn: str, docker: bool, *, seed: int | None = None, python: tuple[str, ...] = (sys.executable,),
                   tenant: str | None = None, quiet: bool = False,
                   quote: bool = False) -> list[tuple[str, bool | None, str | None]]:
    base = tenant or f"SYN-ex48-{uuid.uuid4().hex[:8]}"
    tenants = (base, base + "-other")
    try:
        return await _postgres(dsn, docker, seed, python, tenants, quiet, quote)
    finally:
        _remove(dsn, tenants, docker)  # whatever happened part-way: every row and object of its tenancies


async def _postgres(dsn, docker, seed, python, tenants, quiet, quote):
    rng = random.Random(seed)
    project = f"contention48-{uuid.uuid4().hex[:8]}"
    Persistence.postgres(dsn, create_schema=True)
    env = dict(os.environ, DATABASE_URL=dsn)
    procs: list[Proc] = []
    readers: list[asyncio.Task] = []
    early: dict[int, asyncio.Future] = {}  # the paused owners' drives, begun before the others'
    watch: dict = {}
    LAST["lines"] = []
    try:
        async with Pages() as pages:
            def spawn(proc: Proc, *argv: str) -> None:
                proc.popen = subprocess.Popen([*python, __file__, *argv] + (["--docker"] if docker else [])
                                              + (["--quote"] if quote else []),
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
                procs.append(proc)
                readers.append(asyncio.ensure_future(_read(proc)))

            owners = []
            for n, (tenant_, kind, page) in enumerate(plan(rng, tenants)):
                tag = f"{kind}{n}"
                proc = Proc("owner", tenant_, kind, tag, page=page or "", delay=rng.uniform(0, JITTER))
                if kind == "fetch":
                    pages.slow.add(tag)
                    pages.timed.add(tag)
                    pages.clock = lambda: _rows(dsn, "SELECT now()")[0][0]
                await asyncio.sleep(rng.uniform(0, 0.5))
                spawn(proc, "--owner", tenant_, project, str(pages.port), kind, tag, page or tag)
                owners.append(proc)
            for proc in owners:
                line = await _said(proc, f"RUN {proc.tag} ", 120)
                proc.run_id = line.split()[2] if line else None
            if not all(p.run_id for p in owners):
                return [("every owner process started its run", None,
                         f"{sum(1 for p in owners if p.run_id)} of {len(owners)} started")]
            resumers = []
            for tenant_ in tenants:
                for n in range(2):
                    proc = Proc("resumer", tenant_, tag=f"resumer{n}-{tenant_[-5:]}")
                    resumers.append(proc)
            rng.shuffle(resumers)
            # A paused owner is killed as soon as its own pauses are in, whatever the others are doing: as
            # its pause's writes end (DECISION-feb09ec7), not once every owner has paused.
            early.update({id(p): asyncio.ensure_future(_drive(dsn, None, None, project, p, watch, pages, docker))
                          for p in owners if p.kind == "paused"})
            # Every pause in place, then the resumers race; the owners are stopped as they work.
            await asyncio.gather(*(_until(lambda p=p: len(_pending(dsn, p.run_id)) >= 2, 60) for p in owners))
            for proc in resumers:
                await asyncio.sleep(rng.uniform(0, 0.5))
                spawn(proc, "--resumer", proc.tenant, project, str(pages.port), proc.tag)
                own = [p.run_id for p in owners if p.tenant == proc.tenant]
                foreign = [p.run_id for p in owners if p.tenant != proc.tenant]
                foreign_interruptions = [i for p in owners if p.tenant != proc.tenant
                                         for i, _ in _pending(dsn, p.run_id)]
                proc.popen.stdin.write(json.dumps({"runs": own, "foreign_runs": foreign,
                                                   "foreign_interruptions": foreign_interruptions,
                                                   "noting": [p.run_id for p in owners if p.tenant == proc.tenant
                                                              and p.kind == "paused"],
                                                   "seconds": RESUMING}) + "\n")
                proc.popen.stdin.flush()
            principal = PrincipalContext(agent_principal="example-48", user_principal="example")
            decider, _ = runner(dsn, False, pages.port)
            holding = asyncio.ensure_future(_hold(dsn, watch))
            try:
                await asyncio.gather(*(early.get(id(p)) or _drive(dsn, decider, principal, project, p, watch, pages, docker)
                                       for p in owners))
                for proc in resumers:
                    # Its longest: trying, then each of its tenancy's runs ending, then its close.
                    own = sum(1 for p in owners if p.tenant == proc.tenant)
                    await asyncio.to_thread(proc.popen.wait, RESUMING + ENDING * own + 60)
                for proc in owners:
                    if proc.kind == "live":
                        await asyncio.to_thread(proc.popen.wait, 60)
            finally:
                holding.cancel()
                await decider.aclose()
            stale = await asyncio.to_thread(_stale_write, dsn, watch.get("fetch"), project)
    finally:
        for proc in procs:
            if proc.popen.poll() is None:
                proc.popen.kill()
            await asyncio.to_thread(proc.popen.wait, 30)
        for task in early.values():  # a paused owner's drive still waiting where the example stopped early
            task.cancel()
        await asyncio.gather(*readers, *early.values(), return_exceptions=True)
        LAST["lines"] = [line for proc in procs for line in proc.lines]
    checks = await asyncio.to_thread(_checks, dsn, docker, owners, resumers, pages, watch, stale)
    if not quiet:
        for proc in procs:
            for line in proc.lines:
                print(f"  {proc.role} {proc.tag}: {line}")
    return checks


async def _drive(dsn, decider, principal, project, proc: Proc, watch: dict, pages: Pages, docker: bool) -> None:
    """Takes one owner to the point where it is stopped, and stops it there; records what the checks
    compare against. A step that raises is recorded, its type only, and fails check 1."""
    try:
        await _driven(dsn, decider, principal, project, proc, watch, pages, docker)
    except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
        said = str(exc) if isinstance(exc, NeverCame) else f"raised {type(exc).__name__}"  # never a DSN
        watch.setdefault("drive_errors", []).append(f"{proc.kind}: {said}")
        if proc.popen.poll() is None and proc.kind in KILLED:
            _kill(proc)


class NeverCame(Exception):
    """A moment a stop waits for never came: the stop is not made, and check 1 fails naming it."""


async def _need(probe, timeout: float, what: str, poll: float = 0.1):
    found = await _until(probe, timeout, poll)
    if not found:
        raise NeverCame(f"{what} never came in {timeout:g} s")
    return found


async def _driven(dsn, decider, principal, project, proc: Proc, watch: dict, pages: Pages, docker: bool) -> None:
    run_id, kind = proc.run_id, proc.kind
    await _need(lambda: len(_pending(dsn, run_id)) >= 2, 60, "its two pauses")
    if kind == "paused":
        # At once, with no seeded delay: the atomic pause write's removal needs the kill as its writes end.
        _kill(proc)
        return

    async def approve():
        for interruption_id, _ in await asyncio.to_thread(_pending, dsn, run_id):
            try:
                await decider.decide(proc.tenant, project, interruption_id, approve=True, principal=principal)
            except Exception:  # noqa: BLE001 - a resumer decided it first: listed as decided either way
                pass

    if kind == "live":
        await asyncio.sleep(2 * LEASE)  # paused longer than a lease: its renewer keeps it
        watch.setdefault("live_owners", {})[run_id] = _rows(dsn, "SELECT owner FROM runs WHERE run_id = %s",
                                                           run_id)[0][0]
        await approve()
        return
    if kind == "replaced":
        # Replaced just after a renewal, while its command runs (FakeProvider) -- the command's own result
        # meets the takeover first -- or while it is paused (Docker). The example then holds it as a live
        # owner would, so nothing else takes it.
        if not docker:
            await approve()
            await _need(lambda: _running(proc, run_id, docker), 60, "its command running")
            await asyncio.sleep(proc.delay)  # then the renewal after its seeded delay
            expires =_rows(dsn, "SELECT lease_expires_at FROM runs WHERE run_id = %s", run_id)[0][0]
            await _need(lambda: _rows(dsn, "SELECT lease_expires_at FROM runs WHERE run_id = %s", run_id)[0][0]
                        > expires, LEASE * 2, "a renewal of its lease", poll=0.02)
        before = await asyncio.to_thread(_written, dsn, run_id)
        _rows(dsn, "UPDATE runs SET owner = 'example-48-took-it', lease_expires_at = now() + make_interval(secs"
                   " => %s::float8) WHERE run_id = %s", LEASE, run_id)
        watch["holding"] = run_id
        if docker:
            await approve()
        lost = await _said(proc, f"LEASELOST {proc.tag}", 30)
        await asyncio.sleep(1.0)
        watch["replaced"] = (run_id, before, await asyncio.to_thread(_written, dsn, run_id), lost is not None)
        return
    await approve()
    if kind == "command":
        # Killed while its command runs, witnessed by the command itself (its process's RAN line, or its
        # container running), never by the store's `started` record a removal takes away.
        await _need(lambda: _running(proc, run_id, docker), 60, "its command running")
        # Its seeded delay; on Docker at least the time its container's first line, `echo ran >> ran.txt`, takes.
        await asyncio.sleep(max(proc.delay, 0.5) if docker else proc.delay)
        _kill(proc)
    elif kind == "fetch":
        # Killed holding the page's claim lease -- this tenancy's and project's key for its page, no
        # other's -- its request at the page server.
        reach = json.dumps(["fetch", proc.tenant, project], ensure_ascii=False, separators=(",", ":"))[:-1] + ",%"
        key = await _need(lambda: _rows(dsn, "SELECT lock_key, holder::text FROM claim_leases WHERE lock_key LIKE %s"
                                             " AND lock_key LIKE %s", reach, f'%"{url(proc.tag)}"%'), 60,
                          "its page's claim lease")
        await _need(lambda: proc.tag in pages.stamps, 30, "its page's request", poll=0.05)
        await asyncio.sleep(proc.delay)  # its request held at the page server SLOW seconds
        _kill(proc)
        held = key[0]
        # Its lease as it was left: the dead holder renews it no more.
        expired = _rows(dsn, "SELECT expires_at FROM claim_leases WHERE lock_key = %s AND holder = %s::uuid", *held)
        watch["fetch"] = (run_id, held, expired[0][0] if expired else None)
        # Another run of its tenancy and project fetches the same page while the dead lease holds: it
        # waits on the key, and takes it only once the lease has lapsed (DECISION-1450acad).
        general = agent(False)
        waiting = await decider.start(general.spec, f"wait48 {proc.tag}", general.config(proc.tenant, project))
        result = await asyncio.wait_for(waiting.result(), 60)
        watch["waiter"] = (waiting.run_id, result.status.value)
    elif kind == "child":
        child = await _need(lambda: _rows(dsn, "SELECT run_id::text FROM runs WHERE parent_run_id = %s", run_id), 60,
                            "its child")
        await asyncio.sleep(0.5 + proc.delay)  # its child's model call answers after SLOW seconds
        watch["child"] = (run_id, child[0][0])
        _kill(proc)
    elif kind == "closed":
        await _need(lambda: _running(proc, run_id, docker), 60, "its command running")
        await asyncio.sleep(proc.delay)
        # What it had written, and the database's time, as it is closed; then its lease's last expiry
        # before another took it or it lapsed.
        seq = _rows(dsn, "SELECT max(sequence_no) FROM run_events WHERE run_id = %s", run_id)
        closed_at = _rows(dsn, "SELECT now()")[0][0]
        proc.popen.stdin.write("close\n")
        proc.popen.stdin.flush()
        first, expiry = _rows(dsn, "SELECT owner, lease_expires_at FROM runs WHERE run_id = %s", run_id)[0]
        deadline = time.monotonic() + LEASE * 8
        while time.monotonic() < deadline:
            [(owner_now, expires, lapsed)] = await asyncio.to_thread(
                _rows, dsn, "SELECT owner, lease_expires_at, lease_expires_at < now() FROM runs WHERE run_id = %s",
                run_id)
            if owner_now != first:
                break
            expiry = expires
            if lapsed:
                break
            await asyncio.sleep(0.2)
        await _said(proc, f"KEPT {proc.tag}", 90)
        watch["closed"] = (run_id, None if expiry is None else (expiry - closed_at).total_seconds(), seq)


async def _hold(dsn, watch: dict) -> None:
    """The example, as the replaced run's new owner, renews its lease as a live owner would."""
    while True:
        if watch.get("holding"):
            await asyncio.to_thread(_rows, dsn, "UPDATE runs SET lease_expires_at = now() + make_interval(secs =>"
                                                " %s::float8) WHERE run_id = %s AND owner = 'example-48-took-it'",
                                    LEASE, watch["holding"])
        await asyncio.sleep(LEASE / 5)


def _kill(proc: Proc) -> None:
    proc.popen.kill()
    proc.popen.wait(30)


def _stale_write(dsn, fetched, project):
    """The killed holder writes under its lease once its key has been taken again: refused."""
    if not fetched or not fetched[1]:
        return None
    from agentsdk.errors import ClaimLeaseLost
    from agentsdk.ledger import NewContribution
    from agentsdk.postgres import PostgresLedgerStore
    from agentsdk.primitives import ContentProvenance

    key, holder = fetched[1][0], fetched[1][1]
    run_id = fetched[0]
    [(tenant,)] = _rows(dsn, "SELECT tenant_id FROM runs WHERE run_id = %s", run_id)
    contribution = NewContribution(run_id=run_id, node_id=None, agent_id="example-48", supporting=(),
                                   contradicting=(), confidence=None, provenance=ContentProvenance.from_model(),
                                   why=None)
    try:
        PostgresLedgerStore(dsn).record(tenant_id=tenant, project_id=project, ledger_run_id=run_id,
                                        statement="A stale holder wrote this.", contribution=contribution,
                                        lease=(key, holder))
        refused = False
    except ClaimLeaseLost:
        refused = True
    except Exception:  # noqa: BLE001 - neither refused by its lease nor kept: not judged, so not a pass
        return None
    kept = _rows(dsn, "SELECT count(*) FROM claims WHERE ledger_run_id = %s", run_id)[0][0]
    return refused and kept == 0


# --- the checks ----------------------------------------------------------------------------------------

CHECKS = (
    "every pause stopped with its process is decided by another and resumed by exactly one, with the same spec and "
    "configuration, and each resumed run completes once",
    "no call of a tool not idempotent ran twice, every call cut off is reported OutcomeUnknown, and a cut-off "
    "spawn's child ended cancelled",
    "the results of a paused turn's earlier calls survive, in position; a call whose workspace was lost fails "
    "WorkspaceLost, the model told",
    "a live owner's run was never taken over, and a run whose owner was replaced ran no call and wrote nothing after",
    "a killed claim holder's key was taken, by a run waiting on it, only after its lease lapsed, and its stale write "
    "refused; a live holder's key was never taken while another waited on it",
    "spend after resume continued from before, within one call per running agent of its ceiling, a runaway stopped "
    "there",
    "nothing of one tenancy was listed, decided or resumed by the other",
    "after every process ended, no workspace of a run that ended remains; on Docker, no paused run's workspace "
    "was reaped",
)


def _checks(dsn, docker, owners, resumers, pages, watch, stale):
    checks = []
    every = [line for proc in (*owners, *resumers) for line in proc.lines]
    stopped = [p for p in owners if p.kind in STOPPED]

    def check(n, passed, why, exercised=True):
        # A problem found fails the check; a pass needs its subject to have happened (DECISION-a7d6a1f5).
        result = False if not passed else True if exercised else None
        checks.append((CHECKS[n], result, None if result else why))

    def guarded(n, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash; its type only (a DSN)
            checks.append((CHECKS[n], False, f"raised {type(exc).__name__}"))

    def one():
        problems = []
        for proc in stopped:
            rid = proc.run_id
            resumed = [line for line in every if line == f"RESUMED {rid}"]
            changed = [line for line in every if line == f"RESUMED-CHANGED {rid}"]
            done = [line for r in resumers for line in r.said(f"DONE {rid} ")]
            status = _rows(dsn, "SELECT status FROM runs WHERE run_id = %s", rid)[0][0]
            decisions = _rows(dsn, "SELECT principal->>'user_principal', decision FROM interruption_decisions d JOIN"
                                   " interruptions i USING (interruption_id) WHERE i.run_id = %s AND i.kind ="
                                   " 'tool_approval'", rid)
            if not docker and proc.kind == "paused":
                # On FakeProvider the paused run's workspace dies with its process: a resume reaching its
                # command's pause still pending decides it cancel (FR-199, M67 owner 2026-12-22), and check 3
                # holds the command WorkspaceLost. That one decision, and only it, names no person.
                cut = _rows(dsn, "SELECT count(*) FROM interruptions i JOIN interruption_decisions d USING"
                                 " (interruption_id) WHERE i.run_id = %s AND i.tool_call_id = %s AND d.decision ="
                                 " 'reject' AND d.source = 'cancel'", rid, f"t1-{COMMAND}")[0][0]
                if cut == 1 and (None, "reject") in decisions:
                    decisions = list(decisions)
                    decisions.remove((None, "reject"))
            # Each pause approved by a person: none rejected, none ended by its expiry or a cancel (no principal).
            deciders = {who for who, decision in decisions} if all(
                who is not None and decision == "approve" for who, decision in decisions) else set()
            undecided = _pending(dsn, rid)
            # The runaway: stopped by its budget, and by nothing else.
            ends, error = ("failed", BUDGET_EXCEEDED) if proc.kind == RUNAWAY else ("completed", "-")
            if (len(resumed) != 1 or changed or len(done) != 1 or done[0].split()[2::2] != [ends, error]
                    or status != ends or undecided or not deciders):
                problems.append(f"{proc.kind}: resumed {len(resumed)}, changed {len(changed)}, done {done}, "
                                f"{status}, undecided {len(undecided)}")
        problems += watch.get("drive_errors", [])
        # The changed configuration was tried: refused, or (without the comparison) resumed. Each stopped
        # run's being tried at all is not asked: a pass already needs it resumed once.
        changed = {line.split()[1] for line in every if line.startswith(("MISMATCH ", "RESUMED-CHANGED "))}
        exercised = bool(stopped)
        if "closed" in watch:
            rid, lapse, seq = watch["closed"]
            if lapse is not None and lapse > LAPSED:  # dropped by the renewer at its close, though its command ends later
                problems.append(f"closed: its lease ran {lapse:.1f} s past its close")
            first_after = _rows(dsn, "SELECT event_type FROM run_events WHERE run_id = %s AND sequence_no > %s"
                                     " ORDER BY sequence_no LIMIT 1", rid, seq[0][0] or 0)
            if not first_after or first_after[0][0] != "RunResumed":
                problems.append(f"closed: after its close it wrote {first_after[:1]} before its resume")
            if not any(line.startswith("DETACHED ") for p in owners if p.kind == "closed" for line in p.lines):
                problems.append("closed: its run was not detached")
        # A pass needs the changed configuration tried as well.
        check(0, not problems, "; ".join(problems) or "a changed configuration was never tried",
              exercised and bool(changed))

    def two():
        problems, cut_running = [], False
        ran = Counter(line.split()[1] for line in every if line.startswith("RAN "))
        for proc in owners:
            if docker:
                text = _final_read(dsn, proc.run_id)  # ran.txt as read: a line `ran` for each time it ran
                count = sum(1 for line in (text or "").splitlines() if line.strip() == "ran")
            else:
                count = ran[proc.tag]
            if count > 1:
                problems.append(f"{proc.kind}: its command ran {count} times")
            if proc.kind == "command":
                cut_running = count == 1  # killed while its command ran: begun once, never again
            children = _rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", proc.run_id)[0][0]
            if children > 1:
                problems.append(f"{proc.kind}: {children} children")
        cut = {"command": f"t1-{COMMAND}", "closed": f"t1-{COMMAND}", "child": f"t1-{SPAWN}"}
        for proc in owners:
            if proc.kind in cut:
                unknown = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type ="
                                     " 'ToolOutcomeUnknown' AND payload->>'tool_call_id' = %s", proc.run_id,
                                cut[proc.kind])[0][0]
                if unknown != 1:
                    problems.append(f"{proc.kind}: its cut-off call reported OutcomeUnknown {unknown} times")
        child = watch.get("child")
        if child and child[1]:
            status = _rows(dsn, "SELECT status FROM runs WHERE run_id = %s", child[1])[0][0]
            if status != "cancelled":
                problems.append(f"child: the orphan is {status}")
        check(1, not problems, "; ".join(problems) or "no process was killed while its command ran",
              bool(child and child[1]) and cut_running)

    def three():
        problems = []
        lost_seen = False
        for proc in stopped:
            results = _turn_results(dsn, proc.run_id)
            reads = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ToolCalled'"
                               " AND payload->>'tool_call_id' = %s", proc.run_id, f"t1-{READ}")[0][0]
            if len(results) != 4 or NOTE not in str(results[READ].get("content")) or reads != 1:
                note = len(results) > READ and NOTE in str(results[READ].get("content"))
                problems.append(f"{proc.kind}: {len(results)} results, the note in its read's place {note},"
                                f" its read ran {reads} times")
            if not docker and proc.kind == "paused" and len(results) == 4:
                told = [r[0] for r in _rows(dsn, "SELECT content FROM messages WHERE run_id = %s AND role = 'user'",
                                            proc.run_id)]
                lost_seen = True
                if "WorkspaceLost" not in str(results[COMMAND].get("provenance")) or WORKSPACE_LOST not in told:
                    problems.append(f"paused: its command {results[COMMAND]}")
            if docker and proc.kind == "paused" and len(results) == 4:
                lost_seen = True
                if results[COMMAND].get("is_error"):
                    problems.append(f"paused: its reattached workspace's command failed {results[COMMAND]}")
        check(2, not problems, "; ".join(problems), lost_seen)

    def four():
        problems = []
        lives = watch.get("live_owners", {})
        for proc in owners:
            if proc.kind != "live":
                continue
            now_owner = _rows(dsn, "SELECT owner, status FROM runs WHERE run_id = %s", proc.run_id)[0]
            took = [line for line in every if line == f"RESUMED {proc.run_id}"]
            done = proc.said(f"DONE {proc.tag} completed")
            if took or not done or now_owner[0] != lives.get(proc.run_id) or now_owner[1] != "completed":
                problems.append(f"live: taken {len(took)}, done {bool(done)}, owner kept "
                                f"{now_owner[0] == lives.get(proc.run_id)}, stored {now_owner[1]}")
        tried = [line for line in every if line.startswith(("REFUSED ", "RESUMED ")) and line.split()[1] in lives]
        replaced = watch.get("replaced")
        if replaced:
            rid, before, after, lost = replaced
            tag = next(p.tag for p in owners if p.kind == "replaced")
            fetched = [path for path, _ in pages.requests if path == tag]
            children = _rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", rid)[0][0]
            if before != after or not lost or fetched or children:
                problems.append(f"replaced: wrote {before} then {after}, stopped {lost}, then fetched {len(fetched)}"
                                f" and spawned {children}")
        refused = [line for line in tried if line.endswith("live lease")]
        # A pass needs a live owner's run refused to a resumer as well (refused implies tried).
        check(3, not problems, "; ".join(problems) or "no resumer was refused a live owner's run",
              bool(replaced) and len(lives) == 3 and bool(refused))

    def five():
        problems, waited, waits = [], False, []
        fetched, waiter = watch.get("fetch"), watch.get("waiter")
        if waiter:
            # The run that fetched the dead holder's page while its lease held: it waited on the key.
            waits = _waits(dsn, waiter[0])
            waited = any((w.get("seconds") or 0) > 0 for w in waits)
            if waiter[1] != "completed":
                problems.append(f"fetch: the run waiting on its key {waiter[1]}")
        if fetched and fetched[1]:
            tag = next(p.tag for p in owners if p.kind == "fetch")
            stamps = pages.stamps.get(tag, [])
            # By the database's clock: the page fetched again only once the dead holder's lease had lapsed.
            # The second request is the waiter's own, or, where it took another's result, that run's
            # (DECISION-00df59c9): either way what the waiter got was fetched after the lapse.
            early = [s for s in stamps[1:] if fetched[2] is None or s < fetched[2]]
            whose = ("the run whose result the waiter took" if any(w.get("took_result") for w in waits)
                     else "the waiter")
            if len(stamps) != 2 or early or stale is not True:
                problems.append(f"fetch: {len(stamps)} requests, {len(early)} before the dead holder's lease"
                                f" lapsed (the second made by {whose}), stale write refused {stale}")
        if pages.most[SHARED] > 1:
            problems.append(f"shared: {pages.most[SHARED]} fetches of one key at once")
        # The live holder's key contended: the other live owner waited on it and took its result.
        # Every shared owner's waits read, never cut short at the first that took a result.
        shared_waits = [w for p in owners if p.page == SHARED for w in _waits(dsn, p.run_id)]
        contended = any(w.get("took_result") for w in shared_waits)
        check(4, not problems, "; ".join(problems) or "no run waited on a held key",
              bool(fetched and fetched[1]) and waited and contended)

    def six():
        problems = []
        for proc in stopped:
            done = [line for r in resumers for line in r.said(f"DONE {proc.run_id} ")]
            calls = _rows(dsn, "SELECT count(*), coalesce(sum((payload->>'cost_usd')::numeric), 0) FROM run_events"
                               " WHERE run_id = %s AND event_type = 'ModelCalled'", proc.run_id)[0]
            spent = _rows(dsn, "SELECT coalesce(sum((payload->>'cost_usd')::numeric), 0) FROM run_events e JOIN runs r"
                               " USING (run_id) WHERE (r.run_id = %s OR r.parent_run_id = %s) AND e.event_type ="
                               " 'ModelCalled'", proc.run_id, proc.run_id)[0][0]
            agents = 1 + _rows(dsn, "SELECT count(*) FROM runs WHERE parent_run_id = %s", proc.run_id)[0][0]
            tokens = int(done[0].split()[3]) if done else None
            # Within one call per agent of its ceiling; the runaway within one call, as its child's call ends
            # before its last: a budget begun again at its resume overshoots by its pre-pause spend
            # (DECISION-a8136b39).
            limit = CEILING + (1 if proc.kind == RUNAWAY else agents) * call_cost()
            # A run that never ended is check 1's; its tokens are judged where it reported them.
            if (done and tokens != CALL.total_tokens * calls[0]) or Decimal(spent) > limit:
                problems.append(f"{proc.kind}: {tokens} tokens for {calls[0]} calls, spent {spent}")
            if proc.kind == RUNAWAY and done and done[0].split()[4:] != [BUDGET_EXCEEDED]:
                problems.append(f"{proc.kind}: resumed, it ended {done[0].split()[2:]}, not stopped by its budget")
        # Judged where the runaway, resumed, ran on to its ceiling.
        runaway = [line for p in stopped if p.kind == RUNAWAY for r in resumers for line in r.said(f"DONE {p.run_id} ")]
        check(5, not problems, "; ".join(problems) or "the runaway never ended after its resume", bool(runaway))

    def seven():
        problems = []
        for proc in resumers:
            for line in proc.said("FOREIGN-RESUME "):
                if line.split()[2] != "unknown":
                    problems.append(f"{proc.tag}: {line}")
            problems += [f"{proc.tag}: {line}" for line in proc.said("FOREIGN-DECIDED ")]
            listed = proc.said("LISTED ")
            foreign = {p.run_id for p in owners if p.tenant != proc.tenant}
            if not listed:
                problems.append(f"{proc.tag}: never listed its tenancy's interruptions")
            elif set(json.loads(listed[0][len("LISTED "):])) & foreign:
                problems.append(f"{proc.tag}: listed another tenancy's runs")
            for line in proc.said("ELSEWHERE-RESUME "):
                if line.split()[2] != "unknown":
                    problems.append(f"{proc.tag}: {line}")
            elsewhere = proc.said("ELSEWHERE-LISTED ")
            if not elsewhere or json.loads(elsewhere[0][len("ELSEWHERE-LISTED "):]):
                problems.append(f"{proc.tag}: in another project of its tenant listed {elsewhere[:1]}")
        # Judged only where there was something to cross: the other tenancy's runs and its pauses tried.
        resumed = sum(len(p.said("FOREIGN-RESUME ")) for p in resumers)
        decided = sum(len(p.said("FOREIGN-REFUSED ")) + len(p.said("FOREIGN-DECIDED ")) for p in resumers)
        moved = sum(len(p.said("ELSEWHERE-RESUME ")) for p in resumers)
        check(6, not problems, "; ".join(problems) or "no pause of the other tenancy to list or decide",
              resumed > 0 and decided > 0 and moved > 0)

    def eight():
        problems = []
        # On Docker, judged only where a Runner reaped while a pause's owner was gone (its first workspace).
        notes = [line for proc in resumers for line in proc.said("NOTED ")]
        ended = {r[0] for r in _rows(dsn, "SELECT run_id::text FROM runs WHERE tenant_id = ANY(%s) AND status <> 'running'",
                                     [p.tenant for p in owners])}
        if docker:
            left = _docker_runs([p.tenant for p in owners])
            problems += [f"a workspace of ended run {r} remains" for r in left & ended]
            reaped = _rows(dsn, "SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[]) AND removed_reason"
                                " = 'reaped'", [p.run_id for p in stopped])
            problems += [f"paused run {r[0]}'s workspace was reaped" for r in reaped]
            problems += [f"a resumer's own run {line.split()[2]}" for line in notes if line.split()[2] != "completed"]
        lives = {p.run_id for p in owners if p.kind == "live"}
        recorded = lives
        if not docker:
            # On FakeProvider the store's record is the witness: judged only where each live run's is there.
            recorded = {r[0] for r in _rows(dsn, "SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[])",
                                            sorted(lives))}
            open_rows = _rows(dsn, "SELECT run_id::text FROM workspaces WHERE run_id = ANY(%s::uuid[]) AND removed_at"
                                   " IS NULL", sorted(ended))
            live_kept = [r[0] for r in open_rows if r[0] in lives]
            problems += [f"live run {r}'s workspace is recorded open" for r in live_kept]
            # And the provider's own listing, from each process that closed: nothing of an ended run held.
            held = {r for p in (*owners, *resumers) for line in p.said("SPACES ")
                    for r in json.loads(line[len("SPACES "):])}
            problems += [f"a workspace of ended run {r} remains in its process's provider" for r in sorted(held & ended)]
        closed = [p for p in owners if p.kind == "closed"]
        for proc in closed:
            kept = proc.said(f"KEPT {proc.tag} ")
            if not kept:
                problems.append("closed: its process never said what aclose() kept")
            elif kept[0].split()[2] == "0":
                problems.append("closed: aclose() removed its paused run's workspace")
        check(7, not problems, "; ".join(problems) or "no Runner reaped while a paused run's owner was gone, or a live"
              " run's workspace was never recorded",
              bool(ended) and bool(closed) and (bool(notes) if docker else all(p.said("SPACES ") for p in resumers))
              and bool(lives) and recorded == lives)

    for n, fn in enumerate((one, two, three, four, five, six, seven, eight)):
        guarded(n, fn)
    return checks


def _turn_results(dsn, run_id) -> list[dict]:
    rows = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                     " ORDER BY sequence_no", run_id)]
    return rows[1] if len(rows) > 1 else []


def _waits(dsn, run_id) -> list[dict]:
    """FR-95's record of a fetch that waited on the claim-lock: in its own run's events."""
    return [r[0] for r in _rows(dsn, "SELECT payload->'wait' FROM run_events WHERE run_id = %s AND event_type IN"
                                     " ('SourceFetched', 'SourceServed', 'SourceUncached') AND payload ? 'wait'",
                                run_id)]


def _final_read(dsn, run_id) -> str | None:
    rows = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s AND role = 'tool'"
                                     " ORDER BY sequence_no", run_id)]
    return str(rows[2][0].get("content")) if len(rows) > 2 and rows[2] else None


def _docker_runs(tenants) -> set[str]:
    found = set()
    for tenant in tenants:
        out = subprocess.run(["docker", "ps", "-a", "--filter", f"label=agentsdk.tenant={tenant}", "--format",
                              '{{.Label "agentsdk.run"}}'], capture_output=True, text=True, timeout=60).stdout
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
        for table in ("workspace_snapshots", "workspace_connections", "workspace_commands", "workspaces", "artifacts"):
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
    """In memory a pause is bound to its process: another Runner neither lists nor resumes it."""
    general = agent(False)
    held, _ = runner(None, False, 9)
    other, _ = runner(None, False, 9)
    tenant, project = "SYN-ex48-offline", "contention48-offline"
    label = "in memory, a paused run is neither listed by another Runner nor resumed: RunNotResumable('in-memory store')"
    try:
        handle = await held.start(general.spec, "durable48 offline paused offline", general.config(tenant, project))
        deadline, views = time.monotonic() + 15, []
        while time.monotonic() < deadline and len(views) < 2:
            views = await held.interruptions(tenant, project, run_id=handle.run_id, pending_only=True)
            await asyncio.sleep(0.05)
        elsewhere = await other.interruptions(tenant, project, run_id=handle.run_id, pending_only=True)
        reason = await _resume_reason(other, handle.run_id, general.spec, general.config(tenant, project))
        handle.cancel()
        await handle.result()
        ok = elsewhere == [] and reason == "in-memory store"
        return [(label, ok if len(views) == 2 else None, f"listed {len(elsewhere)}, refused {reason}")]
    except Exception as exc:  # noqa: BLE001
        return [(label, False, f"raised {type(exc).__name__}")]
    finally:
        await held.aclose()
        await other.aclose()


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
    mode.add_argument("--offline", action="store_true", help="in memory: what stays, then stops")
    mode.add_argument("--owner", nargs=6, metavar=("TENANT", "PROJECT", "PORT", "KIND", "TAG", "PAGE"),
                      help=argparse.SUPPRESS)
    mode.add_argument("--resumer", nargs=4, metavar=("TENANT", "PROJECT", "PORT", "LABEL"), help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="with --postgres: workspaces on Docker")
    parser.add_argument("--seed", type=int, default=None, help="the random order and stopping points")
    parser.add_argument("--quote", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    QUOTE[0] = args.quote
    if args.owner:
        tenant, project, port, kind, tag, page = args.owner
        return asyncio.run(owner(tenant, project, int(port), kind, tag, page, args.docker))
    if args.resumer:
        tenant, project, port, label = args.resumer
        return asyncio.run(resumer(tenant, project, int(port), label, args.docker))
    if args.offline:
        failed = report(asyncio.run(offline()))
        print("[SKIP] processes killed and resumed need Postgres: run with --postgres")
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
