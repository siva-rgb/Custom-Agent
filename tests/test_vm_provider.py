"""M71 gate: the VirtualBox VM provider (FR-222 to FR-228, NFR-71, AC-128).

Offline, every argument list the provider builds is checked exactly, and its calls run against a
recorded stand-in for VBoxManage and ssh. Tests marked `vm` run against VirtualBox and a template
built by scripts/vm/build_template.py: the workspace contract, the sandbox seen from inside a
command, the kills, the environment, aclose and reaping, and example 54.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from agentsdk.errors import WorkspaceUnavailable
from agentsdk.workspace import SETUP_SECONDS, FakeProvider, WorkspaceSpec, manager
from agentsdk.workspace import virtualbox as vb
from agentsdk.workspace.records import InMemoryWorkspaceStore
from agentsdk.workspace.tools import MEASURE_SECONDS, NAMES, workspace_tools
from agentsdk.workspace.virtualbox import VirtualBoxProvider
from tests.workspace_contract import CONTRACT, Vocabulary

REPO = Path(__file__).resolve().parents[1]
DIGEST = "ab" * 32
IMAGE = f"agentsdk-vm@sha256:{DIGEST}"
SECRET = "m71-secret-" + uuid.uuid4().hex
NONCE = "n" * 32


def spec(**kw) -> WorkspaceSpec:
    return WorkspaceSpec(image=kw.pop("image", IMAGE), **kw)


# =================================================================================================
# The argument lists (P6-D52, P6-D54, FR-223)
# =================================================================================================


def test_a_commands_unit_carries_exactly_the_sandbox_p6_d54_fixes():
    s = spec(memory_bytes=300 * 2**20, cpus=0.5, pids=64, tmp_bytes=8 * 2**20)
    assert vb.unit_properties(s, 10.2) == [
        "User=agent", "Group=agent", "WorkingDirectory=/workspace",
        "PrivateNetwork=yes", "NoNewPrivileges=yes", "CapabilityBoundingSet=",
        "ProtectSystem=strict", "ReadWritePaths=/workspace", "ProtectHome=yes",
        f"TemporaryFileSystem=/tmp:size={8 * 2**20},mode=1777",
        "PrivateDevices=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
        "ProtectProc=invisible",
        f"MemoryMax={300 * 2**20}", "MemorySwapMax=0", "TasksMax=64", "CPUQuota=50%", "CPUAccounting=yes",
        "RuntimeMaxSec=41",
    ]
    # The smallest cpus a spec allows is still a quota, never none.
    assert "CPUQuota=1%" in vb.unit_properties(spec(cpus=0.01), 1)


def test_the_remote_command_runs_the_argv_quoted_under_every_property():
    s = spec()
    argv = ["sh", "-c", "echo $HOME; rm -rf / # '\"", "x y"]
    script = vb.command_script(s, "agentsdk-u1", argv, NONCE, 0, 30)
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";")
    lexer.whitespace_split = True
    statements, current = [], []
    for token in lexer:  # the script as root's shell reads it, statement by statement
        if token == ";":
            statements.append(current)
            current = []
        else:
            current.append(token)
    [words] = [s for s in statements + [current] if s[:1] == ["systemd-run"]]
    # `--expand-environment=no`: systemd would otherwise make `$HOME` in the argv its own (F1).
    assert words[:6] == ["systemd-run", "--quiet", "--wait", "--pipe", "--expand-environment=no",
                         "--unit=agentsdk-u1"]
    props = [words[i + 1] for i, w in enumerate(words) if w == "-p"]
    assert props == [*vb.unit_properties(s, 30), "ExecStopPost=+/bin/sh /run/agentsdk/post agentsdk-u1.service"]
    assert words[words.index("--"):] == ["--", "/usr/bin/env", "--", *argv]
    assert "dd " not in script and "EnvironmentFile" not in script  # no env: no file
    with_env = vb.command_script(s, "agentsdk-u1", argv, NONCE, 17, 30)
    assert "dd bs=1 count=17 of=/run/agentsdk/agentsdk-u1.env status=none" in with_env
    assert "EnvironmentFile=/run/agentsdk/agentsdk-u1.env" in with_env
    assert script.endswith(f"printf '\\n%s %s %s\\n' @@agentsdk-vm {NONCE} \"$r\"")


def test_the_clone_and_its_settings():
    assert vb.clone_args("agentsdk-vm", "agentsdk-ws-w1") == [
        "clonevm", "agentsdk-vm", "--snapshot", "base", "--options", "link,keepallmacs", "--name", "agentsdk-ws-w1",
        "--register"]
    assert vb.settings_args(spec(memory_bytes=512 * 2**20, cpus=1.5), 40001) == [
        "--memory", "1024", "--cpus", "2", "--natpf1", "ssh,tcp,127.0.0.1,40001,,22"]


def test_ssh_is_key_only_with_the_template_host_key_pinned(tmp_path):
    provider = VirtualBoxProvider("agentsdk-vm", tmp_path / "id_ed25519", ssh="ssh")
    args = provider._ssh_args(40001, "true")
    pairs = {args[i + 1] for i, a in enumerate(args) if a == "-o"}
    assert {"IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes", "HostKeyAlias=agentsdk-vm",
            f"UserKnownHostsFile={tmp_path / 'known_hosts'}"} <= pairs
    assert args[1:3] == ["-F", "none"] and args[-3:] == ["40001", "root@127.0.0.1", "true"]


def test_an_env_value_goes_into_stdin_never_a_command_line():
    value = 'a"b$c`d\\e fé'
    assert vb.env_file({"B": "2", "A": value}) == ('A="a\\"b\\$c\\`d\\\\e fé"\nB="2"\n').encode()
    assert vb.env_refusal({"OK": "x", "BAD": "two\nlines"}) == (
        "WorkspaceSpec.env['BAD'] holds a line break, which a VM workspace cannot pass")
    assert vb.env_refusal({"OK": "x"}) is None
    for name in ("A B", "#X", "A=B", "1A", "A\nB", ""):  # F5: each would make another line, or none
        assert "not a variable name" in vb.env_refusal({name: "x"}), name
        with pytest.raises(ValueError):
            vb.env_file({name: "x"})
    with pytest.raises(ValueError):
        vb.env_file({"A": "x\ny"})


@pytest.mark.parametrize("line, expected", [
    ("success exited 0 1500000000", (0, None, 1.5)),
    ("exit-code exited 3 2000", (3, None, 2e-06)),
    ("exit-code exited 127 [not", (127, None, None)),
    ("exit-code exited", (None, "error", None)),
    ("oom-kill killed KILL 6666000000", (None, "limit", 6.666)),
    ("signal killed TERM 1", (143, None, 1e-09)),
    ("core-dump dumped SEGV 1", (139, None, 1e-09)),
    ("timeout killed KILL 5", (None, "timeout", 5e-09)),
    ("", (None, "error", None)),
    ("resources exited 1 [not-set]", (1, None, None)),
    ("signal killed SYS 1", (159, None, 1e-09)),  # F3: seccomp's signal, as a shell reports it
    ("signal killed STKFLT 1", (144, None, 1e-09)),
    ("signal killed RTMIN+3 1", (165, None, 1e-09)),
    ("signal killed RTMAX-1 1", (191, None, 1e-09)),
    ("signal killed NOSUCH 1", (None, "error", 1e-09)),
])
def test_how_a_unit_ended(line, expected):
    end = vb.ending(line)
    assert (end.exit_code, end.killed, end.cpu_seconds) == expected


# =================================================================================================
# The calls, against a recorded stand-in (FR-223 to FR-226)
# =================================================================================================


class Stand:
    """VBoxManage and ssh as recorded answers: each call's argv is kept, and answered by the first
    rule whose words it holds."""

    def __init__(self, rules=()):
        self.rules = list(rules)
        self.calls: list[list[str]] = []
        self.stdins: list[bytes | None] = []

    async def __call__(self, args, *, stdin=None, timeout=60.0, keep=2**20):
        self.calls.append(list(args))
        self.stdins.append(stdin)
        for words, answer in self.rules:
            if all(w in args for w in words):
                return answer() if callable(answer) else answer
        return 0, b"", b""

    def named(self, word):
        return [c for c in self.calls if word in c]


def provider_with(stand, tmp_path) -> VirtualBoxProvider:
    provider = VirtualBoxProvider("agentsdk-vm", tmp_path / "id_ed25519", vboxmanage="VBoxManage.exe")
    provider._call = stand
    return provider


async def test_what_m73_and_m74_bring_is_refused_by_name(tmp_path):
    stand = Stand()
    provider = provider_with(stand, tmp_path)
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.create(spec(egress=("example.com:443",)), {})
    assert str(raised.value) == "egress: not supported by virtualbox until M73"
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.create(spec(from_snapshot="s1"), {})
    assert str(raised.value) == "snapshots: not supported by virtualbox until M74"
    handle = vb.WorkspaceHandle("w", spec())
    for call in (provider.snapshot(handle, {}), provider.remove_snapshot("s1"),
                 provider.server_launch(handle, "python", [])):
        with pytest.raises(WorkspaceUnavailable) as raised:
            await call
        assert "until M74" in str(raised.value)
    assert await provider.list_snapshots({}) == []
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.start_egress(vb.WorkspaceHandle("w", spec(egress=("example.com:443",))))
    assert "until M73" in str(raised.value)
    assert stand.calls == [], "a refusal reached VirtualBox"


async def test_a_spec_not_naming_this_template_is_refused_before_any_clone(tmp_path):
    no_value = (0, b"No value set!\n", b"")
    for image, digest_answer, message in (
        ("other-vm@sha256:" + DIGEST, None, "names template 'other-vm'"),
        (IMAGE, no_value, "does not exist or records no digest"),
        (IMAGE, (0, b"Value: " + b"cd" * 32 + b"\r\n", b""), "digest is not template"),
    ):
        stand = Stand([(["getextradata", "agentsdk/digest"], digest_answer or no_value)])
        with pytest.raises(WorkspaceUnavailable) as raised:
            await provider_with(stand, tmp_path).create(spec(image=image), {})
        assert message in str(raised.value)
        assert not stand.named("clonevm")
    stand = Stand()
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider_with(stand, tmp_path).create(spec(env={"X": "a\nb"}), {})
    assert "line break" in str(raised.value) and "a\nb" not in str(raised.value)


async def test_a_creation_that_fails_after_the_clone_removes_its_vm(tmp_path):
    stand = Stand([
        (["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b"")),
        (["startvm"], (1, b"", b"not enough memory")),
    ])
    provider = provider_with(stand, tmp_path)
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.create(spec(), {"agentsdk.workspace": "w-fail", "agentsdk.tenant": "SYN-m71"})
    assert str(raised.value) == "VBoxManage startvm failed (exit 1)"
    name = "agentsdk-ws-w-fail"
    assert stand.named("clonevm") == [["VBoxManage.exe", *vb.clone_args("agentsdk-vm", name)]]
    labelled = stand.named("setextradata")[0]
    assert labelled[:4] == ["VBoxManage.exe", "setextradata", name, "agentsdk/labels"]
    assert json.loads(labelled[4])["agentsdk.tenant"] == "SYN-m71"
    assert stand.named("poweroff") == [["VBoxManage.exe", "controlvm", name, "poweroff"]]
    assert stand.named("unregistervm") == [["VBoxManage.exe", "unregistervm", name, "--delete"]]
    assert provider._spaces == {}


async def test_workspaces_created_at_once_power_their_vms_on_one_at_a_time(tmp_path):
    """M72: VirtualBox 7.0.8 under Hyper-V aborted one start in three when three overlapped
    (VM.cpp `RT_VALID_PTR(pVM)`); each startvm runs alone, and every creation still completes."""
    stand = Stand([(["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b""))])
    starting, overlapped = [], []

    async def call(args, **kw):
        if "startvm" in args:
            overlapped.append(len(starting))
            starting.append(args)
            await asyncio.sleep(0.05)
            starting.remove(args)
        return await stand(args, **kw)

    provider = provider_with(stand, tmp_path)
    provider._call = call
    handles = await asyncio.gather(*(provider.create(spec(), {"agentsdk.workspace": f"w{n}"}) for n in range(3)))
    assert overlapped == [0, 0, 0] and len(stand.named("startvm")) == 3
    assert sorted(h.workspace_id for h in handles) == ["w0", "w1", "w2"]


@pytest.mark.parametrize("folder_name, unregistered, gone", [
    ("agentsdk-ws-w1", True, True),     # the clone's own folder, its logs in it: removed with it
    ("agentsdk-ws-w1", False, False),   # never while the VM is still registered
    ("somewhere-else", True, False),    # a folder not named for the clone is never touched
])
async def test_a_removed_vm_takes_its_folder_and_nothing_else(tmp_path, monkeypatch, folder_name, unregistered,
                                                              gone):
    """M72: `unregistervm --delete` left each clone's folder and its logs on the host."""
    folder = tmp_path / folder_name
    (folder / "Logs").mkdir(parents=True)
    (folder / "Logs" / "VBox.log").write_text("log")
    cfg = str(folder / "agentsdk-ws-w1.vbox").replace("\\", "\\\\")  # as --machinereadable escapes it
    stand = Stand([(["showvminfo"], (0, f'name="agentsdk-ws-w1"\r\nCfgFile="{cfg}"\r\n'.encode(), b"")),
                   (["unregistervm"], (0, b"", b"") if unregistered else (1, b"locked", b""))])
    monkeypatch.setattr(vb, "_REMOVE_ATTEMPTS", 1)
    provider = provider_with(stand, tmp_path)
    if unregistered:
        await provider._destroy("agentsdk-ws-w1")
    else:
        with pytest.raises(WorkspaceUnavailable):
            await provider._destroy("agentsdk-ws-w1")
    assert folder.exists() is not gone


async def test_a_removal_takes_every_clone_folder_left_holding_only_logs(tmp_path):
    """M72: a removed VM's launcher wrote VBoxHardening.log again as it exited, after the folder
    went; 49 were left in one run. Each removal takes those; nothing holding more is touched."""
    def folder(name, *files):
        (tmp_path / name).mkdir()
        for f in files:
            (tmp_path / name / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name / f).write_text("x")
        return tmp_path / name

    own = folder("agentsdk-ws-w1", "Logs/VBox.log")
    left = folder("agentsdk-ws-old", "Logs/VBoxHardening.log")
    kept = [folder("agentsdk-ws-live", "agentsdk-ws-live.vbox", "Logs/VBox.log"),  # a VM's settings
            folder("agentsdk-ws-cloning"),                                       # a clone beginning
            folder("Ubuntu 22.04", "Logs/VBoxHardening.log")]                    # not a clone
    cfg = str(own / "agentsdk-ws-w1.vbox").replace("\\", "\\\\")
    stand = Stand([(["showvminfo"], (0, f'CfgFile="{cfg}"\r\n'.encode(), b""))])  # as VBoxManage writes it
    await provider_with(stand, tmp_path)._destroy("agentsdk-ws-w1")
    assert (own.exists(), left.exists(), [k.exists() for k in kept]) == (False, False, [True, True, True])


@pytest.mark.parametrize("frozen, made", [(1, True), (2, False)])
async def test_a_vm_frozen_while_it_boots_is_replaced_once_and_creation_always_ends(tmp_path, monkeypatch,
                                                                                   frozen, made):
    """M72: a guest froze 30 s into its boot and never answered SSH; the creation waited an hour
    and with it the run's end. Each boot is bounded, a frozen one destroyed, one fresh clone tried."""
    stand = Stand([(["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b""))])

    async def call(args, **kw):
        if "true" in args and len(stand.named("startvm")) <= frozen:
            await asyncio.Event().wait()  # no answer, ever
        return await stand(args, **kw)

    provider = provider_with(stand, tmp_path)
    provider._call = call
    monkeypatch.setattr(vb, "_BOOT_SECONDS", 0.2)
    creating = provider.create(spec(), {"agentsdk.workspace": "w-boot"})
    if made:
        handle = await asyncio.wait_for(creating, 5)
        assert handle.workspace_id in provider._spaces
    else:
        with pytest.raises(WorkspaceUnavailable) as raised:
            await asyncio.wait_for(creating, 5)
        assert str(raised.value) == "the VM did not answer over SSH within 0 s, 2 times"
        assert provider._spaces == {}
    assert (len(stand.named("clonevm")), len(stand.named("unregistervm"))) == (min(frozen + 1, 2), frozen)


async def test_a_creation_cancelled_while_it_clones_removes_the_half_made_vm(tmp_path):
    """F6: VBoxManage killed mid-clone may leave a registered VM with no labels, which reaping
    never finds: it is destroyed all the same."""
    cloning = asyncio.Event()
    stand = Stand([(["getextradata", "agentsdk/digest"], (0, f"Value: {DIGEST}\r\n".encode(), b""))])

    async def call(args, **kw):
        if "clonevm" in args:
            cloning.set()
            await asyncio.Event().wait()  # cancelled here
        return await stand(args, **kw)

    provider = provider_with(stand, tmp_path)
    provider._call = call
    task = asyncio.ensure_future(provider.create(spec(), {"agentsdk.workspace": "w-cut"}))
    await asyncio.wait_for(cloning.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stand.named("unregistervm") == [["VBoxManage.exe", "unregistervm", "agentsdk-ws-w-cut", "--delete"]]


async def test_a_vm_refusing_the_key_fails_at_once_not_at_the_setup_bound(tmp_path):
    """F7: sshd answered and refused the key; waiting mends nothing."""
    refused = (255, b"", b"root@127.0.0.1: Permission denied (publickey).\r\n")
    stand = Stand([(["true"], refused)])
    provider = provider_with(stand, tmp_path)
    with pytest.raises(WorkspaceUnavailable) as raised:
        await asyncio.wait_for(provider._answering(vb._Space(vb.WorkspaceHandle("w", spec()), 40001)), 5)
    assert str(raised.value) == "the VM refused the provider's SSH key"
    assert len(stand.calls) == 1


async def test_owned_vms_are_found_by_their_labels_and_no_other_vm_is_touched(tmp_path):
    mine = {"agentsdk.workspace": "w1", "agentsdk.tenant": "SYN-m71", "agentsdk.spec": json.dumps(
        {k: v for k, v in spec().record().items() if k not in ("env", "run_command_approval")})}
    listing = ('"Ubuntu 22.04" {b4b50a23-a1b7-4047-94c4-026761409325}\r\n'
               '"agentsdk-vm" {fe9b098e-b4c5-46d0-9274-54af92a8a54e}\r\n'
               '"agentsdk-ws-w1" {11111111-1111-1111-1111-111111111111}\r\n'
               '"agentsdk-ws-w2" {22222222-2222-2222-2222-222222222222}\r\n'
               '"agentsdk-ws-w3" {33333333-3333-3333-3333-333333333333}\r\n')
    stand = Stand([
        (["list", "vms"], (0, listing.encode(), b"")),
        (["getextradata", "agentsdk-ws-w1"], (0, ("Value: " + json.dumps(mine) + "\r\n").encode(), b"")),
        (["getextradata", "agentsdk-ws-w2"], (0, b"No value set!\r\n", b"")),
        # A label naming another workspace than the VM's own name is not this VM's.
        (["getextradata", "agentsdk-ws-w3"], (0, b'Value: {"agentsdk.workspace": "w1"}\r\n', b"")),
    ])
    provider = provider_with(stand, tmp_path)
    found = await provider.list_owned({"agentsdk.tenant": "SYN-m71"})
    assert [h.workspace_id for h in found] == ["w1"]
    assert found[0].spec.image == IMAGE
    assert await provider.list_owned({"agentsdk.tenant": "SYN-m71 "}) == []  # compared exactly
    touched = {arg for call in stand.calls for arg in call}
    assert "Ubuntu 22.04" not in touched and "agentsdk-vm" not in touched


# =================================================================================================
# A command, against a stand-in SSH process (FR-224)
# =================================================================================================


class Process:
    """An ssh client that prints `out` and `err`, then exits `code`; what it is given is kept."""

    def __init__(self, out=b"", err=b"", code=0, hold=False, after=0.0):
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.code, self.hold, self.returncode = code, hold, None
        self.given = bytearray()
        self.ended = asyncio.Event()
        self.stdout.feed_data(out)
        self.stderr.feed_data(err)
        if after:
            asyncio.get_running_loop().call_later(after, self._end)
        elif not hold:
            self._end()
        provider = self

        class In:
            def write(self, data):
                provider.given.extend(data)

            async def drain(self):
                return None

            def close(self):
                return None

        self.stdin = In()

    def _end(self):
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = self.code
        self.ended.set()

    async def wait(self):
        await self.ended.wait()
        return self.returncode

    def kill(self):
        if self.returncode is None:
            self.code = 255
            self._end()


def running_provider(tmp_path, processes, monkeypatch, killed=None):
    provider = VirtualBoxProvider("agentsdk-vm", tmp_path / "id_ed25519", vboxmanage="VBoxManage.exe")
    handle = vb.WorkspaceHandle("w1", spec(env={"WS_GREETING": SECRET}))
    provider._spaces["w1"] = vb._Space(handle, 40001)
    spawned: list[list[str]] = []

    async def spawn(args):
        spawned.append(list(args))
        return processes.pop(0)

    async def kill_unit(space, unit, deadline):
        if killed is not None:
            killed.append(unit)
        for p in list(running):
            p.kill()

    running: list[Process] = []
    provider._spawn = spawn
    provider._kill_unit = kill_unit
    monkeypatch.setattr(vb.secrets, "token_hex", lambda n: NONCE)
    return provider, handle, spawned, running


async def test_a_command_reports_its_exit_output_and_cpu_and_its_env_rides_stdin(tmp_path, monkeypatch):
    trailer = f"\n@@agentsdk-vm {NONCE} success exited 0 2000\n".encode()
    process = Process(out=b"hello\n" + trailer, err=b"warn\n", after=0.2)  # a duration the clock can see
    provider, handle, spawned, _ = running_provider(tmp_path, [process], monkeypatch)
    outcome = await provider.run(handle, ["echo", "hello"], timeout=30, stdin=b"input")
    assert (outcome.exit_code, outcome.killed, outcome.stdout, outcome.stderr) == (0, None, b"hello\n", b"warn\n")
    assert outcome.stdout_bytes == 6 and not outcome.stdout_cut
    assert outcome.cpu_seconds == pytest.approx(2e-06)  # its reading, inside the ceiling
    assert len(spawned) == 1 and not any(SECRET in arg for arg in spawned[0])
    env = vb.env_file(handle.spec.env)
    assert bytes(process.given) == env + b"input"
    assert f"dd bs=1 count={len(env)} " in spawned[0][-1]


async def test_a_unit_ended_for_memory_is_the_memory_bound(tmp_path, monkeypatch):
    process = Process(out=f"\n@@agentsdk-vm {NONCE} oom-kill killed KILL 6000000000\n".encode())
    provider, handle, _, _ = running_provider(tmp_path, [process], monkeypatch)
    outcome = await provider.run(handle, ["python3", "-c", "x"], timeout=30)
    assert (outcome.exit_code, outcome.killed, outcome.limit) == (None, "limit", "memory_bytes")


async def test_a_line_without_the_nonce_is_the_commands_own_output(tmp_path, monkeypatch):
    forged = b"\n@@agentsdk-vm " + b"f" * 32 + b" success exited 0 1\n"
    for code, expected in ((0, "error"), (255, None)):
        provider, handle, _, _ = running_provider(tmp_path, [Process(out=forged, code=code)], monkeypatch)
        if expected is None:  # no line at all and ssh's own exit: the VM is unreachable
            with pytest.raises(WorkspaceUnavailable):
                await provider.run(handle, ["true"], timeout=30)
            continue
        outcome = await provider.run(handle, ["true"], timeout=30)
        assert (outcome.exit_code, outcome.killed, outcome.stdout) == (None, "error", forged)


async def test_a_timeout_and_a_cancel_kill_the_unit(tmp_path, monkeypatch):
    killed: list[str] = []
    slow = Process(hold=True)
    provider, handle, _, running = running_provider(tmp_path, [slow], monkeypatch, killed)
    running.append(slow)
    started = time.monotonic()
    outcome = await provider.run(handle, ["sleep", "30"], timeout=0.3)
    assert (outcome.exit_code, outcome.killed) == (None, "timeout") and time.monotonic() - started < 5
    assert len(killed) == 1, "the unit was not killed"
    second = Process(hold=True)
    provider._spaces["w1"].running.clear()
    running.append(second)

    async def spawn(args):
        return second

    provider._spawn = spawn
    task = asyncio.ensure_future(provider.run(handle, ["sleep", "30"], timeout=30, command_id="c1"))
    await asyncio.sleep(0.2)
    await provider.kill(handle, "c1")
    outcome = await asyncio.wait_for(task, 5)
    assert (outcome.exit_code, outcome.killed) == (None, "cancelled")
    assert len(killed) >= 2


async def test_a_unit_not_shown_gone_is_never_reported_killed(tmp_path, monkeypatch):
    """F4: the kill failing is the call's failure, as Docker's is; the cleanup tries once more."""
    tries: list[str] = []
    slow = Process(hold=True)
    provider, handle, _, _ = running_provider(tmp_path, [slow], monkeypatch)

    async def failing(space, unit, deadline):
        tries.append(unit)
        slow.kill()
        raise WorkspaceUnavailable("the command's unit could not be shown gone (exit 1)")

    provider._kill_unit = failing
    with pytest.raises(WorkspaceUnavailable) as raised:
        await provider.run(handle, ["sleep", "30"], timeout=0.3)
    assert str(raised.value) == "the command's unit could not be shown gone (exit 1)"
    assert len(tries) == 2 and len(set(tries)) == 1


async def test_a_removal_is_the_kill_of_what_runs_in_its_vm(tmp_path, monkeypatch):
    """The contract's removal kills what runs: the unit's own kill may find the VM already gone, and
    the command is cancelled once the VM is destroyed -- an error when it could not be."""
    for destroyed in (True, False):
        slow = Process(hold=True)
        provider, handle, _, _ = running_provider(tmp_path, [slow], monkeypatch)
        stand = Stand([(["unregistervm"], (0, b"", b"") if destroyed else (1, b"locked", b""))])
        provider._call = stand

        async def gone(space, unit, deadline):
            slow.kill()
            raise WorkspaceUnavailable("the command's unit could not be shown gone (exit 255)")

        provider._kill_unit = gone
        monkeypatch.setattr(vb, "_REMOVE_ATTEMPTS", 1)  # a VM that cannot go fails in one try
        task = asyncio.ensure_future(provider.run(handle, ["sleep", "30"], timeout=60, command_id="c1"))
        await asyncio.sleep(0.1)
        assert "c1" in provider._spaces["w1"].running
        if destroyed:
            await provider.remove(handle)
            outcome = await asyncio.wait_for(task, 5)
            assert (outcome.exit_code, outcome.killed) == (None, "cancelled")
        else:
            with pytest.raises(WorkspaceUnavailable):
                await provider.remove(handle)
            with pytest.raises(WorkspaceUnavailable) as raised:
                await asyncio.wait_for(task, 5)
            assert str(raised.value) == "the command's unit could not be shown gone (exit 255)"
        monkeypatch.undo()


async def test_an_argv0_holding_an_equals_sign_is_not_found_and_runs_nothing(tmp_path, monkeypatch):
    """F8: `env` would take `A=b` for a variable and print the environment."""
    provider, handle, spawned, _ = running_provider(tmp_path, [], monkeypatch)
    outcome = await provider.run(handle, ["A=b", "x"], timeout=30)
    assert (outcome.exit_code, outcome.stderr, spawned) == (127, b"command not found\n", [])


async def test_a_kill_shows_the_unit_gone_and_removes_its_files(tmp_path):
    """F10: a command whose ssh died never runs its own `rm`; the kill does it."""
    stand = Stand()
    provider = provider_with(stand, tmp_path)
    await provider._kill_unit(vb._Space(vb.WorkspaceHandle("w", spec()), 40001), "agentsdk-u1",
                              time.monotonic() + 15)
    [remote] = [c[-1] for c in stand.calls]
    assert remote.startswith("systemctl kill --signal=SIGKILL agentsdk-u1.service")
    assert ("is-active --quiet agentsdk-u1.service || { rm -f /run/agentsdk/agentsdk-u1.env "
            "/run/agentsdk/agentsdk-u1.service.result; exit 0; }") in remote


async def test_an_export_names_its_path_after_double_dash_and_stops_past_the_bound(tmp_path, monkeypatch):
    """F2, F9: `-x` is a name to tar; a transfer too big is cut one byte past the bound."""
    trailer = f"\n@@agentsdk-vm {NONCE} success exited 0 1\n".encode()
    provider, handle, spawned, _ = running_provider(tmp_path, [Process(out=trailer)], monkeypatch)
    with pytest.raises(ValueError):  # the stand-in's empty stream is no tar; the command is the point
        await provider.export(handle, "-x")
    script = spawned[0][-1]
    assert "set -o pipefail;" in script and 'tar -cf - -- "$n" | head -c "$2"' in script
    assert f" bash -x {vb.MAX_TRANSFER_BYTES + 1}; " in script  # the path, then the bound plus one


# =================================================================================================
# The setup bound is the provider's (FR-227)
# =================================================================================================


def test_the_setup_bound_is_the_providers(tmp_path):
    store = InMemoryWorkspaceStore()
    assert manager.WorkspaceManager(FakeProvider(), lambda: store, 1).setup_seconds == SETUP_SECONDS == 120.0
    vm = manager.WorkspaceManager(VirtualBoxProvider("agentsdk-vm", tmp_path / "k"), lambda: store, 1)
    assert vm.setup_seconds == 300.0
    expected = 300.0 + 2 * MEASURE_SECONDS + spec().max_command_seconds + 30.0
    tools = workspace_tools(None, spec(), NAMES, vm.setup_seconds)
    assert {t.spec.timeout_seconds for t in tools} == {expected}
    assert {t.spec.timeout_seconds for t in workspace_tools(None, spec(), NAMES)} == {expected - 180.0}


async def test_a_creation_slower_than_the_providers_bound_is_not_ready(tmp_path):
    class Slow(FakeProvider):
        setup_seconds = 0.2

        async def create(self, spec, labels):
            await asyncio.sleep(30)

    store = InMemoryWorkspaceStore()
    spaces = manager.WorkspaceManager(Slow(), lambda: store, max_concurrent=1)

    async def emit(kind, payload):
        return None

    async def call(function, *args):
        return await asyncio.to_thread(function, *args)

    binding = spaces.for_run(spec(image="python@sha256:" + DIGEST), "SYN-m71", "p-m71", "run-1", emit, call)
    started = time.monotonic()
    with pytest.raises(WorkspaceUnavailable) as raised:
        await binding.ensure()
    assert time.monotonic() - started < 5
    assert "0.2 s" in str(raised.value)


# =================================================================================================
# Example 54 offline (FR-228)
# =================================================================================================


def test_example_54_runs_offline():
    done = subprocess.run([sys.executable, str(REPO / "scripts" / "54_vm_workspace.py"), "--offline"],
                          capture_output=True, text=True, timeout=300, cwd=REPO)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "[FAIL]" not in done.stdout and "[PASS]" in done.stdout, done.stdout


# =================================================================================================
# AC-128 live, against VirtualBox and a built template (marked vm)
# =================================================================================================

VM_HOME = Path(os.environ.get("AGENTSDK_VM_HOME", Path.home() / ".agentsdk" / "vm"))
VM_WORDS = Vocabulary(
    say=lambda t: ["echo", t], fail=lambda c: ["sh", "-c", f"echo failed >&2; exit {c}"],
    nap=lambda s: ["sleep", str(s)], fill=lambda p, n: ["sh", "-c", f"head -c {n} /dev/zero > {p}"],
    flood=lambda n: ["head", "-c", str(n), "/dev/zero"], show=lambda p: ["cat", p], echo_stdin=lambda: ["cat"],
    environ=lambda: ["env"], unknown=["no-such-command-xyz"])


def _vm_image() -> str:
    """The template's reference; a vm test fails, never skips, when there is none (a gate that
    skips every test proves nothing)."""
    image = VM_HOME / "image.txt"
    if not image.exists():
        pytest.fail(f"no template: run scripts/vm/build_template.py (looked for {image})")
    return image.read_text().strip()


def _provider() -> VirtualBoxProvider:
    return VirtualBoxProvider(_vm_image().partition("@")[0], VM_HOME / "id_ed25519")


def _vms() -> dict[str, str]:
    out = subprocess.run([vb._vboxmanage(), "list", "vms"], capture_output=True, text=True, timeout=60).stdout
    return {line.split('" {')[0].strip('"'): line for line in out.splitlines() if line.strip()}


@pytest.fixture
def vbox():
    before = set(_vms())
    yield
    left = [name for name in set(_vms()) - before if name.startswith(vb.PREFIX)]
    for name in left:
        subprocess.run([vb._vboxmanage(), "controlvm", name, "poweroff"], capture_output=True, timeout=120)
        subprocess.run([vb._vboxmanage(), "unregistervm", name, "--delete"], capture_output=True, timeout=120)
    assert left == [], f"left behind by the provider: {left}"


@pytest.mark.vm
@pytest.mark.parametrize("name", sorted(CONTRACT))
async def test_the_contract_holds_on_virtualbox(vbox, name):
    await CONTRACT[name](_provider(), VM_WORDS, spec(image=_vm_image(), max_output_bytes=65536,
                                                      env={"WS_GREETING": SECRET}))


@pytest.mark.vm
async def test_the_sandbox_seen_from_inside_a_command(vbox):
    s = spec(image=_vm_image(), memory_bytes=256 * 2**20, cpus=0.5, pids=64, tmp_bytes=8 * 2**20)
    provider = _provider()
    handle = await provider.create(s, {"agentsdk.tenant": "SYN-m71"})
    try:
        probe = ("id -un; id -u; ls /sys/class/net | tr '\\n' ' '; echo; touch /etc/x 2>/dev/null; echo root=$?; "
                 "echo t > /tmp/t && echo tmp=ok; touch /workspace/mine; echo workspace=$?; "
                 "timeout 3 bash -c '</dev/tcp/10.0.2.2/5432' 2>/dev/null; echo host=$?; "
                 "timeout 3 bash -c '</dev/tcp/1.1.1.1/443' 2>/dev/null; echo public=$?; "
                 "sudo -n true 2>/dev/null; echo sudo=$?; grep NoNewPrivs /proc/self/status; "
                 "c=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup); "  # the unit's own cgroup
                 "cat $c/memory.max $c/memory.swap.max $c/pids.max $c/cpu.max; ls /proc | grep -c '^[0-9]'")
        outcome = await provider.run(handle, ["bash", "-c", probe], timeout=60)
        lines = outcome.stdout.decode().splitlines()
        assert outcome.exit_code == 0, outcome
        assert lines[0:2] == ["agent", "1500"], lines
        assert lines[2].split() == ["lo"], lines[2]
        assert lines[3:6] == ["root=1", "tmp=ok", "workspace=0"], lines
        assert lines[6] != "host=0" and lines[7] != "public=0", lines
        assert lines[8] != "sudo=0", lines
        assert lines[9].split() == ["NoNewPrivs:", "1"], lines[9]
        assert lines[10:14] == [str(256 * 2**20), "0", "64", "50000 100000"], lines
        assert int(lines[14]) < 10, "the command sees processes other than its own"
    finally:
        await provider.remove(handle)


@pytest.mark.vm
async def test_the_bounds_and_the_total_kill(vbox):
    s = spec(image=_vm_image(), memory_bytes=128 * 2**20, pids=32)
    provider = _provider()
    handle = await provider.create(s, {"agentsdk.tenant": "SYN-m71"})
    try:
        hog = await provider.run(handle, ["python3", "-c", "b=[]\nfor i in range(64): b.append(bytearray(8*2**20))"],
                                 timeout=60)
        assert (hog.exit_code, hog.killed, hog.limit) == (None, "limit", "memory_bytes"), hog
        forks = ("import os,time\nn=0\nfor i in range(128):\n try:\n  pid=os.fork()\n except OSError: break\n"
                 " if pid==0: time.sleep(5); os._exit(0)\n n+=1\nprint(n)")
        bomb = await provider.run(handle, ["python3", "-c", forks], timeout=60)
        assert bomb.exit_code == 0 and int(bomb.stdout) < 32, bomb
        stubborn = ["sh", "-c", "trap '' TERM; setsid sh -c \"trap '' TERM; sleep 300\" & sleep 300"]
        timed = await provider.run(handle, stubborn, timeout=2)
        assert timed.killed == "timeout", timed
        running = asyncio.ensure_future(provider.run(handle, stubborn, timeout=60, command_id="c-stub"))
        await asyncio.sleep(3)
        await provider.kill(handle, "c-stub")
        assert (await asyncio.wait_for(running, 30)).killed == "cancelled"
        left = await provider.run(handle, ["sh", "-c", "ps -u agent -o comm= | grep -c sleep"], timeout=30)
        assert left.stdout.strip() == b"0", left  # nothing outlived either kill
        assert hog.cpu_seconds > 0
    finally:
        await provider.remove(handle)


@pytest.mark.vm
async def test_an_env_value_reaches_the_command_and_no_command_line(vbox):
    provider = _provider()
    value = 'q"$x`y\\z ' + SECRET
    handle = await provider.create(spec(image=_vm_image(), env={"WS_TOKEN": value}), {"agentsdk.tenant": "SYN-m71"})
    seen: list[list[str]] = []
    spawn = provider._spawn

    async def watched(args):
        seen.append(list(args))
        return await spawn(args)

    provider._spawn = watched
    try:
        shown = await provider.run(handle, ["sh", "-c", 'printf %s "$WS_TOKEN"'], timeout=30)
        assert shown.stdout.decode() == value
        # While a command runs, root's view of every command line in the VM holds no value.
        running = asyncio.ensure_future(provider.run(handle, ["sleep", "20"], timeout=60, command_id="c-env"))
        await asyncio.sleep(3)
        space = provider._spaces[handle.workspace_id]
        code, out, _ = await provider._call(provider._ssh_args(space.port, "ps -eo args"))
        await provider.kill(handle, "c-env")
        await running
        assert code == 0 and b"sleep 20" in out and SECRET.encode() not in out
        assert seen and not any(SECRET in arg for args in seen for arg in args)
    finally:
        await provider.remove(handle)


@pytest.mark.vm
async def test_the_argv_arrives_as_given_and_odd_names_and_signals_are_reported(vbox):
    """Review F1, F2, F3 on a real VM: no `$` of the argv is systemd's to expand; a file named `-x`
    exports; a signal past the common ones is 128 plus its number."""
    import io
    import tarfile

    provider = _provider()
    handle = await provider.create(spec(image=_vm_image()), {"agentsdk.tenant": "SYN-m71"})
    try:
        literal = ["$(id)", "$HOME", "$$", "${HOME}", "$?", "a$b", "%n", "%h"]
        outcome = await provider.run(handle, ["printf", "[%s]", *literal], timeout=60)
        assert outcome.stdout.decode() == "".join(f"[{a}]" for a in literal), outcome
        outcome = await provider.run(handle, ["sh", "-c", "printf x > ./-x"], timeout=60)
        assert outcome.exit_code == 0, outcome
        with tarfile.open(fileobj=io.BytesIO(await provider.export(handle, "-x"))) as tar:
            assert [(m.name, tar.extractfile(m).read()) for m in tar.getmembers()] == [("-x", b"x")]
        outcome = await provider.run(handle, ["python3", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGSYS)"],
                                     timeout=60)
        assert (outcome.exit_code, outcome.killed) == (128 + 31, None), outcome
    finally:
        await provider.remove(handle)


@pytest.mark.vm
async def test_aclose_and_reaping_leave_no_labelled_vm_and_touch_no_other(vbox):
    from agentsdk import Runner

    before = _vms()
    others = {name: line for name, line in before.items() if not name.startswith(vb.PREFIX)}
    provider = _provider()
    # A VM left by a dead Runner: its owner label names this host and a process that is gone.
    dead = await provider.create(spec(image=_vm_image()), {
        "agentsdk.tenant": "SYN-m71", "agentsdk.project": "p-m71",
        "agentsdk.owner": f"{__import__('socket').gethostname()}:999999:1", "agentsdk.runner": "gone"})
    class Unused:  # a Runner needs a model; reaping and closing never call it
        async def send(self, request):
            raise AssertionError("no model call is expected")

    runner = Runner({"m": Unused()}, workspace_provider=_provider())
    try:
        await runner._workspaces.reap()
        assert vb.vm_name(dead.workspace_id) not in _vms(), "the dead Runner's VM was not reaped"
    finally:
        await runner.aclose()
        if vb.vm_name(dead.workspace_id) in _vms():
            await provider.remove(dead)
    after = _vms()
    assert {n: line for n, line in after.items() if not n.startswith(vb.PREFIX)} == others


@pytest.mark.vm
def test_example_54_runs_on_virtualbox(vbox):
    _vm_image()
    done = subprocess.run([sys.executable, str(REPO / "scripts" / "54_vm_workspace.py"), "--scripted"],
                          capture_output=True,
                          text=True, timeout=1800, cwd=REPO)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "[FAIL]" not in done.stdout and "[SKIP]" not in done.stdout and "[PASS]" in done.stdout, done.stdout
