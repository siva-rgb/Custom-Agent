"""47 - Durable pauses: a run paused on approval outlives its process, and another process resumes it.

On PostgreSQL a top-level run paused on tool approval records its paused turn (FR-196). When its
process dies, any Runner on its store resumes it with the same spec and configuration once its
lease lapses (FR-197): finished calls are kept in position, nothing finished runs again, its spend
continues, and its workspace is reattached -- or, when it is gone, replaced, with the model told
(FR-199). `aclose()` detaches a paused run instead of cancelling it (FR-193). Each check names its
subject with a store witness and fails when the subject never happened (KNOWLEDGE-1afcf6b2):

  1. a killed process's pauses -- a spawn approval and a run_command approval, after an earlier
     batch ran -- are listed owner_live false and decided by this process;
  2. the resumed run completes: the earlier batch's result kept in position and run once, and its
     usage continuous across the stop, its child's spend on the child's own rows;
  3. its workspace: reattached with its file on Docker; on FakeProvider, whose workspaces die with
     their process, lost -- the paused run_command fails WorkspaceLost and the model is told;
  4. a resume with a changed spec, a changed configuration, a child, or a live lease is refused,
     before anything is written;
  5. aclose() detaches a paused run: RunDetached, nothing written, its workspace kept, and it is
     resumable once its lease lapses;
  6. a paused run whose Runner.run caller is cancelled still ends cancelled.

Run it
  python scripts/47_durable_pauses.py --offline            # in memory: the refusal that stays
  python scripts/47_durable_pauses.py --postgres           # PostgreSQL (DATABASE_URL), FakeProvider
  python scripts/47_durable_pauses.py --postgres --docker  # PostgreSQL and Docker

The paused run of checks 1 to 3 is started by a second process this script starts and kills.
Docker needs the image below on the host:
  docker pull python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentsdk import Persistence, RunStatus, Runner  # noqa: E402
from agentsdk.budget import BudgetPolicy  # noqa: E402
from agentsdk.delegation import DELEGATE_TOOL  # noqa: E402
from agentsdk.errors import RunDetached, RunNotResumable  # noqa: E402
from agentsdk.identity import PrincipalContext  # noqa: E402
from agentsdk.loop import WORKSPACE_LOST  # noqa: E402
from agentsdk.model import ModelResponse, StopReason, Usage  # noqa: E402
from agentsdk.presets import general_agent  # noqa: E402
from agentsdk.primitives import Message, Role, ToolCall  # noqa: E402
from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, ModelRegistry  # noqa: E402
from agentsdk.tools import ApprovalPolicy  # noqa: E402
from agentsdk.workspace import DockerProvider, FakeProvider  # noqa: E402

LEASE = 5
PROJECT = "p-ex47"
IMAGE = "python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"
FAKE_IMAGE = "fake/workspace@sha256:" + "0" * 64
APPROVER = PrincipalContext(agent_principal="example-47", user_principal="approver")
TASK = "durable47: keep notes, have a helper look, then show them"
NOTE = "written before the stop"
# The parent's turns: a file written; then a read (an earlier batch), a spawn and a command, both of
# which wait for approval.
TURNS = [
    [("write_workspace_file", {"path": "notes.txt", "content": NOTE})],
    [("read_workspace_file", {"path": "notes.txt"}),
     (DELEGATE_TOOL, {"objective": "child47: answer ok", "files": []}),
     ("run_command", {"argv": ["cat", "notes.txt"]})],
]


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


class ScriptedModel:
    """The parent plays TURNS, then answers; its child answers at once."""

    async def send(self, request):
        task = next(m.content for m in request.messages if m.role is Role.USER)
        if not task.startswith("durable47"):
            return respond("ok")
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn < len(TURNS):
            return respond(calls=[ToolCall(id=f"t{turn}-{i}", name=name, arguments=args)
                                  for i, (name, args) in enumerate(TURNS[turn])])
        return respond("done")


async def _cat(cmd):
    if len(cmd.argv) != 2 or not cmd.files.exists(cmd.argv[1]):
        cmd.err(f"cat: {cmd.argv[1:]!r}: No such file or directory\n")
        return 1
    cmd.out(cmd.files.read(cmd.argv[1]).decode())
    return 0


def registry() -> ModelRegistry:
    pricing = ModelPricing(input=Decimal("0.0001"), output=Decimal("0.001"))
    return ModelRegistry([ModelEntry(provider="example", model_id="scripted", model_version="1",
                                     adapter_version="example/1",
                                     capabilities=ModelCapabilities(max_context_tokens=100_000, pricing=pricing))])


def agent(docker: bool, **changes):
    return general_agent(model="m:scripted", image=IMAGE if docker else FAKE_IMAGE,
                         budget=BudgetPolicy(run_ceiling_usd=Decimal("1")), registry=registry(), delegate=True,
                         delegate_approval=ApprovalPolicy.REQUIRE_APPROVAL,
                         run_command_approval=ApprovalPolicy.REQUIRE_APPROVAL, max_turns=8, **changes)


def provider(docker: bool):
    return DockerProvider() if docker else FakeProvider(commands={"cat": _cat})


def runner(dsn: str | None, chosen) -> Runner:
    return Runner({"m": ScriptedModel()}, model_registry=registry(), workspace_provider=chosen,
                  persistence=None if dsn is None else Persistence.postgres(dsn, create_schema=False),
                  lease_seconds=LEASE)


# --- the owner process ---------------------------------------------------------------------------

async def owner(tenant: str, docker: bool) -> int:
    """Starts the run, which pauses on its spawn and its command; prints its id; runs until killed."""
    general = agent(docker)
    held = runner(os.environ["DATABASE_URL"], provider(docker))
    handle = await held.start(general.spec, TASK, general.config(tenant_id=tenant, project_id=PROJECT))
    print(f"RUN {handle.run_id}", flush=True)
    await handle.result()
    return 0


# --- the store, read as the witness ----------------------------------------------------------------

def _store(dsn):
    import psycopg

    return psycopg.connect(dsn, autocommit=True)


def _rows(dsn, sql, *args):
    with _store(dsn) as conn:
        return conn.execute(sql, args).fetchall()


def _written(dsn, run_id):
    """What a run has written: a refused resume or a detached run adds to none of it."""
    return tuple(_rows(dsn, f"SELECT count(*) FROM {t} WHERE run_id = %s", run_id)[0][0]
                 for t in ("run_events", "messages", "interruptions", "workspace_commands")) + \
        tuple(_rows(dsn, "SELECT status, owner FROM runs WHERE run_id = %s", run_id)[0])


async def _pending(decider, tenant, run_id, count, *, timeout=30.0):
    deadline = time.monotonic() + timeout
    views = []
    while time.monotonic() < deadline:
        views = await decider.interruptions(tenant, PROJECT, run_id=run_id, pending_only=True)
        if len(views) >= count:
            return views
        await asyncio.sleep(0.1)
    return views


async def _lapsed(dsn, run_id):
    deadline = time.monotonic() + LEASE * 4
    while time.monotonic() < deadline:
        if _rows(dsn, "SELECT lease_expires_at < now() FROM runs WHERE run_id = %s", run_id)[0][0]:
            return True
        await asyncio.sleep(0.5)
    return False


async def _refused(resumer, run_id, spec, cfg):
    try:
        handle = await resumer.resume(run_id, spec, cfg)
    except RunNotResumable as exc:
        return exc.reason
    handle.cancel()
    return None


# --- the demonstration -----------------------------------------------------------------------------

async def postgres(dsn: str, docker: bool) -> list[tuple[str, bool | None, str | None]]:
    checks: list[tuple[str, bool | None, str | None]] = []
    tenant = f"SYN-ex47-{uuid.uuid4().hex[:8]}"
    Persistence.postgres(dsn, create_schema=True)
    general = agent(docker)
    cfg = general.config(tenant_id=tenant, project_id=PROJECT)
    shared = provider(docker)
    decider, runners = runner(dsn, shared), []
    child = subprocess.Popen([sys.executable, __file__, "--owner", tenant] + (["--docker"] if docker else []),
                             stdout=subprocess.PIPE, text=True, env=dict(os.environ))
    try:
        line = await asyncio.to_thread(child.stdout.readline)
        run_id = line.split()[1] if line.startswith("RUN ") else None
        if run_id is None:
            return [("the owner process started a run", None, f"it printed {line!r}")]

        # 1. the killed process's pauses, listed owner_live false and decided here
        views = await _pending(decider, tenant, run_id, 2)
        child.kill()
        await asyncio.to_thread(child.wait, 30)
        finished = _rows(dsn, "SELECT finished FROM paused_turns WHERE run_id = %s", run_id)
        try:
            dead = await _lapsed(dsn, run_id) and await _pending(decider, tenant, run_id, 2)
            tools = sorted(v.interruption.tool_name for v in dead or [])
            ok = bool(dead) and all(v.owner_live is False for v in dead) and tools == [DELEGATE_TOOL, "run_command"]
            if ok:
                for view in dead:
                    await decider.decide(tenant, PROJECT, view.interruption.interruption_id, approve=True,
                                         principal=APPROVER)
            checks.append((CHECKS[0], ok if len(views) == 2 and finished else None,
                           None if ok else f"paused {len(views)}, listed {tools}, row {bool(finished)}"))
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
            _raised(checks, CHECKS[0], exc)

        # 4. the refusals, before the resume that succeeds
        try:
            before = await asyncio.to_thread(_written, dsn, run_id)
            changed_spec = await _refused(decider, run_id, agent(docker, instructions="other").spec, cfg)
            changed_cfg = await _refused(decider, run_id, general.spec,
                                         general.config(tenant_id=tenant, project_id=PROJECT, max_turns=9))
            kid = runner(dsn, provider(docker))
            runners.append(kid)
            kid_handle = await kid.start(general.spec, TASK, general.config(tenant_id=tenant, project_id=PROJECT,
                                                                            parent_run_id=run_id))
            await _pending(kid, tenant, kid_handle.run_id, 2)
            live = await _refused(decider, kid_handle.run_id, general.spec, general.config(
                tenant_id=tenant, project_id=PROJECT, parent_run_id=run_id))
            reasons = [changed_spec, changed_cfg, live]
            ok = (changed_spec or "").startswith("mismatch") and (changed_cfg or "").startswith("mismatch") \
                and live == "child" and await asyncio.to_thread(_written, dsn, run_id) == before
            checks.append((CHECKS[3] + " (child and mismatches; live lease in check 5)", ok,
                           None if ok else f"reasons {reasons}"))
        except Exception as exc:  # noqa: BLE001
            _raised(checks, CHECKS[3], exc)

        # 2 and 3. the resume
        try:
            resumer = runner(dsn, provider(docker))
            runners.append(resumer)
            [(old_space,)] = _rows(dsn, "SELECT workspace_id::text FROM workspaces WHERE run_id = %s", run_id)
            result = await asyncio.wait_for((await resumer.resume(run_id, general.spec, cfg)).result(), 120)
            try:  # check 4's child, taken by the resume as an orphan and ended there: its Runner hears that
                await asyncio.wait_for(kid_handle.result(), 30)
            except Exception:  # noqa: BLE001 - RunLeaseLost, as a taken-over run's owner is told
                pass
            tool_messages = [r[0] for r in _rows(dsn, "SELECT tool_results FROM messages WHERE run_id = %s"
                                                 " AND role = 'tool' ORDER BY sequence_no", run_id)]
            turn = tool_messages[1] if len(tool_messages) > 1 else []
            reads = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ToolCalled'"
                          " AND payload->>'tool_call_id' = 't1-0'", run_id)[0][0]
            # Its own calls, before the stop and after: a resumed run reports its own usage, as one that
            # never stopped does; its child's spend is on the child's rows (DECISION-23552895).
            spent = _rows(dsn, "SELECT count(*) FROM run_events WHERE run_id = %s AND event_type = 'ModelCalled'",
                          run_id)[0][0]
            ok = (result.status is RunStatus.COMPLETED and len(turn) == 3 and NOTE in turn[0]["content"]
                  and reads == 1 and result.usage.total_tokens == 6 * spent and spent == 3)
            checks.append((CHECKS[1], ok if finished else None,
                           None if ok else f"{result.status}, read ran {reads}, {result.usage.total_tokens} tokens"
                                           f" for {spent} calls"))
            command = turn[2] if len(turn) == 3 else {}
            if docker:
                ended = {r[0] for r in _rows(dsn, "SELECT payload->>'workspace_id' FROM run_events WHERE run_id = %s"
                                             " AND event_type = 'WorkspaceCommandEnded'", run_id)}
                ok = command.get("is_error") is False and NOTE in command.get("content", "") and ended == {old_space}
                label = CHECKS[2] + " (Docker: reattached with its file)"
            else:
                told = [r[0] for r in _rows(dsn, "SELECT content FROM messages WHERE run_id = %s AND role = 'user'",
                                            run_id)]
                ok = ("WorkspaceLost" in str(command.get("provenance")) and WORKSPACE_LOST in told)
                label = CHECKS[2] + " (FakeProvider: lost, the model told)"
            checks.append((label, ok, None if ok else f"command result {command}"))
        except Exception as exc:  # noqa: BLE001
            _raised(checks, CHECKS[1], exc)

        # 5. aclose() detaches a paused run
        try:
            closing = runner(dsn, shared)
            handle = await closing.start(general.spec, TASK, cfg)
            paused = await _pending(decider, tenant, handle.run_id, 2)
            [(space,)] = _rows(dsn, "SELECT workspace_id::text FROM workspaces WHERE run_id = %s", handle.run_id)
            before = await asyncio.to_thread(_written, dsn, handle.run_id)
            await closing.aclose()
            try:
                await asyncio.wait_for(handle.result(), 30)
                detached = False
            except RunDetached:
                detached = True
            kept = bool(await shared.list_owned({"agentsdk.workspace": space}))
            unwritten = await asyncio.to_thread(_written, dsn, handle.run_id) == before
            live = await _refused(decider, handle.run_id, general.spec, cfg)
            resumable = await _lapsed(dsn, handle.run_id)
            later = runner(dsn, shared)
            runners.append(later)
            again = await later.resume(handle.run_id, general.spec, cfg)
            for view in paused:
                await later.decide(tenant, PROJECT, view.interruption.interruption_id, approve=True,
                                   principal=APPROVER)
            done = (await asyncio.wait_for(again.result(), 120)).status is RunStatus.COMPLETED
            ok = detached and unwritten and kept and live == "live lease" and resumable and done
            checks.append((CHECKS[4], ok if len(paused) == 2 else None,
                           None if ok else f"detached {detached}, unwritten {unwritten}, kept {kept}, "
                                           f"refused {live}, completed {done}"))
            checks.append((CHECKS[3] + " (live lease)", live == "live lease", f"refused {live}"))
        except Exception as exc:  # noqa: BLE001
            _raised(checks, CHECKS[4], exc)

        # 6. a cancelled Runner.run caller still ends its paused run cancelled
        try:
            caller = runner(dsn, shared)
            runners.append(caller)
            running = asyncio.ensure_future(caller.run(general.spec, TASK, cfg))
            deadline, cancelled_id = time.monotonic() + 30, None
            while time.monotonic() < deadline and cancelled_id is None:
                cancelled_id = next((r for r, live in list(caller._live.items()) if live[1].paused), None)
                await asyncio.sleep(0.1)
            running.cancel()
            try:
                await running
            except (asyncio.CancelledError, RunDetached):
                pass
            status = cancelled_id and _rows(dsn, "SELECT status FROM runs WHERE run_id = %s", cancelled_id)[0][0]
            checks.append((CHECKS[5], status == "cancelled" if cancelled_id else None, f"status {status}"))
        except Exception as exc:  # noqa: BLE001
            _raised(checks, CHECKS[5], exc)
    finally:
        if child.poll() is None:
            child.kill()
        for each in (*runners, decider):
            try:
                await each.aclose()
            except Exception:  # noqa: BLE001 - closing what is left
                pass
        _remove(dsn, tenant)
    return checks


CHECKS = ("a killed process's spawn and run_command pauses are listed owner_live false and decided here",
          "the resumed run completes, its earlier batch kept in position and run once, its usage continuous",
          "its workspace on resume",
          "a resume with a changed spec, a changed configuration, a child or a live lease is refused",
          "aclose() detaches a paused run: RunDetached, nothing written, its workspace kept, resumable later",
          "a paused run whose Runner.run caller is cancelled ends cancelled")


def _raised(checks, label, exc) -> None:
    """A check whose step raised: its FAIL names the exception's type only (it may carry a DSN)."""
    checks.append((label, False, f"raised {type(exc).__name__}"))


def _remove(dsn, tenant):
    """Every row of this demonstration's own tenancy, by its name."""
    with _store(dsn) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = %s", (tenant,))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        conn.execute("DELETE FROM workspace_snapshots WHERE tenant_id = %s", (tenant,))
        for table in ("interruptions", "standing_decisions", "workspace_commands", "workspaces", "paused_turns",
                      "plan_node_states", "plan_versions", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS"
                           " (SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


async def offline() -> list[tuple[str, bool | None, str | None]]:
    """In memory a pause is bound to its process: resume is refused, naming the in-memory store."""
    general = agent(False)
    held = runner(None, provider(False))
    label = "in memory, Runner.resume is refused RunNotResumable('in-memory store')"
    try:
        handle = await held.start(general.spec, TASK, general.config(tenant_id="SYN-ex47-offline",
                                                                     project_id=PROJECT))
        paused = await _pending(held, "SYN-ex47-offline", handle.run_id, 2, timeout=15)
        reason = await _refused(held, handle.run_id, general.spec, general.config(tenant_id="SYN-ex47-offline",
                                                                                  project_id=PROJECT))
        handle.cancel()
        await handle.result()
        return [(label, reason == "in-memory store" if len(paused) == 2 else None, f"refused {reason}")]
    except Exception as exc:  # noqa: BLE001
        checks: list = []
        _raised(checks, label, exc)
        return checks
    finally:
        await held.aclose()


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
    mode.add_argument("--offline", action="store_true", help="in memory: the refusal that stays")
    mode.add_argument("--owner", metavar="TENANT", help=argparse.SUPPRESS)
    parser.add_argument("--docker", action="store_true", help="with --postgres: workspaces on Docker")
    args = parser.parse_args()
    if args.owner:
        return asyncio.run(owner(args.owner, args.docker))
    if args.offline:
        failed = report(asyncio.run(offline()))
        print("[SKIP] durable pauses and resume need Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] --postgres needs DATABASE_URL")
        return 1
    os.environ["DATABASE_URL"] = dsn
    return 1 if report(asyncio.run(postgres(dsn, args.docker))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
