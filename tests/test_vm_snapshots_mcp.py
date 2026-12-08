"""M74 gate: snapshots and sandboxed MCP servers on a VM (FR-234 to FR-238, AC-131).

A snapshot is a file on the host written by one VM's own tar and read only by another's (P6-D64,
P6-D65); a sandboxed MCP server runs in a VM of its own as a hardened unit, its stdio the SSH
session's (P6-D66). Offline, the provider's hardened-unit runner and its measure are stood in for,
and a recorded stand-in for VBoxManage and ssh pins the argument lists: the commands are checked
exactly, an id that is not a plain name is refused before any path is made, a copy cut or failing
either way leaves no file and no VM, a part file is never listed, and a server's restart kills the
earlier unit first.

Tests marked `vm` run against VirtualBox and the template: a workspace holding links, modes, a name
with spaces and a large file is snapshotted, changed and restored; examples 39 and 40 hold every
check on both stores. They fail, never skip, without a template. What they write is removed by
their own tenancies.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from agentsdk import AgentSpec, RunConfig, Runner
from agentsdk.config import normalise_database_url
from agentsdk.errors import WorkspaceRefused, WorkspaceUnavailable
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import Message, Role
from agentsdk.workspace import SETUP_SECONDS, SNAPSHOT_SECONDS, FakeProvider, WorkspaceSpec
from agentsdk.workspace import manager as mgr
from agentsdk.workspace import tools as wt
from agentsdk.workspace import virtualbox as vb
from agentsdk.workspace.docker import _Kept
from agentsdk.workspace.records import InMemoryWorkspaceStore
from tests.test_vm_provider import DIGEST, Stand, provider_with, spec

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
PREFIX = "SYN-m74-"
FAKE_IMAGE = "fake/workspace@sha256:" + "0" * 64
STORES = ["memory", "postgres"]


def _example(name: str):
    module_spec = importlib.util.spec_from_file_location(name.removesuffix(".py").replace("-", "_"),
                                                         REPO / "scripts" / name)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def tenancy() -> str:
    return f"{PREFIX}{uuid.uuid4().hex[:10]}"


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if not DSN:
        return
    with psycopg.connect(DSN, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id LIKE %s", (PREFIX + "%",))]
        for table in ("workspace_snapshots", "workspace_connections", "workspace_commands", "workspaces",
                      "mcp_tool_acceptances", "mcp_tool_versions"):  # example 39's accepted tools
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
# Offline: the provider's unit runner and measure stood in for
# =================================================================================================


def digest_stand(*rules) -> Stand:
    return Stand([(["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b"")), *rules])


class Units:
    """`_internal` as the provider calls it: each call's argv and stdin kept, its stdout given by
    `answer(argv)` -- bytes, written to the call's own sink -- and its ending by `ending`."""

    def __init__(self, answer=lambda argv: b"", ending=(0, None)):
        self.calls: list[tuple[list[str], object]] = []
        self.answer, self.ending = answer, ending

    async def __call__(self, space, argv, *, stdin=b"", keep=4096, timeout=60.0, out=None):
        self.calls.append((list(argv), stdin))
        sink = out if out is not None else _Kept(keep)
        # As the real unit prints it: the output, then the line carrying its nonce, which
        # `_contained` takes off what the command printed.
        data = self.answer(argv) + f"\n{vb.MARK} nonce-1 success 0 0 0\n".encode()
        if isinstance(sink, vb._Spooled):
            sink.file.write(data)
        else:
            sink.data += data
        sink.count += len(data)
        sink.tail = (sink.tail + data)[-4096:]
        vb._trailer(sink, "nonce-1")
        return vb._Ended(self.ending[0], sink, _Kept(keep), self.ending[1])


def provider_on(tmp_path, stand=None, *, units=None, size=10_000):
    provider = provider_with(stand or digest_stand(), tmp_path)
    provider._snapshots = tmp_path / "snapshots"
    provider._internal = units or Units()

    async def measured(handle):
        return size

    provider.size = measured
    return provider


def a_space(provider, **fields):
    handle = vb.WorkspaceHandle("w-1", spec(**fields))
    provider._spaces["w-1"] = vb._Space(handle, 40123)
    return handle


def labels_of(snapshot_id="s-1", tenant="t1"):
    return {"agentsdk.snapshot": snapshot_id, "agentsdk.of": "w-1", "agentsdk.tenant": tenant,
            "agentsdk.project": "p"}


def files(tmp_path) -> list[str]:
    folder = tmp_path / "snapshots"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def test_the_pack_and_unpack_commands_are_exactly_p6_d65():
    assert vb.SNAPSHOT_PACK == 'set -o pipefail; tar -C /workspace -cf - . | head -c "$1"'
    assert vb.SNAPSHOT_UNPACK == ["tar", "-C", "/workspace", "-xpf", "-"]


async def test_a_snapshot_is_its_vms_tar_cut_past_the_measure_kept_whole_then_labelled(tmp_path):
    data = b"T" * 5000
    units = Units(answer=lambda argv: data)
    provider = provider_on(tmp_path, units=units, size=10_000)
    handle = a_space(provider)
    taken = await provider.snapshot(handle, labels_of())
    bound = 10_000 + 10_000 // 4 + 2**20
    [(argv, stdin)] = units.calls
    assert argv == ["bash", "-c", vb.SNAPSHOT_PACK, "bash", str(bound + 1)] and stdin == b""
    assert (taken.snapshot_id, taken.size_bytes, dict(taken.labels)) == ("s-1", 10_000, labels_of())
    assert files(tmp_path) == ["s-1.json", "s-1.tar"]
    assert (tmp_path / "snapshots" / "s-1.tar").read_bytes() == data
    assert json.loads((tmp_path / "snapshots" / "s-1.json").read_text()) == {"labels": labels_of(),
                                                                            "size_bytes": 10_000}


@pytest.mark.parametrize("bad", ["../x", "..", ".hidden", "a/b", "a\\b", "", "c:x", "x" * 129, "a b", None])
async def test_a_snapshot_id_that_is_not_a_plain_name_is_refused_before_any_path_is_made(tmp_path, bad):
    stand = digest_stand()
    provider = provider_on(tmp_path, stand)
    handle = a_space(provider)
    assert vb.snapshot_refusal(bad) is not None
    with pytest.raises(WorkspaceUnavailable, match="not a plain name"):
        await provider.snapshot(handle, labels_of(bad))
    if isinstance(bad, str) and bad:
        with pytest.raises(WorkspaceUnavailable, match="not a plain name"):
            await provider.create(spec(from_snapshot=bad), {})
    assert provider._internal.calls == [] and stand.calls == [] and not (tmp_path / "snapshots").exists()


def test_a_plain_name_is_accepted():
    for good in ("s-1", str(uuid.uuid4()), "a.b_c-d", "x" * 128):
        assert vb.snapshot_refusal(good) is None


async def test_a_workspace_past_its_bound_is_refused_with_nothing_copied(tmp_path):
    provider = provider_on(tmp_path, size=2 * 2**30)
    handle = a_space(provider, max_workspace_bytes=2**30)
    with pytest.raises(WorkspaceRefused):
        await provider.snapshot(handle, labels_of())
    assert provider._internal.calls == [] and files(tmp_path) == []


@pytest.mark.parametrize("how", ["cut", "past-but-whole", "exit", "killed"])
async def test_a_copy_cut_or_failing_leaves_no_file(tmp_path, how):
    """`past-but-whole`: a tar exactly one byte past the bound ends 0 -- head took it all -- and only
    the count refuses it."""
    size = 1000
    bound = size + size // 4 + 2**20
    units = Units(answer=lambda argv: b"x" * (bound + 1 if how in ("cut", "past-but-whole") else 10),
                  ending={"cut": (141, None), "past-but-whole": (0, None), "exit": (2, None),
                          "killed": (None, "timeout")}[how])
    provider = provider_on(tmp_path, units=units, size=size)
    handle = a_space(provider)
    with pytest.raises(WorkspaceUnavailable):
        await provider.snapshot(handle, labels_of())
    assert files(tmp_path) == []
    assert await provider.list_snapshots({}) == []


async def test_a_part_file_or_a_label_file_without_its_tar_is_never_listed(tmp_path):
    folder = tmp_path / "snapshots"
    folder.mkdir()
    (folder / "half.tar.part").write_bytes(b"x")
    (folder / "half.json.part").write_text(json.dumps({"labels": labels_of("half")}))
    (folder / "orphan.json").write_text(json.dumps({"labels": labels_of("orphan")}))
    (folder / "torn.json").write_text("{not json")
    (folder / "torn.tar").write_bytes(b"x")
    (folder / "lying.json").write_text(json.dumps({"labels": labels_of("someone-else")}))
    (folder / "lying.tar").write_bytes(b"x")
    (folder / "whole.tar").write_bytes(b"x")
    (folder / "whole.json").write_text(json.dumps({"labels": labels_of("whole")}))
    provider = provider_on(tmp_path)
    assert [s.snapshot_id for s in await provider.list_snapshots({})] == ["whole"]
    assert [s.snapshot_id for s in await provider.list_snapshots({"agentsdk.tenant": "t1"})] == ["whole"]
    assert await provider.list_snapshots({"agentsdk.tenant": "t1 "}) == [], "labels compared exactly"
    assert await provider.list_snapshots({"agentsdk.tenant": "t2"}) == []


async def test_remove_snapshot_takes_its_labels_bytes_and_parts_and_a_missing_one_is_done(tmp_path):
    folder = tmp_path / "snapshots"
    folder.mkdir()
    for name in ("s-1.json", "s-1.json.part", "s-1.tar", "s-1.tar.part", "s-2.tar", "s-2.json"):
        (folder / name).write_bytes(b"x")
    provider = provider_on(tmp_path)
    await provider.remove_snapshot("s-1")
    await provider.remove_snapshot("never-made")
    assert files(tmp_path) == ["s-2.json", "s-2.tar"]


async def test_a_missing_snapshot_fails_the_workspace_before_any_vm_is_made(tmp_path):
    stand = digest_stand()
    provider = provider_on(tmp_path, stand)
    with pytest.raises(WorkspaceUnavailable, match="snapshot nope does not exist"):
        await provider.create(spec(from_snapshot="nope"), {})
    assert stand.calls == []


def stored(tmp_path, snapshot_id="s-1", data=b"TAR"):
    folder = tmp_path / "snapshots"
    folder.mkdir(exist_ok=True)
    (folder / f"{snapshot_id}.tar").write_bytes(data)
    (folder / f"{snapshot_id}.json").write_text(json.dumps({"labels": labels_of(snapshot_id)}))
    return folder / f"{snapshot_id}.tar"


async def test_a_workspace_from_a_snapshot_streams_its_file_into_the_vms_tar_as_agent(tmp_path):
    source = stored(tmp_path)
    units = Units()
    provider = provider_on(tmp_path, units=units)
    handle = await provider.create(spec(from_snapshot="s-1"), {"agentsdk.workspace": "w-r"})
    assert units.calls == [(vb.SNAPSHOT_UNPACK, source)], "the file itself, streamed, never its bytes in memory"
    assert handle.workspace_id in provider._spaces


@pytest.mark.parametrize("ending", [(2, None), (None, "timeout")])
async def test_a_restore_that_fails_removes_its_vm(tmp_path, ending):
    stored(tmp_path)
    stand = digest_stand()
    provider = provider_on(tmp_path, stand, units=Units(ending=ending))
    with pytest.raises(WorkspaceUnavailable, match="restore"):
        await provider.create(spec(from_snapshot="s-1"), {"agentsdk.workspace": "w-r"})
    assert stand.named("unregistervm") == [["VBoxManage.exe", "unregistervm", "agentsdk-ws-w-r", "--delete"]]
    assert provider._spaces == {}
    assert files(tmp_path) == ["s-1.json", "s-1.tar"], "the snapshot itself is kept"


async def test_a_snapshot_released_while_it_was_copied_fails_the_workspace(tmp_path):
    source = stored(tmp_path)

    def gone(argv):
        source.with_suffix(".json").unlink()
        return b""

    stand = digest_stand()
    provider = provider_on(tmp_path, stand, units=Units(answer=gone))
    with pytest.raises(WorkspaceUnavailable, match="removed while it was copied"):
        await provider.create(spec(from_snapshot="s-1"), {"agentsdk.workspace": "w-r"})
    assert stand.named("unregistervm") != []


async def test_a_file_given_as_stdin_is_streamed_and_closed_even_when_no_process_starts(tmp_path):
    source = tmp_path / "data.tar"
    source.write_bytes(b"x" * 300_000)
    provider = provider_with(Stand(), tmp_path)
    space = vb._Space(vb.WorkspaceHandle("w-1", spec()), 40123)

    async def no_ssh(args):
        raise WorkspaceUnavailable("ssh could not be started")

    provider._spawn = no_ssh
    with pytest.raises(WorkspaceUnavailable):
        await provider._internal(space, vb.SNAPSHOT_UNPACK, stdin=source)
    source.unlink()  # on Windows a file left open could not be removed


# --- sandboxed MCP servers (P6-D66) ---------------------------------------------------------------


def test_a_server_runs_as_a_hardened_unit_without_a_runtime_bound_earlier_ones_killed_first():
    s = spec(env={"A": "1"})
    script = vb.server_script(s, "agentsdk-srv-abc", "python3", ["server.py", "x y"], True)
    earlier = "'agentsdk-srv-*.service'"
    props = [arg for prop in vb.unit_properties(s, None) for arg in ("-p", prop)]
    assert not any(p.startswith("RuntimeMaxSec") for p in vb.unit_properties(s, None))
    assert vb.unit_properties(s, None) == vb.unit_properties(s, 10)[:-1]
    run = ["systemd-run", "--quiet", "--wait", "--pipe", "--expand-environment=no", "--unit=agentsdk-srv-abc",
           *props, "-p", "ExecStopPost=+/bin/rm -f /run/agentsdk/agentsdk-srv-abc.env",
           "-p", "EnvironmentFile=/run/agentsdk/agentsdk-srv-abc.env", "--", "/usr/bin/env", "--", "python3",
           "server.py", "x y"]
    assert script == "; ".join([
        f"systemctl kill --signal=SIGKILL {earlier} 2>/dev/null",
        f"for i in $(seq 50); do systemctl list-units --plain --no-legend --state=active {earlier} | grep -q . "
        f"|| break; sleep 0.1; done",
        f"systemctl reset-failed {earlier} 2>/dev/null",
        "exec " + " ".join(vb.shlex.quote(a) for a in run),
    ])
    assert "EnvironmentFile" not in vb.server_script(s, "u", "python3", [], False)
    assert vb.server_env_script("u") == "umask 077; mkdir -p -m 0700 /run/agentsdk && cat > /run/agentsdk/u.env"


async def test_server_launch_writes_its_env_over_stdin_first_and_returns_the_ssh_client(tmp_path):
    secret = "m74-" + uuid.uuid4().hex
    stand = Stand()
    provider = provider_with(stand, tmp_path)
    handle = a_space(provider, env={"TOKEN": secret})
    launch = await provider.server_launch(handle, "python3", ["server.py"])
    [(written)] = stand.calls
    assert written[-1].startswith("umask 077; mkdir -p -m 0700 /run/agentsdk && cat > /run/agentsdk/agentsdk-srv-")
    assert stand.stdins == [vb.env_file({"TOKEN": secret})]
    unit = written[-1].rsplit("/", 1)[1].removesuffix(".env")
    assert [launch.command, *launch.args] == provider._ssh_args(40123, vb.server_script(
        handle.spec, unit, "python3", ["server.py"], True))
    assert secret not in " ".join([launch.command, *launch.args]) and launch.env is None and launch.cwd is None


async def test_server_launch_without_env_writes_nothing_and_a_failed_write_fails(tmp_path):
    stand = Stand()
    provider = provider_with(stand, tmp_path)
    handle = a_space(provider)
    launch = await provider.server_launch(handle, "python3", [])
    assert stand.calls == [] and "EnvironmentFile" not in launch.args[-1]
    provider = provider_with(Stand([([], (1, b"", b""))]), tmp_path)
    handle = a_space(provider, env={"A": "1"})
    with pytest.raises(WorkspaceUnavailable, match="environment could not be written"):
        await provider.server_launch(handle, "python3", [])


async def test_a_servers_proxy_token_names_no_command(tmp_path):
    stand = Stand()
    provider = provider_with(stand, tmp_path)
    handle = a_space(provider, egress=("example.com:443",))
    provider._spaces["w-1"].proxy = object()  # a proxy runs
    await provider.server_launch(handle, "python3", [])
    [env] = stand.stdins
    assert b"HTTPS_PROXY=" in env and b"@127.0.0.1:3128" in env
    assert provider._spaces["w-1"].tokens == {}, "its token is no command's"
    provider._spaces["w-1"].proxy = None


async def test_a_server_command_line_past_windows_bound_is_refused(tmp_path):
    provider = provider_with(Stand(), tmp_path)
    handle = a_space(provider)
    with pytest.raises(WorkspaceUnavailable, match="32,767"):
        await provider.server_launch(handle, "python3", ["x" * 40_000])


# =================================================================================================
# FR-238: a start from a snapshot has the copy's bound on top of the setup bound (P6-D68)
# =================================================================================================


class SlowCopy(FakeProvider):
    """A fake whose copy from a snapshot takes `copy_seconds`, past its setup bound of 0.2 s."""

    setup_seconds = 0.2

    def __init__(self, copy_seconds: float) -> None:
        super().__init__()
        self.copy_seconds = copy_seconds
        self.copies = 0

    async def create(self, spec, labels):
        handle = await super().create(spec, labels)
        if spec.from_snapshot is not None:
            self.copies += 1
            await asyncio.sleep(self.copy_seconds)
        return handle


async def _emit(kind, payload):
    return None


async def _call(function, *args):
    return await asyncio.to_thread(function, *args)


async def _from_snapshot(provider: SlowCopy):
    """A binding started from a snapshot of its own tenancy, taken through the provider."""
    store = InMemoryWorkspaceStore()
    spaces = mgr.WorkspaceManager(provider, lambda: store, max_concurrent=2)
    tenant = tenancy()
    source = await spaces.for_run(WorkspaceSpec(image=FAKE_IMAGE), tenant, "p-m74", "run-1", _emit, _call).ensure()
    await provider.snapshot(source, {"agentsdk.snapshot": "s-1", "agentsdk.tenant": tenant,
                                     "agentsdk.project": "p-m74"})
    return spaces.for_run(WorkspaceSpec(image=FAKE_IMAGE, from_snapshot="s-1"), tenant, "p-m74", "run-2",
                          _emit, _call)


async def test_a_copy_past_the_setup_bound_but_inside_the_copys_starts(monkeypatch):
    monkeypatch.setattr(mgr, "SNAPSHOT_SECONDS", 0.6)
    provider = SlowCopy(copy_seconds=0.4)
    binding = await _from_snapshot(provider)
    handle = await binding.ensure()
    assert provider.copies == 1, "the copy was made, and outlasted the setup bound"
    assert handle.spec.from_snapshot == "s-1"


async def test_a_copy_past_both_bounds_is_not_ready_naming_their_sum(monkeypatch):
    monkeypatch.setattr(mgr, "SNAPSHOT_SECONDS", 0.6)
    provider = SlowCopy(copy_seconds=30)
    binding = await _from_snapshot(provider)
    started = time.monotonic()
    with pytest.raises(WorkspaceUnavailable) as raised:
        await binding.ensure()
    assert 0.7 < time.monotonic() - started < 5
    assert provider.copies == 1
    assert "0.8 s" in str(raised.value)


async def test_a_plain_start_keeps_the_setup_bound(monkeypatch):
    monkeypatch.setattr(mgr, "SNAPSHOT_SECONDS", 0.6)

    class Slow(FakeProvider):
        setup_seconds = 0.2

        async def create(self, spec, labels):
            await asyncio.sleep(30)

    store = InMemoryWorkspaceStore()
    spaces = mgr.WorkspaceManager(Slow(), lambda: store, max_concurrent=1)
    assert spaces.setup_bound(WorkspaceSpec(image=FAKE_IMAGE)) == 0.2
    assert spaces.setup_bound(WorkspaceSpec(image=FAKE_IMAGE, from_snapshot="s-1")) == pytest.approx(0.8)
    binding = spaces.for_run(WorkspaceSpec(image=FAKE_IMAGE), "SYN-m74-x", "p-m74", "run-1", _emit, _call)
    with pytest.raises(WorkspaceUnavailable) as raised:
        await binding.ensure()
    assert "0.2 s" in str(raised.value)


async def test_the_tools_deadline_passes_a_snapshots_bound(monkeypatch):
    """Both places a Runner builds workspace tools give them the spec's bound, so the executor's
    deadline outlasts a copy (DECISION-e799700b)."""
    seen = []
    real = wt.workspace_tools

    def recording(binding, spec, names, setup=SETUP_SECONDS):
        seen.append((spec.from_snapshot, setup))
        return real(binding, spec, names, setup)

    monkeypatch.setattr(wt, "workspace_tools", recording)

    class Done:
        async def send(self, request):
            return ModelResponse(message=Message(role=Role.ASSISTANT, content="done"), stop_reason=StopReason.END_TURN,
                                 usage=Usage(5, 1, 6))

    runner = Runner({"m": Done()}, workspace_provider=FakeProvider())
    try:
        for snapshot in (None, "s-1"):
            agent = AgentSpec(id="restorer", instructions="x", preferred_model="m:any", tool_profile=("run_command",),
                              workspace=WorkspaceSpec(image=FAKE_IMAGE, from_snapshot=snapshot))
            config = RunConfig(tenant_id=tenancy(), project_id="p-m74", max_turns=2)
            runner._sent_specs(agent, config)
            await runner.run(agent, "go", config)
    finally:
        await runner.aclose()
    assert seen == [(None, SETUP_SECONDS)] * 2 + [("s-1", SETUP_SECONDS + SNAPSHOT_SECONDS)] * 2


# =================================================================================================
# Live, marked `vm`
# =================================================================================================

VM = _example("vm/home.py")
BUILD = ("set -e; cd /workspace; mkdir -p d/e; printf hello > d/e/f.txt; ln -s d/e/f.txt link; "
         "ln -s /etc/passwd outside; head -c 5000000 /dev/urandom > big.bin; chmod 0750 d; printf x > 'a b'; "
         "sha256sum big.bin | cut -c1-16")
CHECK = "cd /workspace; readlink link; readlink outside; cat link; echo; stat -c '%a %U' d; ls -A | tr '\\n' '|'"
READ_BIG = "sha256sum /workspace/big.bin | cut -c1-16"


@pytest.fixture
def vm_provider(tmp_path):
    assert VM.ready() is None, f"VirtualBox or the template is not ready: {VM.ready()}"
    base = VM.provider()
    return vb.VirtualBoxProvider(base._template, base._key, snapshot_dir=tmp_path / "snapshots")


@pytest.mark.vm
async def test_on_virtualbox_a_snapshot_restores_links_modes_names_and_a_large_file(vm_provider, tmp_path):
    vm = vm_provider
    labels = {"agentsdk.tenant": tenancy(), "agentsdk.project": "p-m74"}
    made = []
    try:
        a = await vm.create(WorkspaceSpec(image=VM.image()), labels)
        made.append(a)
        built = await vm.run(a, ["bash", "-c", BUILD], timeout=120)
        assert built.exit_code == 0, built.stderr
        digest = built.stdout.decode().strip()
        taken = await vm.snapshot(a, {**labels, "agentsdk.snapshot": "s-live", "agentsdk.of": a.workspace_id})
        assert taken.size_bytes == await vm.size(a)
        changed = await vm.run(a, ["bash", "-c", "rm -rf /workspace/d /workspace/link; echo later > /workspace/c"],
                               timeout=60)
        assert changed.exit_code == 0
        b = await vm.create(WorkspaceSpec(image=VM.image(), from_snapshot="s-live"), labels)
        made.append(b)
        read = await vm.run(b, ["bash", "-c", CHECK], timeout=60)
        assert read.stdout.decode().splitlines() == ["d/e/f.txt", "/etc/passwd", "hello", "750 agent",
                                                     "a b|big.bin|d|link|outside|"]
        assert (await vm.run(b, ["bash", "-c", READ_BIG], timeout=60)).stdout.decode().strip() == digest
        assert await vm.size(b) == taken.size_bytes
        await vm.remove_snapshot("s-live")
        assert sorted(p.name for p in (tmp_path / "snapshots").iterdir()) == []
    finally:
        for handle in made:
            await vm.remove(handle)
    assert await vm.list_owned(labels) == []


def _snapshot_files() -> set[str]:
    folder = Path(VM.provider()._snapshots)
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


@pytest.mark.vm
@pytest.mark.parametrize("store", STORES)
async def test_on_virtualbox_example_40_holds_every_check(store):
    assert VM.ready() is None, f"VirtualBox or the template is not ready: {VM.ready()}"
    ex40 = _example("40_snapshots.py")
    before = _snapshot_files()
    checks = await ex40.offline(store, "virtualbox", tenant=tenancy())
    failed = [(label, why) for label, passed, why in checks if not passed]
    assert len(checks) == 7 and not failed, failed
    assert _snapshot_files() == before, "a snapshot's file outlived its release"


@pytest.mark.vm
@pytest.mark.parametrize("store", STORES)
async def test_on_virtualbox_example_39_holds_every_check(store):
    assert VM.ready() is None, f"VirtualBox or the template is not ready: {VM.ready()}"
    ex39 = _example("39_sandboxed_mcp.py")
    checks = await ex39.offline(store, "virtualbox", tenant=tenancy(), project="p-m74", quiet=True)
    labels = [label for label, _, _ in checks]
    failed = [(label, why) for label, passed, why in checks if not passed]
    assert not failed, failed
    assert sum("could not" in label for label in labels) == 3 and not any("neighbour" in label for label in labels)
    assert "the plan completed" in labels and any(label.startswith("after aclose()") for label in labels)


@pytest.mark.vm
async def test_on_virtualbox_example_39s_checks_fail_without_their_controls(monkeypatch):
    """No pass from a dead address: with neither control answering, both ways out's checks fail,
    while the real controls answered (FR-237)."""
    assert VM.ready() is None, f"VirtualBox or the template is not ready: {VM.ready()}"
    ex39 = _example("39_sandboxed_mcp.py")
    real, seen = ex39.vm_controls, []

    async def without(chosen, workspace_id, network):
        found = await real(chosen, workspace_id, network)
        seen.append(found)
        return {name: False for name in found}

    monkeypatch.setattr(ex39, "vm_controls", without)
    checks = {label: (passed, why) for label, passed, why in
              await ex39.offline("memory", "virtualbox", tenant=tenancy(), project="p-m74", quiet=True)}
    assert seen == [{"network": True, "host": True}], f"the real controls answered {seen}"
    for label in ("the server could not reach the network: example.com's address, which root in its VM reaches",
                  "the server could not reach the host's 10.0.2.2:5432, which root in its VM reaches"):
        assert checks[label][0] is False, checks[label]


def test_the_snapshot_bound_leaves_the_manager_its_minute():
    assert SNAPSHOT_SECONDS - vb._CLI_SECONDS > 0
