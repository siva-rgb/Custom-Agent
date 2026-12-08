"""VirtualBoxProvider (FR-222 to FR-227, M71): each workspace its own VirtualBox VM.

A workspace is a linked clone of a template's `base` snapshot, started headless and reached over
key-only SSH on a local port its NAT forwards, the template's host key pinned (P6-D52, P6-D55).
Each command is its own transient systemd unit inside the VM, hardened as P6-D54 fixes and never
configurable down, so a run's commands are behind a kernel of their own and, within it, behind a
sandbox of their own: no network but `lo`, a read-only system, the user `agent`, bounded memory,
processes and CPU. A timeout or a cancel kills the unit, which kills every process in it.

Files cross only as tar streams, checked on the host as DockerProvider checks them (P5-D8); the
VM's own tar packs and unpacks them inside a hardened unit. A `WorkspaceSpec.env` value reaches a
command only through a root-only file written from SSH's stdin, never on a command line (P6-D55).

Every `VBoxManage` and `ssh` call is an `asyncio` subprocess with an argument list, never a shell on
the host; the remote command line is built here with `shlex.quote`. Imports only the standard
library (NFR-71).

A snapshot (M74, P6-D64) is a file on the host written by one VM's tar and read only by another's:
the host keeps its bytes and never unpacks them. A sandboxed MCP server (P6-D66) runs in a VM of its
own as a hardened unit, its stdio the SSH session's.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import time
import uuid
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..errors import WorkspaceRefused, WorkspaceUnavailable
from ..handle import through
from . import (_REMOVE_ATTEMPTS, SNAPSHOT_SECONDS, CommandOutcome, ServerLaunch, SnapshotHandle, WorkspaceHandle,
               WorkspaceSpec, charged)
from . import egress, normal_path
from .docker import (_LIST, _READ, MAX_TRANSFER_BYTES, TAIL_BYTES, _Kept, _labelled, _recorded, _too_long,
                     import_tar, read_reports, read_tar, ready_refusal)

MOUNT = "/workspace"
USER = "agent"  # uid 1500 in the template, no sudo (FR-222)
PREFIX = "agentsdk-ws-"  # every clone's name; P6-D56
SNAPSHOT = "base"  # the template's snapshot every clone is linked to
LABELS_KEY = "agentsdk/labels"  # FR-151's labels, as one JSON document of the VM's extradata
DIGEST_KEY = "agentsdk/digest"  # the template's base disk's SHA-256, written by FR-222
SETUP_SECONDS = 300.0  # P6-D57: a VM boots in ~65 s here, slower when several boot at once
_HEADROOM = 512 * 2**20  # the VM's own memory beside a command's `memory_bytes` (FR-223)
_CLI_SECONDS = 60.0
_KILL_SECONDS = 8.0  # inside the manager's 10 s bound, as DockerProvider's
_SSH_TRY_SECONDS = 15.0
_BOOT_SECONDS = 150.0  # one boot's wait for SSH; two of them fill SETUP_SECONDS
_BOOTS = 2
_BACKSTOP_SECONDS = 30  # a unit's RuntimeMaxSec past its timeout: it ends even if the host is gone
_STATE = "/run/agentsdk"  # root-only, inside the VM: env files, results, the post-stop script
_BLOCK = 4096  # what `du` counts an empty /workspace as: the folder itself
MARK = "@@agentsdk-vm"
# Run by each unit's ExecStopPost with full privileges once the command has ended, as root writes
# it: how the unit ended and its CPU time, read by the host from the line after the command's
# output. $1 is the unit's full name.
_POST = ('#!/bin/sh\nprintf \'%s %s %s %s\\n\' "$SERVICE_RESULT" "$EXIT_CODE" "$EXIT_STATUS" '
         '"$(systemctl show -P CPUUsageNSec "$1")" > "' + _STATE + '/$1.result"\n')
# Linux x86-64's signals by the names systemd reports, and its real-time ones as RTMIN+n / RTMAX-n.
_SIGNALS = {name: number for number, name in enumerate(
    ("HUP INT QUIT ILL TRAP ABRT BUS FPE KILL USR1 SEGV USR2 PIPE ALRM TERM STKFLT CHLD CONT STOP TSTP "
     "TTIN TTOU URG XCPU XFSZ VTALRM PROF WINCH IO PWR SYS").split(), start=1)}
_SIGNALS.update({"RTMIN": 34, "RTMAX": 64, **{f"RTMIN+{n}": 34 + n for n in range(1, 30)},
                 **{f"RTMAX-{n}": 64 - n for n in range(1, 30)}})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# FR-230, P6-D60: the egress proxy, a unit of its own inside the VM, its program written here.
PROXY_UNIT = "agentsdk-proxy.service"
_PROXY_DIR = "/run/agentsdk-proxy"
PROXY_PROPERTIES = ("DynamicUser=yes", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                    "PrivateDevices=yes", "PrivateTmp=yes", f"MemoryMax={64 * 2**20}", "MemorySwapMax=0",
                    "TasksMax=32", "CPUQuota=50%")
_AGENT_UID = 1500  # user `agent`, FR-222
# P6-D61: user `agent` reaches the proxy's port on loopback, and sends nothing else, IPv4 or IPv6.
NFT_RULES = (
    "table inet agentsdk {\n"
    "  chain out {\n"
    "    type filter hook output priority 0; policy accept;\n"
    f"    meta skuid {_AGENT_UID} ip daddr 127.0.0.1 tcp dport {egress.PORT} accept\n"
    f"    meta skuid {_AGENT_UID} drop\n"
    "  }\n"
    "}\n"
)
# P6-D65: a snapshot id that names a file and nothing else: no separator, no `..`, no leading dot.
_SNAPSHOT_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\Z")
# P6-D65: packed by the VM's own tar as user `agent`, cut one byte past the bound it is given.
SNAPSHOT_PACK = 'set -o pipefail; tar -C /workspace -cf - . | head -c "$1"'
SNAPSHOT_UNPACK = ["tar", "-C", MOUNT, "-xpf", "-"]
SERVER_PREFIX = "agentsdk-srv-"  # P6-D66: each sandboxed server's unit


def vm_name(workspace_id: str) -> str:
    return f"{PREFIX}{workspace_id}"


def env_refusal(env: Mapping[str, str]) -> str | None:
    """Why `env` cannot reach a VM command, naming the variable, never its value; or None. A value
    is one line of a systemd environment file, so it holds no line break, and a name is a shell
    variable's."""
    for name, value in env.items():
        if not _ENV_NAME.match(name):
            return f"WorkspaceSpec.env names {name!r}, which is not a variable name a VM workspace can pass"
        if "\n" in value or "\r" in value:
            return f"WorkspaceSpec.env[{name!r}] holds a line break, which a VM workspace cannot pass"
    return None


def env_file(env: Mapping[str, str]) -> bytes:
    """`env` as a systemd environment file: each value double-quoted, its backslashes, quotes,
    dollars and backquotes escaped, so it reaches the command exactly. Refuses what `env_refusal`
    refuses, so no name or value can add a line of its own."""
    if (why := env_refusal(env)) is not None:
        raise ValueError(why)
    lines = []
    for name, value in sorted(env.items()):
        quoted = "".join("\\" + ch if ch in '\\"$`' else ch for ch in value)
        lines.append(f'{name}="{quoted}"\n')
    return "".join(lines).encode("utf-8")


def unit_properties(spec: WorkspaceSpec, timeout: float | None) -> list[str]:
    """P6-D54: every command unit's sandbox, exactly these; nothing a model or a spec can reach adds
    to them or takes one away. `RuntimeMaxSec` is a backstop past the command's own timeout, so a
    unit whose host went away still ends; a sandboxed server has none (P6-D66). With egress the unit
    shares the VM's network, filtered to its loopback, where the proxy is (P6-D61); the VM's
    nftables table narrows that to the proxy."""
    network = ["IPAddressDeny=any", "IPAddressAllow=127.0.0.1"] if spec.egress else ["PrivateNetwork=yes"]
    return [
        f"User={USER}", f"Group={USER}", f"WorkingDirectory={MOUNT}",
        *network, "NoNewPrivileges=yes", "CapabilityBoundingSet=",
        "ProtectSystem=strict", f"ReadWritePaths={MOUNT}", "ProtectHome=yes",
        f"TemporaryFileSystem=/tmp:size={spec.tmp_bytes},mode=1777",
        "PrivateDevices=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
        "ProtectProc=invisible",
        f"MemoryMax={spec.memory_bytes}", "MemorySwapMax=0", f"TasksMax={spec.pids}",
        f"CPUQuota={max(1, round(spec.cpus * 100))}%", "CPUAccounting=yes",
        *([] if timeout is None else [f"RuntimeMaxSec={math.ceil(timeout) + _BACKSTOP_SECONDS}"]),
    ]


def command_script(spec: WorkspaceSpec, unit: str, argv: list[str], nonce: str, env_bytes: int,
                   timeout: float) -> str:
    """The remote command, run by root's shell in the VM: the environment file taken off the front
    of stdin (exactly `env_bytes`, byte by byte, so none of the command's stdin is read), the
    post-stop script written, the command run as its own unit under `env`, as Docker runs it (an
    unknown program exits 127), then one line after its output carrying the nonce, the unit's ending
    and its CPU time. Only the host and root know the nonce: `ProtectProc=invisible` hides root's
    processes from the command, and `_STATE` is root's alone."""
    q = shlex.quote
    env_path, result = f"{_STATE}/{unit}.env", f"{_STATE}/{unit}.service.result"
    props = [arg for prop in unit_properties(spec, timeout) for arg in ("-p", prop)]
    # Read by sh, not executed: Ubuntu mounts /run noexec. The unit named, not `%n`: a transient
    # unit's command expands no specifiers.
    props += ["-p", f"ExecStopPost=+/bin/sh {_STATE}/post {unit}.service"]
    if env_bytes:
        props += ["-p", f"EnvironmentFile={env_path}"]
    # `--expand-environment=no`: the argv reaches the command as given, as Docker passes it, never a
    # `$NAME` of it replaced by systemd (review F1).
    run = ["systemd-run", "--quiet", "--wait", "--pipe", "--expand-environment=no", f"--unit={unit}", *props, "--",
           "/usr/bin/env", "--", *argv]
    return "; ".join([
        f"umask 077; mkdir -p -m 0700 {_STATE}",
        # Written aside and moved into place, so a command ending meanwhile never runs half a script.
        f"printf %s {q(_POST)} > {_STATE}/post.{unit} && mv -f {_STATE}/post.{unit} {_STATE}/post",
        *([f"dd bs=1 count={env_bytes} of={env_path} status=none"] if env_bytes else []),
        " ".join(q(arg) for arg in run),
        f"r=$(cat {result} 2>/dev/null); rm -f {result} {env_path}",
        f"printf '\\n%s %s %s\\n' {MARK} {nonce} \"$r\"",
    ])


def server_env_script(unit: str) -> str:
    """P6-D66, run by root: a server's environment file written from stdin, root's alone."""
    return f"umask 077; mkdir -p -m 0700 {_STATE} && cat > {_STATE}/{unit}.env"


def server_script(spec: WorkspaceSpec, unit: str, command: str, args: list[str], has_env: bool) -> str:
    """P6-D66, run by root's shell in the VM: every earlier server's unit killed and shown gone -- a
    crash's restart (FR-125) -- then the server run as its own unit with every P6-D54 property but
    `RuntimeMaxSec`, its stdio the session's, its environment file removed when it stops."""
    q = shlex.quote
    env_path = f"{_STATE}/{unit}.env"
    props = [arg for prop in unit_properties(spec, None) for arg in ("-p", prop)]
    props += ["-p", f"ExecStopPost=+/bin/rm -f {env_path}"]
    if has_env:
        props += ["-p", f"EnvironmentFile={env_path}"]
    run = ["systemd-run", "--quiet", "--wait", "--pipe", "--expand-environment=no", f"--unit={unit}", *props, "--",
           "/usr/bin/env", "--", command, *args]
    earlier = f"'{SERVER_PREFIX}*.service'"
    return "; ".join([
        f"systemctl kill --signal=SIGKILL {earlier} 2>/dev/null",
        f"for i in $(seq 50); do systemctl list-units --plain --no-legend --state=active {earlier} | grep -q . "
        f"|| break; sleep 0.1; done",
        f"systemctl reset-failed {earlier} 2>/dev/null",
        "exec " + " ".join(q(arg) for arg in run),
    ])


def egress_setup_script() -> str:
    """FR-230, run by root: the nftables table of P6-D61 made afresh, then the proxy's program taken
    from stdin -- never the command line, whose quotes the Windows side mangles (M73's study) --
    readable by the proxy's dynamic user."""
    q = shlex.quote
    return " && ".join([
        "{ nft delete table inet agentsdk 2>/dev/null; true; }",
        f"printf %s {q(NFT_RULES)} | nft -f -",
        f"mkdir -p -m 0755 {_PROXY_DIR}",
        f"cat > {_PROXY_DIR}/proxy.py.new",
        f"chmod 0644 {_PROXY_DIR}/proxy.py.new",
        f"mv -f {_PROXY_DIR}/proxy.py.new {_PROXY_DIR}/proxy.py",
    ])


def proxy_script(spec: WorkspaceSpec, max_connections: int) -> str:
    """FR-230, P6-D60, P6-D62, run by root: a proxy unit a dead process left stopped first, then the
    proxy run as its own unit for as long as the session lasts, its reports on the session's stdout.
    It listens on the VM's loopback alone: FR-161's `listen` setting, which egress.py leaves
    unexplained because DockerProvider carries its whole source on a command line ~40 characters
    under its test's margin (tests/test_egress.py, r1 F5)."""
    config = json.dumps({"allow": list(spec.egress), "port": egress.PORT, "listen": "127.0.0.1",
                         "max_connections": max_connections}, separators=(",", ":"))
    props = [arg for prop in PROXY_PROPERTIES for arg in ("-p", prop)]
    run = ["systemd-run", "--quiet", "--wait", "--pipe", f"--unit={PROXY_UNIT}", *props, "--",
           "python3", f"{_PROXY_DIR}/proxy.py", config]
    return "; ".join([
        f"systemctl stop {PROXY_UNIT} 2>/dev/null",
        f"systemctl reset-failed {PROXY_UNIT} 2>/dev/null",
        "exec " + " ".join(shlex.quote(arg) for arg in run),
    ])


def settings_args(spec: WorkspaceSpec, port: int) -> list[str]:
    """FR-223: the clone's memory (a command's bound plus the VM's own), its CPUs (`cpus` rounded
    up; the unit's quota is the bound) and its SSH port, forwarded from the host's loopback only."""
    memory = math.ceil((spec.memory_bytes + _HEADROOM) / 2**20)
    return ["--memory", str(memory), "--cpus", str(max(1, math.ceil(spec.cpus))),
            "--natpf1", f"ssh,tcp,127.0.0.1,{port},,22"]


def clone_args(template: str, name: str) -> list[str]:
    """P6-D52: linked to the template's snapshot, keeping its MAC addresses, which its netplan
    matches (the study: a clone with new ones has no network)."""
    return ["clonevm", template, "--snapshot", SNAPSHOT, "--options", "link,keepallmacs", "--name", name,
            "--register"]


@dataclass(frozen=True)
class Ending:
    """How a unit ended, read from the line after its output."""

    exit_code: int | None
    killed: str | None
    cpu_seconds: float | None


def ending(line: str) -> Ending:
    """The unit's `SERVICE_RESULT EXIT_CODE EXIT_STATUS CPUUsageNSec`, as `_POST` writes them: an
    exit is its status; a signal 128 plus its number, as a shell reports it; `oom-kill` the memory
    bound; `timeout` the backstop; anything else, or nothing, an error."""
    parts = line.split()
    if len(parts) != 4:
        return Ending(None, "error", None)
    result, code, status, nsec = parts
    cpu = int(nsec) / 1e9 if nsec.isdigit() else None
    if result == "oom-kill":
        return Ending(None, "limit", cpu)
    if result == "timeout":
        return Ending(None, "timeout", cpu)
    if code == "exited" and status.isdigit():
        return Ending(int(status), None, cpu)
    if code in ("killed", "dumped") and status in _SIGNALS:
        return Ending(128 + _SIGNALS[status], None, cpu)
    return Ending(None, "error", cpu)


def _trailer(out: _Kept, nonce: str) -> str | None:
    """The line after the command's output when it carries `nonce`, taken off what the command
    printed; None when there is none, so a line the command printed itself is its own output."""
    found = re.search(rb"\n" + re.escape(f"{MARK} {nonce}".encode()) + rb" ?([^\n]*)\n\Z", out.tail)
    if found is None:
        return None
    out.count -= len(found[0])
    del out.data[out.count:]
    return found[1].decode("ascii", errors="replace")


def _free_port() -> int:
    """A loopback port nothing listens on now. Another process may take it before the VM does: the
    pinned host key then refuses whatever answers there (P6-D55)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _sweep(machines: Path) -> None:
    """Every clone's folder in `machines` holding nothing but logs. A removed VM's launcher writes
    VBoxHardening.log again as it exits, under load after the removal (M72: 49 folders in one run),
    so a removal takes those an earlier one left too. A folder with anything else -- settings, a
    disk, or nothing yet, as another process's clone begins -- is never touched."""
    for folder in machines.glob("agentsdk-ws-*"):
        files = [p for p in folder.rglob("*") if p.is_file()]
        if files and all(p.parent == folder / "Logs" for p in files):
            shutil.rmtree(folder, ignore_errors=True)


def _vboxmanage() -> str | None:
    found = shutil.which("VBoxManage")
    if found:
        return found
    for root in (os.environ.get("VBOX_MSI_INSTALL_PATH"), os.environ.get("VBOX_INSTALL_PATH"),
                 r"C:\Program Files\Oracle\VirtualBox"):
        if root and os.path.isfile(os.path.join(root, "VBoxManage.exe")):
            return os.path.join(root, "VBoxManage.exe")
    return None


@dataclass
class _Command:
    unit: str
    kill: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Space:
    handle: WorkspaceHandle
    port: int
    # NFR-39: each running command is held by its own call alone, as DockerProvider's.
    running: weakref.WeakValueDictionary[str, _Command] = field(default_factory=weakref.WeakValueDictionary)
    # Set by `remove`: resolves True once the VM is destroyed -- every command in it with it.
    removing: asyncio.Future | None = None
    # FR-230, with egress: the SSH session the proxy runs under, the task reading its reports, each
    # running command's token, who is told of the reports, and whether a stop was asked.
    proxy: asyncio.subprocess.Process | None = None
    reader: asyncio.Task[None] | None = None
    tokens: dict[str, str] = field(default_factory=dict)
    watcher: Any = None
    stopping: bool = False
    noise: asyncio.Task[None] | None = None  # its stderr, drained so the session never stalls


@dataclass(frozen=True)
class _Ended:
    exit_code: int | None
    stdout: _Kept
    stderr: _Kept
    killed: str | None
    cpu_seconds: float | None = None


class _Spooled(_Kept):
    """P6-D65: a stream written to `file` as it comes, counted, and of it only its tail kept in
    memory, where the unit's line is read from."""

    def __init__(self, file: Any) -> None:
        super().__init__(0)
        self.file = file

    async def drain(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(_READ):
            self.count += len(chunk)
            self.file.write(chunk)
            self.tail = (self.tail + chunk)[-TAIL_BYTES:]


def snapshot_refusal(snapshot_id: str) -> str | None:
    """P6-D65: why `snapshot_id` cannot name a snapshot's file, or None."""
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID.match(snapshot_id):
        return f"snapshot id {snapshot_id!r} is not a plain name"
    return None


class VirtualBoxProvider:
    """FR-223: workspaces as VirtualBox VMs, linked clones of `template`, each command a hardened
    systemd unit inside one. `key_path` is the private key FR-222 made; the known-hosts file holding
    the template's host key is beside it, `known_hosts`. Snapshots are kept in `snapshot_dir`,
    `snapshots` beside the key unless named (P6-D64)."""

    name = "virtualbox"
    setup_seconds = SETUP_SECONDS  # FR-227

    def __init__(self, template: str, key_path: str | os.PathLike[str], *, vboxmanage: str | None = None,
                 ssh: str = "ssh", max_connections: int = egress.MAX_CONNECTIONS,
                 snapshot_dir: str | os.PathLike[str] | None = None) -> None:
        self._template = template
        self._max_connections = max_connections  # each proxy's, as DockerProvider's (FR-230)
        self._key = str(Path(key_path))
        self._known_hosts = str(Path(key_path).with_name("known_hosts"))
        self._snapshots = Path(snapshot_dir) if snapshot_dir is not None else Path(key_path).with_name("snapshots")
        self._vboxmanage_path = vboxmanage
        self._ssh_name = ssh
        self._spaces: dict[str, _Space] = {}
        self._cloning = asyncio.Lock()
        self._starting = asyncio.Lock()

    # --- subprocesses ----------------------------------------------------------------------------

    def _vbox(self) -> str:
        found = self._vboxmanage_path or _vboxmanage()
        if found is None:
            raise WorkspaceUnavailable("VBoxManage was not found")
        return found

    def _ssh_args(self, port: int, remote: str) -> list[str]:
        """P6-D55: key only, no user config, the template's host key pinned under its own alias."""
        ssh = shutil.which(self._ssh_name) or self._ssh_name
        return [ssh, "-F", "none", "-i", self._key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self._known_hosts}",
                "-o", f"HostKeyAlias={self._template}", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "-p", str(port), "root@127.0.0.1",
                remote]

    async def _spawn(self, args: list[str]) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except OSError as exc:
            raise WorkspaceUnavailable(f"{Path(args[0]).name} could not be started: {type(exc).__name__}") from None

    async def _call(self, args: list[str], *, stdin: bytes | None = None, timeout: float = _CLI_SECONDS,
                    keep: int = 2**20) -> tuple[int, bytes, bytes]:
        """One call that is not a command: its exit code and output, kept up to `keep`."""
        process = await self._spawn(args)
        out, err = _Kept(keep), _Kept(keep)

        async def talk() -> int:
            async def feed() -> None:
                with contextlib.suppress(OSError):
                    if stdin:
                        process.stdin.write(stdin)
                        await process.stdin.drain()
                    process.stdin.close()

            await asyncio.gather(feed(), out.drain(process.stdout), err.drain(process.stderr))
            return await process.wait()

        try:
            code = await asyncio.wait_for(talk(), timeout)
        except BaseException:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await through(process.wait())
            raise
        return code, bytes(out.data), bytes(err.data)

    async def _manage(self, *args: str, timeout: float = _CLI_SECONDS) -> tuple[int, str]:
        code, out, err = await self._call([self._vbox(), *args], timeout=timeout)
        return code, (out + err).decode("utf-8", errors="replace")

    async def _extradata(self, vm: str, key: str) -> str | None:
        code, out = await self._manage("getextradata", vm, key)
        if code != 0 or not out.startswith("Value: "):
            return None
        return out[len("Value: "):].rstrip("\r\n")

    def _space(self, handle: WorkspaceHandle) -> _Space:
        space = self._spaces.get(handle.workspace_id)
        if space is None:
            raise WorkspaceUnavailable(f"workspace {handle.workspace_id} does not exist")
        return space

    # --- workspaces ------------------------------------------------------------------------------

    async def create(self, spec: WorkspaceSpec, labels: Mapping[str, str]) -> WorkspaceHandle:
        source = None
        if spec.from_snapshot is not None:  # FR-234: one that does not exist fails before a VM is made
            source = self._snapshot_tar(spec.from_snapshot)
            if not source.is_file() or not source.with_suffix(".json").is_file():
                raise WorkspaceUnavailable(f"snapshot {spec.from_snapshot} does not exist")
        refusal = env_refusal(spec.env)
        if refusal is not None:
            raise WorkspaceUnavailable(refusal)
        template, _, digest = spec.image.partition("@sha256:")
        if template != self._template:
            raise WorkspaceUnavailable(f"the spec's image names template {template!r}; this provider's is "
                                       f"{self._template!r}")
        recorded = await self._extradata(self._template, DIGEST_KEY)
        if recorded is None:
            raise WorkspaceUnavailable(f"template {self._template!r} does not exist or records no digest")
        if recorded != digest:
            raise WorkspaceUnavailable(f"the spec's digest is not template {self._template!r}'s")
        workspace_id = labels.get("agentsdk.workspace") or str(uuid.uuid4())
        record = {k: v for k, v in spec.record().items() if k not in ("env", "run_command_approval")}
        labels = {**labels, "agentsdk.workspace": workspace_id, "agentsdk.spec": json.dumps(record, sort_keys=True)}
        handle = WorkspaceHandle(workspace_id=workspace_id, spec=spec, labels=MappingProxyType(labels))
        name = vm_name(workspace_id)
        space = None
        try:
            for boot in range(_BOOTS):
                space = _Space(handle, await self._started(spec, name, labels))
                self._spaces[workspace_id] = space
                try:
                    # A guest can freeze while it boots (M72: one boot in about sixty, its heartbeat
                    # flatlined at 52 s), and nothing then ends the wait: it is bounded, and a
                    # fresh clone is booted once more.
                    await asyncio.wait_for(self._answering(space), _BOOT_SECONDS)
                    break
                except TimeoutError:
                    if boot == _BOOTS - 1:  # the last one is destroyed below
                        raise WorkspaceUnavailable(f"the VM did not answer over SSH within "
                                                   f"{_BOOT_SECONDS:.0f} s, {_BOOTS} times") from None
                    self._spaces.pop(workspace_id, None)
                    await through(self._destroy(name))
            if source is not None:
                await self._restore(space, source)
            if spec.egress:
                await self._start_proxy(space)
        except BaseException:
            # Destroyed from the clone's first moment, so a half-made, unlabelled one -- which
            # reaping cannot find -- goes too; one never made is "not found", and that is done (F6).
            self._spaces.pop(workspace_id, None)
            if space is not None:
                await through(self._stop_proxy(space))
            await through(self._destroy(name))
            raise
        return handle

    async def _started(self, spec: WorkspaceSpec, name: str, labels: Mapping[str, str]) -> int:
        """The template cloned, labelled, sized and powered on as `name`; its SSH port."""
        async with self._cloning:
            # The template is locked while one clone is made; another process's clone is waited
            # out by trying again.
            for attempt in range(_REMOVE_ATTEMPTS):
                code, out = await self._manage(*clone_args(self._template, name))
                if code == 0:
                    break
                await asyncio.sleep(1.0 * (attempt + 1))
        if code != 0:
            raise WorkspaceUnavailable(f"VBoxManage could not clone the template (exit {code})")
        # Labelled before it starts, so reaping finds it from here on (P6-D56).
        await self._checked("setextradata", name, LABELS_KEY, json.dumps(labels, sort_keys=True))
        port = _free_port()
        await self._checked("modifyvm", name, *settings_args(spec, port))
        # One VM powers on at a time: VirtualBox 7.0.8 under Hyper-V aborts a VM whose start
        # overlaps another's (its VM.cpp assertion `RT_VALID_PTR(pVM)`, seen in M72 one start in
        # three with three at once). startvm returns once the VM runs, past that window.
        # ponytail: per provider; two processes starting VMs at once can still meet it.
        async with self._starting:
            await self._checked("startvm", name, "--type", "headless")
        return port

    async def _checked(self, *args: str) -> None:
        code, _ = await self._manage(*args)
        if code != 0:
            raise WorkspaceUnavailable(f"VBoxManage {args[0]} failed (exit {code})")

    async def _answering(self, space: _Space) -> None:
        """Until the VM answers over SSH with the template's host key; the manager bounds the wait
        (FR-227). A host key that is not the template's ends it at once."""
        while True:
            try:
                code, _, err = await self._call(self._ssh_args(space.port, "true"), timeout=_SSH_TRY_SECONDS)
            except asyncio.TimeoutError:
                code, err = -1, b""
            if code == 0:
                return
            if b"Host key verification failed" in err or b"HOST IDENTIFICATION HAS CHANGED" in err:
                raise WorkspaceUnavailable("the VM's SSH host key is not the template's")
            if b"Permission denied" in err:  # sshd answered and refused the key: no wait mends that (F7)
                raise WorkspaceUnavailable("the VM refused the provider's SSH key")
            await asyncio.sleep(1.0)

    async def _destroy(self, name: str) -> None:
        """Powered off, then unregistered with its disk; tried again while its session lets go. Its
        folder goes too: `--delete` leaves its logs, a folder per workspace on the host (M72)."""
        await self._manage("controlvm", name, "poweroff")
        _, info = await self._manage("showvminfo", name, "--machinereadable")
        found = re.search(r'^CfgFile="([^"]+)"', info, re.MULTILINE)  # its lines end in \r\n on Windows
        folder = Path(found[1].replace("\\\\", "\\")).parent if found else None
        for attempt in range(_REMOVE_ATTEMPTS):
            code, out = await self._manage("unregistervm", name, "--delete")
            if code == 0:
                if folder is not None and folder.name == name:  # a clone in the clones' folder
                    await asyncio.to_thread(_sweep, folder.parent)
                return
            if "Could not find a registered machine" in out:
                return
            await asyncio.sleep(1.0 * (attempt + 1))
        raise WorkspaceUnavailable(f"VBoxManage could not remove the workspace's VM (exit {code})")

    async def remove(self, handle: WorkspaceHandle) -> None:
        space = self._spaces.pop(handle.workspace_id, None)
        if space is not None:
            space.removing = asyncio.get_running_loop().create_future()
        destroyed = False
        try:
            if space is not None:  # FR-230: each open tunnel reports its bytes before the VM goes
                await through(self._stop_proxy(space))
            await through(self._destroy(vm_name(handle.workspace_id)))
            destroyed = True
        finally:
            if space is not None:
                space.removing.set_result(destroyed)

    async def list_owned(self, labels: Mapping[str, str]) -> list[WorkspaceHandle]:
        """Each VM named as a clone is and carrying FR-151's labels, compared exactly; a VM without
        them is never touched (NFR-71)."""
        code, out = await self._manage("list", "vms")
        if code != 0:
            raise WorkspaceUnavailable(f"VBoxManage could not list VMs (exit {code})")
        handles = []
        for found in re.finditer(r'^"(' + re.escape(PREFIX) + r'[^"]+)" \{', out, re.MULTILINE):
            raw = await self._extradata(found[1], LABELS_KEY)
            try:
                tags = json.loads(raw) if raw else None
            except ValueError:
                tags = None
            if not isinstance(tags, dict) or vm_name(str(tags.get("agentsdk.workspace", ""))) != found[1]:
                continue
            tags = {str(k): str(v) for k, v in tags.items()}
            if not _labelled(tags, labels):
                continue
            known = self._spaces.get(tags["agentsdk.workspace"])
            handles.append(known.handle if known is not None else WorkspaceHandle(
                workspace_id=tags["agentsdk.workspace"], spec=_recorded(tags), labels=MappingProxyType(tags)))
        return sorted(handles, key=lambda h: h.workspace_id)

    # --- egress (FR-230 to FR-232) -----------------------------------------------------------------

    async def _start_proxy(self, space: _Space) -> None:
        """FR-230: the nftables table and the proxy's program written, then the proxy started over a
        session kept open, whose stdout carries its reports; ready once it says it listens under a
        python3 it can run on."""
        args = self._ssh_args(space.port, proxy_script(space.handle.spec, self._max_connections))
        if _too_long(args):
            raise WorkspaceUnavailable("the workspace's proxy would pass the command line's bound: "
                                       "its egress list is too long")
        code, _, _ = await self._call(self._ssh_args(space.port, egress_setup_script()),
                                      stdin=egress.SOURCE.encode("utf-8"))
        if code != 0:
            raise WorkspaceUnavailable(f"the workspace's egress could not be set up in its VM (exit {code})")
        space.stopping = False
        # Its stdin is left open: the proxy reads none, and the session lasts as long as the proxy.
        space.proxy = await self._spawn(args)
        space.noise = asyncio.ensure_future(_Kept(4096).drain(space.proxy.stderr))
        try:
            first = await asyncio.wait_for(space.proxy.stdout.readline(), _CLI_SECONDS)
        except asyncio.TimeoutError:
            first = b""
        refusal = ready_refusal(first)
        if refusal is not None:
            raise WorkspaceUnavailable(refusal)
        space.reader = asyncio.ensure_future(self._reports(space))

    async def _reports(self, space: _Space) -> None:
        """FR-162's reports, as DockerProvider reads them. P6-D62: the session ending unasked is the
        proxy's death, reported `ended`; a unit that outlived its session is stopped."""
        await read_reports(space)
        if not space.stopping:
            with contextlib.suppress(Exception):
                await self._call(self._ssh_args(space.port, f"systemctl stop {PROXY_UNIT}"))

    async def _stop_proxy(self, space: _Space) -> None:
        """P6-D62: the proxy asked to stop over a session of its own, so each open tunnel reports its
        bytes, and its reports read to the end of the session it ran under. Its commands are killed
        after, as DockerProvider's are: one killed first would end its connection before the stop."""
        try:
            if space.proxy is None:
                return
            space.stopping = True
            with contextlib.suppress(Exception):
                await self._call(self._ssh_args(space.port, f"systemctl stop {PROXY_UNIT}"))
            if space.reader is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(asyncio.shield(space.reader), _CLI_SECONDS)
                space.reader.cancel()
            if space.proxy.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    space.proxy.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(space.proxy.wait(), _CLI_SECONDS)
            if space.noise is not None:
                space.noise.cancel()  # it writes nothing: it only reads to the stream's end
        finally:
            for command in list(space.running.values()):
                command.kill.set()

    def watch_egress(self, handle: WorkspaceHandle, callback: Any) -> None:
        """FR-162: `callback` gets each report of the workspace's proxy, its token made a command id."""
        self._space(handle).watcher = callback

    async def stop_egress(self, handle: WorkspaceHandle) -> None:
        """FR-193, FR-232: a detached run's workspace, forgotten here without removal, its commands
        killed and its proxy stopped; its VM kept."""
        space = self._spaces.pop(handle.workspace_id, None)
        if space is not None:
            await through(self._stop_proxy(space))

    async def start_egress(self, handle: WorkspaceHandle) -> None:
        """FR-199, FR-232: a workspace `list_owned` names, taken into this provider's keeping by its SSH
        port when its VM is running (a powered-off VM is not adopted, declared), and its proxy started
        again when its spec has egress, a unit a dead process left stopped first."""
        if handle.workspace_id in self._spaces:
            return
        code, out = await self._manage("showvminfo", vm_name(handle.workspace_id), "--machinereadable")
        state = re.search(r'^VMState="([^"]*)"', out, re.MULTILINE)
        port = re.search(r'^Forwarding\(\d+\)="ssh,tcp,127\.0\.0\.1,(\d+),,22"', out, re.MULTILINE)
        if code != 0 or state is None or state[1] != "running" or port is None:
            raise WorkspaceUnavailable("the workspace's VM is not running")
        space = _Space(handle, int(port[1]))
        await asyncio.wait_for(self._answering(space), _CLI_SECONDS)
        if handle.spec.egress:
            try:
                await self._start_proxy(space)
            except BaseException:
                await through(self._stop_proxy(space))
                raise
        self._spaces[handle.workspace_id] = space

    # --- snapshots (FR-234, P6-D64, P6-D65) ------------------------------------------------------

    def _snapshot_tar(self, snapshot_id: str) -> Path:
        if (why := snapshot_refusal(snapshot_id)) is not None:
            raise WorkspaceUnavailable(why)
        return self._snapshots / f"{snapshot_id}.tar"

    async def snapshot(self, handle: WorkspaceHandle, labels: Mapping[str, str]) -> SnapshotHandle:
        """The workspace measured as `size` measures it, then packed by its VM's own tar into a file
        on the host, cut past the measure plus tar's headers; listed only once whole."""
        space = self._space(handle)
        snapshot_id = labels["agentsdk.snapshot"]
        target = self._snapshot_tar(snapshot_id)
        size = await self.size(handle)
        if size > handle.spec.max_workspace_bytes:
            raise WorkspaceRefused(f"the workspace holds {size} B, past max_workspace_bytes "
                                   f"({handle.spec.max_workspace_bytes} B): nothing was copied")
        bound = size + size // 4 + 2**20
        partial = target.with_suffix(".tar.part")
        await asyncio.to_thread(self._snapshots.mkdir, parents=True, exist_ok=True)
        try:
            with open(partial, "wb") as file:
                out = _Spooled(file)
                ended = await self._internal(space, ["bash", "-c", SNAPSHOT_PACK, "bash", str(bound + 1)], out=out,
                                             timeout=SNAPSHOT_SECONDS - _CLI_SECONDS)
                file.truncate(out.count)  # the unit's own line after the tar is not the snapshot's
            if out.count > bound:
                raise WorkspaceUnavailable(f"the snapshot passed {bound} B, its workspace's measure and tar's "
                                           f"headers: it is not kept")
            if ended.killed is not None or ended.exit_code != 0:
                raise WorkspaceUnavailable(f"the snapshot's tar ended with exit code {ended.exit_code}, "
                                           f"killed {ended.killed}")
            os.replace(partial, target)
            meta = target.with_suffix(".json")
            with open(meta.with_suffix(".json.part"), "w", encoding="utf-8") as file:
                json.dump({"labels": dict(labels), "size_bytes": size}, file, sort_keys=True)
            os.replace(meta.with_suffix(".json.part"), meta)  # written last: listed only once whole
        except BaseException:
            await through(asyncio.to_thread(self._unlink_snapshot, snapshot_id))
            raise
        return SnapshotHandle(snapshot_id, MappingProxyType(dict(labels)), size)

    async def _restore(self, space: _Space, source: Path) -> None:
        """FR-234: a snapshot's file given to the new VM's own tar, as user `agent`, in a hardened
        unit; never held in memory, never unpacked on the host."""
        try:
            ended = await self._internal(space, SNAPSHOT_UNPACK, stdin=source, timeout=SNAPSHOT_SECONDS)
        except OSError as exc:
            raise WorkspaceUnavailable(f"the snapshot could not be read: {type(exc).__name__}") from None
        if ended.killed is not None or ended.exit_code != 0:
            raise WorkspaceUnavailable(f"the snapshot's restore ended with exit code {ended.exit_code}, "
                                       f"killed {ended.killed}")
        if not source.with_suffix(".json").is_file():
            raise WorkspaceUnavailable(f"snapshot {source.stem} was removed while it was copied")

    def _unlink_snapshot(self, snapshot_id: str) -> None:
        """Its labels first, so it is no longer listed, then its bytes and any part left."""
        tar = self._snapshot_tar(snapshot_id)
        for path in (tar.with_suffix(".json"), tar.with_suffix(".json.part"), tar, tar.with_suffix(".tar.part")):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

    async def remove_snapshot(self, snapshot_id: str) -> None:
        for attempt in range(_REMOVE_ATTEMPTS):  # a file being read cannot be removed on Windows
            try:
                await asyncio.to_thread(self._unlink_snapshot, snapshot_id)
                return
            except PermissionError:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise WorkspaceUnavailable("the snapshot's file could not be removed")

    async def list_snapshots(self, labels: Mapping[str, str]) -> list[SnapshotHandle]:
        def listed() -> list[SnapshotHandle]:
            found = []
            for meta in sorted(self._snapshots.glob("*.json")) if self._snapshots.is_dir() else ():
                try:
                    tags = json.loads(meta.read_text(encoding="utf-8"))["labels"]
                except (OSError, ValueError, KeyError, TypeError):
                    continue  # being written or removed: found again by the next listing
                if (isinstance(tags, dict) and tags.get("agentsdk.snapshot") == meta.stem
                        and meta.with_suffix(".tar").is_file() and _labelled(tags, labels)):
                    found.append(SnapshotHandle(meta.stem, MappingProxyType(dict(tags))))
            return found

        return await asyncio.to_thread(listed)

    # --- sandboxed MCP servers (FR-235, P6-D66) ---------------------------------------------------

    async def server_launch(self, handle: WorkspaceHandle, command: str, args: list[str]) -> ServerLaunch:
        """The SSH client the MCP client starts: the server run in its own VM as P6-D66 states. With
        egress its proxy URL carries a token that names no command (DECISION-61aed587)."""
        space = self._space(handle)
        assigned: dict[str, str] = {}
        if space.proxy is not None:
            url = f"http://{egress.USER}:{secrets.token_hex(16)}@127.0.0.1:{egress.PORT}"
            assigned = {"HTTPS_PROXY": url, "https_proxy": url}
        env = env_file({**handle.spec.env, **assigned})
        unit = f"{SERVER_PREFIX}{uuid.uuid4().hex}"
        ssh = self._ssh_args(space.port, server_script(handle.spec, unit, command, list(args), bool(env)))
        if _too_long(ssh):
            raise WorkspaceUnavailable("the server's ssh command line would pass the 32,767 characters Windows allows")
        if env:  # its own call's stdin, never a command line (P6-D55); removed when the unit stops
            code, _, _ = await self._call(self._ssh_args(space.port, server_env_script(unit)), stdin=env)
            if code != 0:
                raise WorkspaceUnavailable(f"the server's environment could not be written (exit {code})")
        return ServerLaunch(ssh[0], tuple(ssh[1:]), None, None)

    # --- commands (FR-224) -----------------------------------------------------------------------

    async def run(self, handle: WorkspaceHandle, argv: list[str], *, timeout: float, stdin: bytes | None = None,
                  command_id: str | None = None) -> CommandOutcome:
        space = self._space(handle)
        started = time.monotonic()
        if not argv or not argv[0] or "=" in argv[0]:  # `env` would take `A=b` as a variable (F8)
            message = b"command not found\n"
            return CommandOutcome(exit_code=127, stdout=b"", stderr=message, stdout_cut=False, stderr_cut=False,
                                  stdout_bytes=0, stderr_bytes=len(message), duration=0.0)
        command_id = command_id or str(uuid.uuid4())
        command = _Command(f"agentsdk-{uuid.uuid4().hex}")
        assigned: dict[str, str] = {}
        token = None
        if space.proxy is not None:
            # FR-230: its own token, which names it in the proxy's reports (DECISION-88dea779), given
            # through its root-only env file, never a command line (P6-D55).
            token = secrets.token_hex(16)
            space.tokens[token] = command_id
            url = f"http://{egress.USER}:{token}@127.0.0.1:{egress.PORT}"
            assigned = {"HTTPS_PROXY": url, "https_proxy": url}
        env = env_file({**handle.spec.env, **assigned})
        nonce = secrets.token_hex(16)
        args = self._ssh_args(space.port, command_script(handle.spec, command.unit, list(argv), nonce, len(env),
                                                         timeout))
        if _too_long(args):
            space.tokens.pop(token, None)
            message = b"argument list too long: the command line would pass the 32,767 characters Windows allows\n"
            return CommandOutcome(exit_code=126, stdout=b"", stderr=message, stdout_cut=False, stderr_cut=False,
                                  stdout_bytes=0, stderr_bytes=len(message), duration=time.monotonic() - started)
        space.running[command_id] = command
        try:
            ended = await self._contained(space, command, args, nonce, stdin=env + (stdin or b""), timeout=timeout,
                                          keep=handle.spec.max_output_bytes)
        finally:
            space.running.pop(command_id, None)
            space.tokens.pop(token, None)  # a token names its command only while it runs (FR-160)
        out, err = ended.stdout, ended.stderr
        duration = time.monotonic() - started
        return CommandOutcome(
            exit_code=ended.exit_code, stdout=bytes(out.data), stderr=bytes(err.data),
            stdout_cut=out.count > len(out.data), stderr_cut=err.count > len(err.data), stdout_bytes=out.count,
            stderr_bytes=err.count, duration=duration, killed=ended.killed,
            limit="memory_bytes" if ended.killed == "limit" else None,
            cpu_seconds=charged(ended.cpu_seconds, ended.killed, duration, handle.spec.cpus))

    async def _internal(self, space: _Space, argv: list[str], *, stdin: bytes | Path = b"", keep: int = 4096,
                        timeout: float = _CLI_SECONDS, out: _Kept | None = None) -> _Ended:
        """A command of the provider's own -- a listing, a measure, a transfer -- run as a model's
        command is, in its own hardened unit. `stdin` may be a file, streamed; `out` a sink of its own."""
        command = _Command(f"agentsdk-{uuid.uuid4().hex}")
        nonce = secrets.token_hex(16)
        args = self._ssh_args(space.port, command_script(space.handle.spec, command.unit, argv, nonce, 0, timeout))
        return await self._contained(space, command, args, nonce, stdin=stdin, timeout=timeout, keep=keep, out=out)

    async def _contained(self, space: _Space, command: _Command, args: list[str], nonce: str, *,
                         stdin: bytes | Path, timeout: float, keep: int, out: _Kept | None = None) -> _Ended:
        """One command's life over SSH: started, read to its end, its unit killed on a timeout or a
        cancel -- and whatever ends this call, a cancellation included, killed before it returns."""
        started = time.monotonic()
        out, err = out if out is not None else _Kept(keep), _Kept(keep)
        source = open(stdin, "rb") if isinstance(stdin, Path) else None  # raises here, before any process
        try:
            process = await self._spawn(args)
        except BaseException:
            if source is not None:
                source.close()
            raise
        finished = False
        try:
            async def feed() -> None:
                with contextlib.suppress(OSError):
                    try:
                        if source is not None:
                            while chunk := source.read(_READ):
                                process.stdin.write(chunk)
                                await process.stdin.drain()
                        elif stdin:
                            process.stdin.write(stdin)
                            await process.stdin.drain()
                    finally:
                        if source is not None:
                            source.close()
                    process.stdin.close()

            talking = asyncio.ensure_future(asyncio.gather(feed(), out.drain(process.stdout),
                                                           err.drain(process.stderr)))
            waiting = asyncio.ensure_future(process.wait())
            killing = asyncio.ensure_future(command.kill.wait())
            try:
                await asyncio.wait({waiting, killing}, timeout=max(0.0, timeout - (time.monotonic() - started)),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                killing.cancel()
            killed = "cancelled" if command.kill.is_set() else None if waiting.done() else "timeout"
            if killed is not None:
                # Not swallowed: a unit that may still run is never reported killed (F4); the
                # `finally` below tries once more, as Docker's run does. A workspace being removed
                # may be gone before its kill: its VM destroyed is the total kill, waited for.
                try:
                    await self._kill_unit(space, command.unit, time.monotonic() + _KILL_SECONDS)
                except WorkspaceUnavailable:
                    if space.removing is None or not await asyncio.shield(space.removing):
                        raise
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(waiting), _CLI_SECONDS)
            if not waiting.done():
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(waiting), _CLI_SECONDS)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(talking, _CLI_SECONDS)
            finished = True
            if killed is not None:
                _trailer(out, nonce)  # a line printed just before the kill is never the model's to read
                return _Ended(None, out, err, killed)
            line = _trailer(out, nonce)
            if line is None:
                if process.returncode == 255:  # ssh's own failure: the VM is not reachable
                    raise WorkspaceUnavailable("the workspace's VM could not be reached over SSH")
                return _Ended(None, out, err, "error")
            end = ending(line)
            return _Ended(end.exit_code, out, err, end.killed, end.cpu_seconds)
        finally:
            if source is not None:
                source.close()  # a feed never started leaves it open, and Windows then keeps the file
            if not finished:
                await through(self._abandoned(space, command.unit, process))

    async def _abandoned(self, space: _Space, unit: str, process: asyncio.subprocess.Process) -> None:
        """A command whose call was cancelled or failed: its unit killed, then its SSH client."""
        with contextlib.suppress(Exception):
            await self._kill_unit(space, unit, time.monotonic() + _KILL_SECONDS)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), _CLI_SECONDS)

    async def _kill_unit(self, space: _Space, unit: str, deadline: float) -> None:
        """The unit killed with every process in it -- the total kill (P6-D54) -- and shown gone:
        raises when it may still run."""
        # Gone, its env and result files go too: its own script's `rm` never runs if ssh died (F10).
        gone = f"rm -f {_STATE}/{unit}.env {_STATE}/{unit}.service.result; exit 0"
        remote = (f"systemctl kill --signal=SIGKILL {unit}.service 2>/dev/null; "
                  f"for i in $(seq 50); do systemctl is-active --quiet {unit}.service || {{ {gone}; }}; sleep 0.1; "
                  f"done; exit 1")
        try:
            code, _, _ = await self._call(self._ssh_args(space.port, remote),
                                          timeout=max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            raise WorkspaceUnavailable(f"the command's unit could not be killed within {_KILL_SECONDS} s") from None
        if code != 0:
            raise WorkspaceUnavailable(f"the command's unit could not be shown gone (exit {code})")

    async def kill(self, handle: WorkspaceHandle, command_id: str) -> None:
        space = self._spaces.get(handle.workspace_id)
        command = None if space is None else space.running.get(command_id)
        if command is None:
            return
        command.kill.set()
        await self._kill_unit(space, command.unit, time.monotonic() + _KILL_SECONDS)

    # --- files (FR-225) --------------------------------------------------------------------------

    async def size(self, handle: WorkspaceHandle) -> int:
        """What /workspace uses, as `du` counts it, less the empty folder itself."""
        ended = await self._internal(self._space(handle), ["du", "-sk", MOUNT])
        if ended.killed is not None or ended.exit_code != 0:
            raise WorkspaceUnavailable(f"du ended with exit code {ended.exit_code}, killed {ended.killed}")
        try:
            return max(0, int(bytes(ended.stdout.data).split()[0]) * 1024 - _BLOCK)
        except (IndexError, ValueError):
            raise WorkspaceUnavailable("du printed no size") from None

    async def list(self, handle: WorkspaceHandle, path: str, *,
                   limit: int = 1000) -> tuple[list[tuple[str, str, int]], int]:
        """DockerProvider's listing script, run in a hardened unit: a folder's direct entries, no
        file's contents."""
        key = normal_path(path)
        ended = await self._internal(self._space(handle), ["sh", "-c", _LIST, "sh", key, str(int(limit))],
                                     keep=8 * 2**20)
        if ended.exit_code == 20:
            raise FileNotFoundError(path)
        if ended.exit_code == 21:
            raise NotADirectoryError(path)
        if ended.exit_code in (22, 23):
            raise PermissionError(path)
        out = bytes(ended.stdout.data)
        if ended.killed is not None or ended.exit_code != 0 or ended.stdout.count > len(out):
            raise WorkspaceUnavailable(f"the listing ended with exit code {ended.exit_code}, killed {ended.killed}")
        records = [r.decode("utf-8", errors="replace").split("\t", 2) for r in out.split(b"\0") if r]
        if not records or records[-1][0] != "total":
            raise WorkspaceUnavailable("the listing printed no count")
        return sorted((name, kind, int(size)) for kind, size, name in records[:-1]), int(records[-1][1])

    async def export(self, handle: WorkspaceHandle, path: str) -> bytes:
        """The path packed by the VM's tar as `docker cp` packs it -- a file under its own name, a
        folder with its contents under its name, the root as `.` -- and checked on the host."""
        key = normal_path(path)
        # `--` so a name starting with `-` is a name (F2); cut one byte past the bound, so a transfer
        # too big ends there rather than streaming on (F9), its tar's own failure kept by pipefail.
        pack = ('set -o pipefail; p="/workspace/$1"; [ -e "$p" ] || [ -L "$p" ] || exit 20; '
                'if [ -z "$1" ]; then cd /workspace && n=.; else cd "$(dirname "$p")" && n="$(basename "$p")"; fi '
                '&& tar -cf - -- "$n" | head -c "$2"')
        ended = await self._internal(self._space(handle), ["bash", "-c", pack, "bash", key, str(MAX_TRANSFER_BYTES + 1)],
                                     keep=MAX_TRANSFER_BYTES + 1, timeout=2 * _CLI_SECONDS)
        if ended.exit_code == 20:
            raise FileNotFoundError(path)
        if ended.stdout.count > MAX_TRANSFER_BYTES:
            raise ValueError(f"the transfer is over {MAX_TRANSFER_BYTES} B")
        if ended.killed is not None or ended.exit_code != 0:
            raise WorkspaceUnavailable(f"the export ended with exit code {ended.exit_code}, killed {ended.killed}")
        data = bytes(ended.stdout.data)
        read_tar(data)
        return data

    async def import_(self, handle: WorkspaceHandle, data: bytes) -> None:
        archive = import_tar(data)  # checked and rebuilt on the host before the VM sees it
        ended = await self._internal(self._space(handle), ["tar", "-C", MOUNT, "--strip-components=1", "-xf", "-"],
                                     stdin=archive, timeout=2 * _CLI_SECONDS)
        if ended.killed is not None:
            raise WorkspaceUnavailable(f"the import was killed: {ended.killed}")
        if ended.exit_code != 0:
            raise ValueError("the files could not be written into the workspace")
