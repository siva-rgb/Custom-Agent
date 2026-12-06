"""46 - Run leases: a run's owner and the Runner that decides its pause need not be the same.

On PostgreSQL each run carries an owner and a lease its Runner renews (FR-191). Any Runner in the
run's tenancy decides a pending approval of a top-level run that is still running, and the run's
own Runner, if alive, continues within five seconds (FR-192). A run whose owner is replaced stops
its work and writes nothing more. Each check names its subject with a store witness and fails when
the subject never happened (KNOWLEDGE-1afcf6b2):

  1. another Runner decides a live owner's pause, which it lists with owner_live true, and the
     owner's call runs within 5 s of the decision;
  2. a pause whose owning process died is listed with owner_live false once its lease lapses, and
     is still decided, its run left running for a resume (Phase 6, M57);
  3. a run whose owner the example replaces in the store stops with RunLeaseLost, and none of its
     events or messages lands after;
  4. the other tenancy lists none of these interruptions and decides none of them.

Run it
  python scripts/46_leases.py --postgres   # PostgreSQL (DATABASE_URL); a scripted model, no gateway
  python scripts/46_leases.py --offline    # in memory: the refusals that stay, then stops

The owner of checks 1 and 2 is a second process this script starts and kills.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentsdk import AgentSpec, Persistence, RunConfig, RunStatus, Runner  # noqa: E402
from agentsdk.errors import RunLeaseLost  # noqa: E402
from agentsdk.identity import PrincipalContext  # noqa: E402
from agentsdk.interruptions import UnknownInterruption  # noqa: E402
from agentsdk.model import ModelResponse, StopReason, Usage  # noqa: E402
from agentsdk.primitives import Message, Role, ToolCall  # noqa: E402
from agentsdk.tools import ApprovalPolicy, Tool, ToolSpec  # noqa: E402

LEASE = 5
APPROVER = PrincipalContext(agent_principal="example-46", user_principal="approver")
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}
AGENT = AgentSpec(id="leases46", instructions="act", preferred_model="m:scripted", tool_profile=("ask", "hold"))


class Script:
    """Turn i makes the calls `turns[i]`; then answers."""

    def __init__(self, *turns):
        self.turns = list(turns)

    async def send(self, request):
        turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
        if turn < len(self.turns):
            calls = [ToolCall(id=cid, name=name, arguments={}) for name, cid in self.turns[turn]]
            return ModelResponse(message=Message(role=Role.ASSISTANT, content="", tool_calls=tuple(calls)),
                                 stop_reason=StopReason.TOOL_CALLS, usage=Usage(5, 1, 6))
        return ModelResponse(message=Message(role=Role.ASSISTANT, content="done"), stop_reason=StopReason.END_TURN,
                             usage=Usage(5, 1, 6))


def asking():
    return Tool(spec=ToolSpec(name="ask", description="needs approval", input_schema=SCHEMA,
                              approval_policy=ApprovalPolicy.REQUIRE_APPROVAL), fn=lambda **_: "asked and ran")


def config(tenant, **fields):
    return RunConfig(tenant_id=tenant, project_id="p-ex46", max_turns=6, **fields)


# --- the owner process ---------------------------------------------------------------------------

async def owner(tenant: str) -> int:
    """Starts a run that pauses on approval twice; prints its id; runs until killed or done."""
    runner = Runner({"m": Script([("ask", "c1")], [("ask", "c2")])}, tools=[asking()], lease_seconds=LEASE,
                    persistence=Persistence.postgres(os.environ["DATABASE_URL"], create_schema=False))
    handle = await runner.start(AGENT, "go", config(tenant))
    print(f"RUN {handle.run_id}", flush=True)
    await handle.result()
    return 0


# --- the demonstration ---------------------------------------------------------------------------

def _store(dsn):
    import psycopg

    return psycopg.connect(dsn, autocommit=True)


def _counts(dsn, run_id):
    with _store(dsn) as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {t} WHERE run_id = %s", (run_id,)).fetchone()[0]
                     for t in ("run_events", "messages"))


def _ran(dsn, run_id):
    """Whether the run's approved call ran: its result, "asked and ran", is in the run's messages."""
    with _store(dsn) as conn:
        return conn.execute("SELECT count(*) FROM messages WHERE run_id = %s AND (content LIKE %s"
                            " OR tool_results::text LIKE %s)", (run_id, "%asked and ran%", "%asked and ran%")
                            ).fetchone()[0] > 0


async def _pending(runner, tenant, run_id, *, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        views = await runner.interruptions(tenant, "p-ex46", run_id=run_id, pending_only=True)
        if views:
            return views[0]
        await asyncio.sleep(0.1)
    return None


async def postgres(dsn: str) -> list[tuple[str, bool | None, str | None]]:
    checks: list[tuple[str, bool | None, str | None]] = []
    tenant, other = f"SYN-ex46-{uuid.uuid4().hex[:8]}", f"SYN-ex46-{uuid.uuid4().hex[:8]}-other"
    persistence = Persistence.postgres(dsn, create_schema=True)
    decider = Runner({"m": Script()}, persistence=persistence, lease_seconds=LEASE)
    env = dict(os.environ)
    child = subprocess.Popen([sys.executable, __file__, "--owner", tenant], stdout=subprocess.PIPE, text=True,
                             env=env)
    runs: list[str] = []
    holder = None
    try:
        line =await asyncio.to_thread(child.stdout.readline)
        run_id = line.split()[1] if line.startswith("RUN ") else None
        if run_id is None:
            return [("the owner process started a run", None, f"it printed {line!r}")]
        runs.append(run_id)

        # Each check fails, never aborts: a step that raises records its FAIL, and the others still
        # run (M55 round 2 F-A).
        # 1. a live owner's pause, decided here
        second = None
        try:
            first = await _pending(decider, tenant, run_id)
            subject = first is not None and first.owner_live is True and first.waiting is False
            if subject:
                decided_at = time.monotonic()
                await decider.decide(tenant, "p-ex46", first.interruption.interruption_id, approve=True,
                                     principal=APPROVER)
                # The witness: the approved call's result in the store, which a reject never writes,
                # timed to its arrival. Not to the run's next pause: that adds a model turn, and
                # once took 5.5 s in the full suite while the call ran in time (M72).
                ran = False
                while not ran and time.monotonic() - decided_at < 15:
                    ran = await asyncio.to_thread(_ran, dsn, run_id)
                    if not ran:
                        await asyncio.sleep(0.1)
                took = time.monotonic() - decided_at
                second = await _pending(decider, tenant, run_id, timeout=15)
                checks.append((CHECKS[0], ran and took < 5,
                               None if ran and took < 5 else f"its call's result after {took:.1f} s, ran {ran}"))
            else:
                checks.append((CHECKS[0], None, f"no pause listed with a live owner: {first}"))
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
            second = _raised(checks, CHECKS[0], exc)

        # 2. the owner dies; its pause outlives it
        try:
            child.kill()
            await asyncio.to_thread(child.wait, 30)
            if second is None:
                checks.append((CHECKS[1], None, "the owner never paused a second time"))
            else:
                deadline, seen = time.monotonic() + LEASE * 3, None
                while time.monotonic() < deadline:
                    seen = await _pending(decider, tenant, run_id, timeout=1)
                    if seen is not None and seen.owner_live is False:
                        break
                    await asyncio.sleep(0.5)
                ok = seen is not None and seen.owner_live is False
                if ok:
                    decision = await decider.decide(tenant, "p-ex46", seen.interruption.interruption_id,
                                                    approve=True, principal=APPROVER)
                    with _store(dsn) as conn:
                        status = conn.execute("SELECT status FROM runs WHERE run_id = %s",
                                              (run_id,)).fetchone()[0]
                    ok = decision.decision == "approve" and status == "running"
                checks.append((CHECKS[1], ok, None if ok else f"listed {seen}"))
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
            _raised(checks, CHECKS[1], exc)

        # 3. a run whose owner is replaced stops and writes nothing after
        try:
            release = asyncio.Event()
            entered = asyncio.Event()

            async def hold(**_):
                entered.set()
                await release.wait()
                return "held"

            holder = Runner({"m": Script([("hold", "h1")])}, persistence=persistence, lease_seconds=LEASE,
                            tools=[Tool(spec=ToolSpec(name="hold", description="waits", input_schema=SCHEMA),
                                        fn=hold)])
            handle = await holder.start(AGENT, "go", config(tenant))
            runs.append(handle.run_id)
            await asyncio.wait_for(entered.wait(), 15)
            with _store(dsn) as conn:
                conn.execute("UPDATE runs SET owner = 'example-46-took-it' WHERE run_id = %s", (handle.run_id,))
            before = await asyncio.to_thread(_counts, dsn, handle.run_id)
            release.set()
            try:
                await asyncio.wait_for(handle.result(), 20)
                stopped = False
            except RunLeaseLost:
                stopped = True
            await asyncio.sleep(0.5)
            after = await asyncio.to_thread(_counts, dsn, handle.run_id)
            checks.append((CHECKS[2], stopped and before == after, None if stopped and before == after
                           else f"stopped {stopped}, events and messages {before} then {after}"))
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
            _raised(checks, CHECKS[2], exc)

        # 4. the other tenancy
        try:
            listed = await decider.interruptions(other, "p-ex46", run_id=run_id, pending_only=False)
            own = await decider.interruptions(tenant, "p-ex46", run_id=run_id, pending_only=False)
            try:
                await decider.decide(other, "p-ex46", own[0].interruption.interruption_id, approve=True,
                                     principal=APPROVER) if own else None
                refused = False
            except LookupError:  # the refusal; any other answer is the check's FAIL below
                refused = True
            checks.append((CHECKS[3], (listed == [] and refused) if own else None,
                           None if own and listed == [] and refused else f"listed {len(listed)}, refused {refused}"))
        except Exception as exc:  # noqa: BLE001 - a failed check, never a crash
            _raised(checks, CHECKS[3], exc)
    finally:
        if child.poll() is None:
            child.kill()
        for runner in (holder, decider):
            if runner is not None:
                await runner.aclose()
        _remove(dsn, [tenant, other])
    return checks


CHECKS = ("another Runner decided a live owner's pause, and the owner ran its call within 5 s",
          "a dead owner's pause is listed owner_live false once its lease lapses, and is decided",
          "a run whose owner was replaced stopped with RunLeaseLost and wrote nothing after",
          "the other tenancy listed none of these interruptions and decided none")


def _raised(checks, label, exc) -> None:
    """A check whose step raised: its FAIL names the exception's type only (it may carry a DSN)."""
    checks.append((label, False, f"raised {type(exc).__name__}"))


def _remove(dsn, tenants):
    """Every row of this demonstration's own tenancies, by their names."""
    with _store(dsn) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id = ANY(%s)", (tenants,))]
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("interruptions", "standing_decisions", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (ids,))


async def offline() -> list[tuple[str, bool | None, str | None]]:
    """In memory nothing is leased, and what FR-192 leaves alone stays: another Runner's store
    does not hold this run's interruption, and a run that ended has none waiting."""
    tenant = "SYN-ex46-offline"
    runner = Runner({"m": Script([("ask", "c1")])}, tools=[asking()])
    other = Runner({"m": Script()})
    handle = await runner.start(AGENT, "go", config(tenant, approval_timeout=30))
    view = await _pending(runner, tenant, handle.run_id, timeout=10)
    checks = []
    label = "in memory, another Runner neither sees nor decides this Runner's pause"
    try:
        try:
            await other.decide(tenant, "p-ex46", view.interruption.interruption_id, approve=True,
                               principal=APPROVER)
            unseen = False
        except UnknownInterruption:  # the refusal; any other answer is the check's FAIL below
            unseen = True
        checks.append((label, unseen and view.owner_live is False, None if unseen else "it decided"))
    except Exception as exc:  # noqa: BLE001 - a failed check, never a crash (M55 round 2 F-A)
        _raised(checks, label, exc)
    # In memory nothing is leased: no renewer runs while this run is paused.
    import threading

    renewers = [t.name for t in threading.enumerate() if t.name.startswith("agentsdk-lease")]
    checks.append(("in memory, a paused run takes no lease: no renewer runs", view is not None and not renewers,
                   None if not renewers else f"renewers running: {renewers}"))
    handle.cancel()
    await handle.result()
    return checks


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
    mode.add_argument("--offline", action="store_true", help="in memory: the refusals that stay")
    mode.add_argument("--owner", metavar="TENANT", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.owner:
        return asyncio.run(owner(args.owner))
    if args.offline:
        failed = report(asyncio.run(offline()))
        print("[SKIP] leases, deciding across Runners and takeover needs Postgres: run with --postgres")
        return 1 if failed else 0
    from dotenv import load_dotenv

    from agentsdk.config import normalise_database_url

    load_dotenv()
    dsn = normalise_database_url(os.environ.get("DATABASE_URL"))
    if not dsn:
        print("[FAIL] --postgres needs DATABASE_URL")
        return 1
    os.environ["DATABASE_URL"] = dsn
    return 1 if report(asyncio.run(postgres(dsn))) else 0


if __name__ == "__main__":
    raise SystemExit(main())
