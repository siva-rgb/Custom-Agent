"""M73 gate: egress on a VM (FR-230 to FR-233, AC-130).

A VM workspace whose spec names `egress` runs FR-161's proxy inside its own VM, as a unit of its
own listening on the VM's loopback, and each of its commands reaches only that proxy: the unit's IP
filter keeps it to loopback, and the VM's nftables table to the proxy's port. Offline, a recorded
stand-in for VBoxManage and ssh pins the argument lists and the rules exactly, the proxy's start,
its death, its stop and its restart; the proxy program's `listen` setting is run for real.

Tests marked `vm` run against VirtualBox and the template: example 38 on both stores, every way out
failing against its control, and a proxy killed mid-run recorded and refusing the next command.
They fail, never skip, without a template. What they write is removed by their own tenancies.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

from agentsdk import AgentSpec, Message, Persistence, Role, RunConfig, Runner
from agentsdk.config import normalise_database_url
from agentsdk.errors import WorkspaceUnavailable
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import ToolCall
from agentsdk.tools import ApprovalPolicy
from agentsdk.workspace import WorkspaceSpec, egress
from agentsdk.workspace import virtualbox as vb
from agentsdk.workspace.docker import _Kept
from tests.test_vm_provider import DIGEST, Stand, provider_with, spec

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
PREFIX = "SYN-m73-"
PROJECT = "p-m73"
STORES = ["memory", "postgres"]
ALLOW = ("example.com:443",)
LISTENING = (json.dumps({"kind": "listening", "address": "127.0.0.1", "port": egress.PORT, "python": [3, 12],
                         "at": "now"}) + "\n").encode()


def _example(name: str):
    module_spec = importlib.util.spec_from_file_location(name.removesuffix(".py").replace("-", "_"),
                                                         REPO / "scripts" / name)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


EX38 = _example("38_egress.py")


def tenancy() -> str:
    return f"{PREFIX}{uuid.uuid4().hex[:10]}"


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if not DSN:
        return
    with psycopg.connect(DSN, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id LIKE %s", (PREFIX + "%",))]
        for table in ("workspace_connections", "workspace_commands", "workspaces"):
            conn.execute(f"DELETE FROM {table} WHERE tenant_id LIKE %s", (PREFIX + "%",))
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        for table in ("interruptions", "standing_decisions"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))
        for table in ("plan_node_states", "plan_versions", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


# =================================================================================================
# The argument lists and the rules (P6-D60, P6-D61)
# =================================================================================================


def test_an_egress_commands_unit_trades_its_private_network_for_loopback_and_nothing_else():
    plain, reaching = vb.unit_properties(spec(), 10.0), vb.unit_properties(spec(egress=ALLOW), 10.0)
    at = plain.index("PrivateNetwork=yes")
    assert reaching == plain[:at] + ["IPAddressDeny=any", "IPAddressAllow=127.0.0.1"] + plain[at + 1:]


def test_the_proxy_unit_and_the_vms_rules_are_exactly_p6_d60_and_p6_d61():
    assert vb.PROXY_PROPERTIES == (
        "DynamicUser=yes", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateDevices=yes",
        "PrivateTmp=yes", "MemoryMax=67108864", "MemorySwapMax=0", "TasksMax=32", "CPUQuota=50%")
    assert vb.NFT_RULES == (
        "table inet agentsdk {\n"
        "  chain out {\n"
        "    type filter hook output priority 0; policy accept;\n"
        "    meta skuid 1500 ip daddr 127.0.0.1 tcp dport 3128 accept\n"
        "    meta skuid 1500 drop\n"
        "  }\n"
        "}\n")
    stop, reset, run = vb.proxy_script(spec(egress=ALLOW), 77).split("; ")
    assert (stop, reset) == ("systemctl stop agentsdk-proxy.service 2>/dev/null",
                             "systemctl reset-failed agentsdk-proxy.service 2>/dev/null")
    words = shlex.split(run)
    props = [a for p in vb.PROXY_PROPERTIES for a in ("-p", p)]
    assert words[:-1] == ["exec", "systemd-run", "--quiet", "--wait", "--pipe", "--unit=agentsdk-proxy.service",
                          *props, "--", "python3", "/run/agentsdk-proxy/proxy.py"]
    assert json.loads(words[-1]) == {"allow": list(ALLOW), "port": 3128, "listen": "127.0.0.1",
                                     "max_connections": 77}
    setup = vb.egress_setup_script()
    assert setup.startswith("{ nft delete table inet agentsdk 2>/dev/null; true; } && printf %s ")
    assert shlex.quote(vb.NFT_RULES) in setup and "| nft -f - && " in setup
    # The program comes over stdin, never the command line (M73's study: Windows mangles its quotes).
    assert setup.endswith("cat > /run/agentsdk-proxy/proxy.py.new && chmod 0644 /run/agentsdk-proxy/proxy.py.new"
                          " && mv -f /run/agentsdk-proxy/proxy.py.new /run/agentsdk-proxy/proxy.py")
    assert "import" not in setup


# =================================================================================================
# The proxy's life, against a stand-in session (FR-230, FR-232, P6-D62)
# =================================================================================================


class Session:
    """The SSH session a proxy runs under, as the provider sees it: what it prints is fed here."""

    def __init__(self, *lines: bytes) -> None:
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stderr.feed_eof()
        for line in lines:
            self.stdout.feed_data(line)
        self.returncode = None

    def end(self) -> None:
        if self.returncode is None:
            self.stdout.feed_eof()
            self.returncode = 0

    def kill(self) -> None:
        self.end()

    async def wait(self) -> int | None:
        return self.returncode


def digest_stand(*rules) -> Stand:
    return Stand([(["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b"")), *rules])


def with_sessions(provider, *sessions: Session) -> list[list[str]]:
    """The provider's proxy sessions are `sessions`, in turn; their argument lists are returned. A
    `systemctl stop` of the proxy's unit ends them, as it ends the real one's session."""
    spawned, queue = [], list(sessions)
    answer = provider._call

    async def spawn(args):
        spawned.append(list(args))
        return queue.pop(0)

    async def call(args, **kwargs):
        answered = await answer(args, **kwargs)
        if f"systemctl stop {vb.PROXY_UNIT}" in args[-1]:
            for session in sessions:
                session.end()
        return answered

    provider._spawn, provider._call = spawn, call
    return spawned


def named(stand: Stand, words: str) -> list[int]:
    return [i for i, call in enumerate(stand.calls) if words in call[-1]]


async def test_an_egress_workspace_writes_its_rules_and_program_then_runs_its_proxy(tmp_path):
    stand = digest_stand()
    provider = provider_with(stand, tmp_path)
    spawned = with_sessions(provider, Session(LISTENING))
    handle = await provider.create(spec(egress=ALLOW), {"agentsdk.workspace": "w-e"})
    [setup] = named(stand, "nft -f -")
    assert stand.calls[setup][-1] == vb.egress_setup_script()
    assert stand.stdins[setup] == egress.SOURCE.encode("utf-8")
    assert [args[-1] for args in spawned] == [vb.proxy_script(handle.spec, egress.MAX_CONNECTIONS)]
    assert provider._spaces["w-e"].proxy is not None and provider._spaces["w-e"].reader is not None
    await provider._stop_proxy(provider._spaces["w-e"])


async def test_without_egress_no_rule_program_or_proxy_is_made(tmp_path):
    stand = digest_stand()
    provider = provider_with(stand, tmp_path)
    spawned = with_sessions(provider)
    await provider.create(spec(), {"agentsdk.workspace": "w-plain"})
    assert spawned == [] and named(stand, "nft") == [] and provider._spaces["w-plain"].proxy is None


async def test_a_proxy_that_never_listens_fails_the_workspace_and_removes_its_vm(tmp_path):
    stand = digest_stand()
    provider = provider_with(stand, tmp_path)
    session = Session()
    session.end()  # it printed nothing: python3 missing, or the program failing
    with_sessions(provider, session)
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.create(spec(egress=ALLOW), {"agentsdk.workspace": "w-dead"})
    assert "egress proxy" in str(raised.value)
    assert stand.named("unregistervm") == [["VBoxManage.exe", "unregistervm", "agentsdk-ws-w-dead", "--delete"]]
    assert provider._spaces == {}


async def test_a_session_that_ends_unasked_is_the_proxys_death_and_its_unit_is_stopped(tmp_path):
    stand = digest_stand()
    provider = provider_with(stand, tmp_path)
    session = Session(LISTENING)
    with_sessions(provider, session)
    handle = await provider.create(spec(egress=ALLOW), {"agentsdk.workspace": "w-dies"})
    reports: list[dict] = []
    provider.watch_egress(handle, reports.append)
    session.end()
    await asyncio.wait_for(provider._spaces["w-dies"].reader, 5)
    assert [r["kind"] for r in reports] == ["ended"]
    assert named(stand, f"systemctl stop {vb.PROXY_UNIT}") != [], "a unit that outlived its session still runs"


async def test_a_stop_reads_every_report_to_the_sessions_end_before_the_vm_goes(tmp_path):
    session = Session(LISTENING)
    end = {"kind": "end", "id": "c1", "bytes_out": 7, "bytes_in": 9, "at": "now"}

    def stopped():
        session.stdout.feed_data((json.dumps(end) + "\n").encode())  # each open tunnel reports its bytes
        session.end()
        return 0, b"", b""

    stand = digest_stand(([f"systemctl stop {vb.PROXY_UNIT}"], stopped))
    provider = provider_with(stand, tmp_path)
    with_sessions(provider, session)
    handle = await provider.create(spec(egress=ALLOW), {"agentsdk.workspace": "w-stop"})
    reports: list[dict] = []
    provider.watch_egress(handle, reports.append)
    await provider.remove(handle)
    assert reports == [end], "a stop is no death, and the tunnel's bytes were read"
    [stop] = named(stand, f"systemctl stop {vb.PROXY_UNIT}")
    assert stop < max(i for i, call in enumerate(stand.calls) if "unregistervm" in call)


class Running:
    """A running command as `space.running` holds it: only its kill event is read here."""

    def __init__(self) -> None:
        self.kill = asyncio.Event()


@pytest.mark.parametrize("how", ["remove", "stop_egress"])
async def test_the_proxy_is_asked_to_stop_before_any_command_is_killed(tmp_path, how):
    """A command killed first ends its connection before the stop, and an undecided one then
    reads as malformed, not stopped (M73, found as a flake of the M44 Docker test)."""
    session, command, at_stop = Session(LISTENING), Running(), []

    def stopped():
        at_stop.append(command.kill.is_set())
        session.end()
        return 0, b"", b""

    stand = digest_stand(([f"systemctl stop {vb.PROXY_UNIT}"], stopped))
    provider = provider_with(stand, tmp_path)
    with_sessions(provider, session)
    handle = await provider.create(spec(egress=ALLOW), {"agentsdk.workspace": "w-order"})
    provider._spaces["w-order"].running["c1"] = command
    await getattr(provider, how)(handle)
    assert at_stop == [False], "a command was killed before its proxy was asked to stop"
    assert command.kill.is_set(), "a command outlived its workspace's stop"


async def test_each_command_gets_its_own_token_through_its_env_file_only_while_it_runs(tmp_path):
    stand = digest_stand()
    provider = provider_with(stand, tmp_path)
    with_sessions(provider, Session(LISTENING))
    handle = await provider.create(spec(egress=ALLOW, env={"A": "1"}), {"agentsdk.workspace": "w-tok"})
    seen = []

    async def contained(space, command, args, nonce, *, stdin, timeout, keep):
        seen.append((args[-1], stdin, dict(space.tokens)))
        return vb._Ended(0, _Kept(keep), _Kept(keep), None, 0.0)

    provider._contained = contained
    for command_id in ("c1", "c2"):
        await provider.run(handle, ["true"], timeout=5, command_id=command_id)
    (script1, stdin1, tokens1), (_, stdin2, tokens2) = seen
    [(token1, id1)], [(token2, id2)] = tokens1.items(), tokens2.items()
    assert (id1, id2) == ("c1", "c2") and token1 != token2
    url = f"http://{egress.USER}:{token1}@127.0.0.1:{egress.PORT}"
    assert stdin1 == vb.env_file({"A": "1", "HTTPS_PROXY": url, "https_proxy": url})
    assert token1 not in script1, "a token on the command line"
    assert "-p IPAddressDeny=any" in script1 and "PrivateNetwork" not in script1
    assert provider._spaces["w-tok"].tokens == {}, "a token outlived its command"
    await provider._stop_proxy(provider._spaces["w-tok"])


async def test_start_egress_adopts_a_running_vm_and_starts_its_proxy_a_left_unit_stopped_first(tmp_path):
    info = 'VMState="running"\r\nForwarding(0)="ssh,tcp,127.0.0.1,40123,,22"\r\n'
    stand = Stand([(["showvminfo"], (0, info.encode(), b""))])
    provider = provider_with(stand, tmp_path)
    spawned = with_sessions(provider, Session(LISTENING))
    handle = vb.WorkspaceHandle("w-back", spec(egress=ALLOW))
    await provider.start_egress(handle)
    [script] = [args[-1] for args in spawned]
    assert script.startswith(f"systemctl stop {vb.PROXY_UNIT} 2>/dev/null; ")
    assert "40123" in spawned[0] and provider._spaces["w-back"].proxy is not None
    await provider.stop_egress(handle)
    assert "w-back" not in provider._spaces


async def test_start_egress_whose_proxy_never_listens_adopts_nothing(tmp_path):
    info = 'VMState="running"\r\nForwarding(0)="ssh,tcp,127.0.0.1,40124,,22"\r\n'
    provider = provider_with(Stand([(["showvminfo"], (0, info.encode(), b""))]), tmp_path)
    session = Session()
    session.end()
    with_sessions(provider, session)
    with pytest.raises(WorkspaceUnavailable):
        await provider.start_egress(vb.WorkspaceHandle("w-none", spec(egress=ALLOW)))
    assert provider._spaces == {}


# =================================================================================================
# FR-161's program: its `listen` setting, run for real
# =================================================================================================


@pytest.mark.parametrize("listen, address", [("127.0.0.1", "127.0.0.1"), (None, "0.0.0.0")])
def test_the_proxy_program_listens_where_listen_says_and_as_before_without_it(listen, address):
    config = {"allow": list(ALLOW), "port": 0, **({"listen": listen} if listen else {})}
    proxy = subprocess.Popen([sys.executable, "-c", egress.SOURCE, json.dumps(config)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        first = json.loads(proxy.stdout.readline())
    finally:
        proxy.kill()
        proxy.communicate(timeout=30)
    assert (first["kind"], first["address"]) == ("listening", address)


# =================================================================================================
# Live, on VirtualBox (marked `vm`)
# =================================================================================================


def _vms() -> set[str]:
    out = subprocess.run([vb._vboxmanage(), "list", "vms"], capture_output=True, text=True, timeout=120).stdout
    return {line.split('"')[1] for line in out.splitlines() if line.count('"') >= 2}


@pytest.fixture
def vbox():
    """A template, or the test fails; every clone the test made is gone after it, or it fails."""
    if (why := EX38.VM.ready()) is not None:
        pytest.fail(why)
    before = _vms()
    yield
    EX38.provider("fake")  # the module's image, host and scan back to Docker's
    left = sorted(name for name in _vms() - before if name.startswith(vb.PREFIX))
    for name in left:
        subprocess.run([vb._vboxmanage(), "controlvm", name, "poweroff"], capture_output=True, timeout=120)
        subprocess.run([vb._vboxmanage(), "unregistervm", name, "--delete"], capture_output=True, timeout=120)
    assert left == [], f"left behind: {left}"


@pytest.mark.vm
@pytest.mark.parametrize("store", STORES)
async def test_on_virtualbox_example_38_holds_every_check(vbox, store):
    checks = {label: (passed, why) for label, passed, why in
              await EX38.offline(store, "virtualbox", tenant=tenancy(), project=PROJECT, quiet=True)}
    assert {label: why for label, (passed, why) in checks.items() if passed is not True} == {}
    vm_checks = [label for label in checks if "VM" in label or "10.0.2.2" in label]
    assert len(vm_checks) == 3, list(checks)  # the ways out, the scan, the SSH server (FR-233)
    assert not [label for label in checks if "neighbour" in label], list(checks)


def respond(content="", calls=()):
    return ModelResponse(message=Message(role=Role.ASSISTANT, content=content, tool_calls=tuple(calls)),
                         stop_reason=StopReason.TOOL_CALLS if calls else StopReason.END_TURN, usage=Usage(5, 1, 6))


FETCH = ["python3", "-c", "import urllib.request; print(urllib.request.urlopen('https://example.com/', "
                          "timeout=30).status)"]


@pytest.mark.vm
async def test_on_virtualbox_a_proxy_killed_mid_run_is_recorded_and_refuses_the_next_command(vbox):
    """FR-230, P6-D62: its session ended unasked -- here killed between two turns -- is the proxy's
    death: `proxy_ended` recorded, and the next command refused."""
    tenant = tenancy()
    provider = EX38.provider("virtualbox")

    class KillsBetween:
        async def send(self, request):
            turn = sum(1 for m in request.messages if m.role is Role.ASSISTANT)
            if turn == 1:
                for space in list(provider._spaces.values()):
                    space.proxy.kill()
                    await asyncio.wait_for(asyncio.shield(space.reader), 60)
            if turn < 2:
                return respond(calls=[ToolCall(id=f"t{turn}", name="run_command", arguments={"argv": FETCH})])
            return respond("done")

    runner = Runner({"m": KillsBetween()}, workspace_provider=provider)
    agent = AgentSpec(id="d", instructions="x", preferred_model="m:x", tool_profile=("run_command",),
                      workspace=WorkspaceSpec(image=EX38.IMAGE, run_command_approval=ApprovalPolicy.AUTO,
                                              egress=ALLOW))
    result = await runner.run(agent, "go", RunConfig(tenant_id=tenant, project_id=PROJECT, max_turns=4))
    rows = await asyncio.to_thread(runner._workspace_store().connections, tenant, PROJECT)
    commands = await asyncio.to_thread(runner._workspace_store().commands, tenant, PROJECT)
    await runner.aclose()
    assert sorted(r.reason for r in rows) == ["allowed", "proxy_ended"], [(r.reason, r.host) for r in rows]
    assert len(commands) == 1 and commands[0].exit_code == 0, "no command starts once its proxy is gone"
    assert await provider.list_owned({"agentsdk.tenant": tenant}) == []
    assert result.status.value == "completed"
