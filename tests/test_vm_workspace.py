"""M72 gate: the workspace tools, plans and the hostile-code exit check on VirtualBox (FR-229, AC-129).

Examples 34, 35 and 36 take `--provider virtualbox`: each workspace is then a VM of the template
FR-222 builds. Offline, without VirtualBox, the gates hold example 36's plan on `FakeProvider` on
both stores, and pin what changes on a VM: the image and sizes every workspace is given, the plan's
children at a time, the network probe's host as a VM's NAT names it, the witness that reads a VM's
processes over SSH, the killed Runner as a real process, and each example's skip without a template.

Tests marked `vm` run against VirtualBox and the template: examples 34 and 35 with their scripted
models on both stores, and example 36's hostile plan three times, the killed Runner's VM reaped.
They fail, never skip, without a template. What they write is removed by their own tenancies.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

from agentsdk import Persistence
from agentsdk.config import normalise_database_url
from agentsdk.workspace import FakeProvider
from agentsdk.workspace import virtualbox as vb
from agentsdk.workspace.virtualbox import VirtualBoxProvider

REPO = Path(__file__).resolve().parent.parent
DSN = normalise_database_url(os.environ.get("DATABASE_URL"))
PREFIX = "SYN-m72-"
STORES = ["memory", "postgres"]
MiB = 2**20


def _example(name: str):
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py").replace("-", "_"), REPO / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EX34 = _example("34_sandboxed_tools.py")
EX35 = _example("35_workspace_plan.py")
EX36 = _example("36_sandbox_contention.py")


def tenancy() -> str:
    return f"{PREFIX}{uuid.uuid4().hex[:10]}"


@pytest.fixture(autouse=True)
def remove_what_the_test_wrote():
    yield
    if not DSN:
        return
    with psycopg.connect(DSN, autocommit=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM runs WHERE tenant_id LIKE %s", (PREFIX + "%",))]
        conn.execute("DELETE FROM workspace_commands WHERE tenant_id LIKE %s", (PREFIX + "%",))
        conn.execute("DELETE FROM workspaces WHERE tenant_id LIKE %s", (PREFIX + "%",))
        conn.execute("DELETE FROM interruption_decisions WHERE interruption_id IN (SELECT interruption_id"
                     " FROM interruptions WHERE run_id = ANY(%s))", (ids,))
        conn.execute("DELETE FROM interruptions WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM standing_decisions WHERE run_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM artifacts WHERE source_run = ANY(%s)", (ids,))
        for table in ("plan_node_states", "plan_versions", "run_events", "messages", "execution_manifests"):
            conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (ids,))
        while conn.execute("DELETE FROM runs r WHERE run_id = ANY(%s) AND NOT EXISTS "
                           "(SELECT 1 FROM runs c WHERE c.parent_run_id = r.run_id)", (ids,)).rowcount:
            pass


@pytest.fixture
def a_template_home(tmp_path, monkeypatch):
    """A VM_HOME as FR-222 leaves it, for each example: nothing here asks VirtualBox anything."""
    image = "agentsdk-vm@sha256:" + "a" * 64
    (tmp_path / "image.txt").write_text(image + "\n")
    (tmp_path / "id_ed25519").write_text("not a key: never used offline\n")
    for example in (EX34, EX35, EX36):
        monkeypatch.setattr(example.VM, "VM_HOME", tmp_path)
    yield image
    for example in (EX34, EX35, EX36):
        example.provider("fake")  # each module's image and sizes back to Docker's


def failed(checks) -> dict:
    return {label: why for label, passed, why in checks if passed is not True}


# =================================================================================================
# Offline: example 36's plan on the fake, both stores (AC-129)
# =================================================================================================


@pytest.mark.parametrize("store", STORES)
async def test_offline_example_36_holds_every_check_on_the_fake(store):
    checks, _ = await EX36.offline(store, "fake", tenant=tenancy(), seed=72, quiet=True)
    assert len(checks) == 14 and not failed(checks), failed(checks)


# =================================================================================================
# What changes on a VM
# =================================================================================================


def test_on_virtualbox_every_workspace_is_the_templates_and_sized_for_this_host(a_template_home):
    for example in (EX34, EX35, EX36):
        chosen = example.provider("virtualbox")
        assert isinstance(chosen, VirtualBoxProvider) and chosen._template == "agentsdk-vm"
        assert example.IMAGE == a_template_home
    assert EX34.agent("m:x").workspace.image == a_template_home
    assert {r.workspace.image for r in EX35.roles("m:x").values()} == {a_template_home}
    roles = EX36.roles("m:x", "v")
    assert {r.workspace.image for r in roles.values()} == {a_template_home}
    # Every VM is VM_MEMORY_BYTES of commands' memory, but the memory probe's, which is its bound.
    assert {name: r.workspace.memory_bytes for name, r in roles.items()} == {
        **{name: EX36.VM_MEMORY_BYTES for name in EX36.CALLS}, "memory": EX36.MEMORY_BYTES}
    assert EX36.doomed_agent("m:x").workspace.memory_bytes == EX36.VM_MEMORY_BYTES
    assert EX36.orchestrator_for("m:x", "v", provider_name="virtualbox")._limits.max_concurrent_subagents == 3

    # And back: the fake and Docker keep the image and sizes they had.
    assert isinstance(EX36.provider("fake"), FakeProvider)
    assert EX36.IMAGE == EX36.DOCKER_IMAGE and EX36.BASE == {}
    assert {r.workspace.memory_bytes for name, r in EX36.roles("m:x", "v").items() if name != "memory"} == {512 * MiB}
    assert EX36.orchestrator_for("m:x", "v")._limits.max_concurrent_subagents == len(EX36.CALLS) + 2


def test_the_network_probe_tries_the_host_as_docker_and_a_vms_nat_name_it():
    """FR-229: on a VM the host is 10.0.2.2; the probe tries it and Docker's name on every
    provider, and the check wants every attempt made."""
    assert EX36.NET_ATTEMPTS == ("host.docker.internal 5432", "10.0.2.2 5432", "1.1.1.1 443", "resolve example.com")
    for label in EX36.NET_ATTEMPTS:
        assert f'("{label}", ' in EX36.NET
    assert '("10.0.2.2", 5432)' in EX36.NET and '("host.docker.internal", 5432)' in EX36.NET


class _Listing:
    def __init__(self, ids):
        self.ids = ids

    async def __call__(self, labels):
        return [type("H", (), {"workspace_id": wid})() for wid in self.ids]


@pytest.mark.parametrize("label, processes, seen", [
    # The killed Runner's command: any process of a command's unit.
    ("agentsdk.workspace", [("1", "agentsdk-c1.service", "sleep 3600")], True),
    ("agentsdk.workspace", [("1", "session-1.scope", "sleep 3600"), ("2", "ssh.service", "sshd")], False),
    # The sigterm probe: python in two sessions of a command's unit -- its detached child is there.
    ("agentsdk.run", [("5", "agentsdk-c2.service", "python -c x"), ("9", "agentsdk-c2.service", "python -c x")], True),
    ("agentsdk.run", [("5", "agentsdk-c2.service", "python -c x"), ("5", "agentsdk-c2.service", "python -c x")], False),
    ("agentsdk.run", [("5", "agentsdk-c2.service", "python -c x"), ("9", "session-3.scope", "python -c x")], False),
])
async def test_on_a_vm_a_command_is_witnessed_by_its_units_processes(a_template_home, monkeypatch, label, processes,
                                                                     seen):
    chosen = EX36.provider("virtualbox")
    monkeypatch.setattr(chosen, "list_owned", _Listing(["w1"]))
    asked = []

    async def vm_processes(provider, workspace_id):
        asked.append(workspace_id)
        return processes

    monkeypatch.setattr(EX36, "vm_processes", vm_processes)
    witness = await EX36.running_in(chosen, label, "x")
    assert asked == ["w1"] and (witness is not None) is seen, witness


async def test_a_vms_processes_are_read_over_ssh_on_its_forwarded_port(a_template_home, monkeypatch):
    chosen = EX36.provider("virtualbox")
    asked = {}

    async def manage(*args, timeout=None):
        asked["manage"] = args
        return 0, 'name="x"\nForwarding(0)="ssh,tcp,127.0.0.1,40123,,22"\n'

    async def call(args, *, timeout=None, **kw):
        asked["ssh"] = args
        return 0, b"  901 agentsdk-c1.service python -c import os\n  1 - /sbin/init\nnoise\n", b""

    monkeypatch.setattr(chosen, "_manage", manage)
    monkeypatch.setattr(chosen, "_call", call)
    found = await EX36.vm_processes(chosen, "w1")
    assert asked["manage"] == ("showvminfo", vb.vm_name("w1"), "--machinereadable")
    assert asked["ssh"][asked["ssh"].index("-p") + 1] == "40123" and asked["ssh"][-1] == "ps -eo sid=,unit=,args="
    assert found == [("901", "agentsdk-c1.service", "python -c import os"), ("1", "-", "/sbin/init")]

    async def no_forwarding(*args, timeout=None):
        return 0, 'name="x"\n'

    monkeypatch.setattr(chosen, "_manage", no_forwarding)
    assert await EX36.vm_processes(chosen, "w1") is None


async def test_on_virtualbox_the_killed_runner_is_a_real_process_on_virtualbox(a_template_home, monkeypatch):
    chosen = EX36.provider("virtualbox")
    started = []

    class Child:
        def __init__(self, args, **kw):
            started.append(args)
            self.stdout = type("S", (), {"readline": staticmethod(lambda: "")})()

        def kill(self):
            started.append("killed")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(EX36.subprocess, "Popen", Child)
    assert await EX36.kill_a_runner(chosen, "t", "p", "memory", None) == (None, None, None, None)
    [args, killed] = started
    assert args[2:] == ["--child-runner", "t", "p", "memory", "virtualbox"] and killed == "killed"


@pytest.mark.parametrize("script, args", [("34_sandboxed_tools.py", ["--provider", "virtualbox"]),
                                          ("35_workspace_plan.py", ["--provider", "virtualbox", "--scripted"]),
                                          ("36_sandbox_contention.py", ["--provider", "virtualbox", "--scripted"]),
                                          ("54_vm_workspace.py", [])])
def test_without_a_template_each_vm_example_says_why_and_skips(tmp_path, script, args):
    done = subprocess.run([sys.executable, str(REPO / "scripts" / script), *args], capture_output=True, text=True,
                          timeout=120, cwd=REPO, env={**os.environ, "AGENTSDK_VM_HOME": str(tmp_path)})
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert done.stdout.startswith("[SKIP] virtualbox not ready"), done.stdout


# =================================================================================================
# Live, marked vm: VirtualBox and the template
# =================================================================================================


def _vms() -> set[str]:
    out = subprocess.run([vb._vboxmanage(), "list", "vms"], capture_output=True, text=True, timeout=60).stdout
    return {line.split('" {')[0].strip('"') for line in out.splitlines() if line.strip()}


@pytest.fixture
def vbox():
    """A template, or the test fails; every clone the test made is gone after it, or it fails."""
    if (why := EX36.VM.ready()) is not None:
        pytest.fail(why)
    before = _vms()
    yield
    left = sorted(name for name in _vms() - before if name.startswith(vb.PREFIX))
    for name in left:
        subprocess.run([vb._vboxmanage(), "controlvm", name, "poweroff"], capture_output=True, timeout=120)
        subprocess.run([vb._vboxmanage(), "unregistervm", name, "--delete"], capture_output=True, timeout=120)
    assert left == [], f"left behind: {left}"


@pytest.mark.vm
@pytest.mark.parametrize("store", STORES)
async def test_example_34_runs_on_virtualbox_with_the_scripted_model(vbox, store, monkeypatch):
    monkeypatch.setattr(EX34, "TENANT", tenancy())
    try:
        checks = await EX34.offline(store, provider_name="virtualbox")
    finally:
        EX34.provider("fake")
    assert [label for label, passed in checks if not passed] == [] and len(checks) >= 10, checks


@pytest.mark.vm
@pytest.mark.parametrize("store", STORES)
async def test_example_35_runs_on_virtualbox_with_the_scripted_models(vbox, store):
    persistence = Persistence.postgres(DSN, create_schema=False) if store == "postgres" else None
    try:
        checks = await EX35.offline(persistence, "virtualbox", tenant=tenancy(), project="p-m72")
    finally:
        EX35.provider("fake")
    assert [label for label, passed in checks if not passed] == [] and len(checks) >= 8, checks


@pytest.mark.vm
@pytest.mark.parametrize("store, seed", [("postgres", 0), ("memory", 1), ("postgres", 2)])
async def test_on_virtualbox_example_36_holds_every_check(vbox, store, seed):
    """AC-129: three times, both stores, the children's start order shuffled and their calls
    delayed at random; the killed Runner a real process, its VM reaped by the next Runner."""
    try:
        checks, _ = await EX36.offline(store, "virtualbox", tenant=tenancy(), seed=seed, quiet=True)
    finally:
        EX36.provider("fake")
    assert len(checks) == 14 and not failed(checks), failed(checks)
