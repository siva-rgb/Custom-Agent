"""54 - A VM workspace: example 33's agent, its workspace a VirtualBox VM of its own.

`VirtualBoxProvider` gives a run a linked clone of a template VM as its workspace (FR-223), and
runs each command the agent asks for as its own systemd unit inside it (FR-224): as the user
`agent`, with no network but loopback, a read-only system, no new privileges, and the memory, CPU,
process and /tmp limits of its `WorkspaceSpec`. The VM has a kernel of its own, so a command is
behind two walls: the unit's sandbox and the VM. Files cross only as tar streams the SDK checks.

It runs example 33's agent -- a command's output, a non-zero exit, a command waiting for an
operator's approval, the disk bound refusing the next command -- then shows, from inside a command,
the sandbox in force, and a file exported from the VM as a tar stream.

Build the template once (a few minutes; it downloads Ubuntu's cloud image and checks its SHA-256):
  python scripts/vm/build_template.py

Run it
  python scripts/54_vm_workspace.py             # live: gateway + PostgreSQL + VirtualBox
  python scripts/54_vm_workspace.py --offline   # in memory, scripted model, FakeProvider
  python scripts/54_vm_workspace.py --scripted  # in memory, scripted model, VirtualBox

Each VM takes about a minute to boot on a laptop running Docker Desktop beside VirtualBox.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from agentsdk import Runner
from agentsdk.workspace.virtualbox import PREFIX, VirtualBoxProvider, _vboxmanage

HERE = Path(__file__).resolve().parent
VM_HOME = Path(os.environ.get("AGENTSDK_VM_HOME") or Path.home() / ".agentsdk" / "vm")  # empty: the default


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py").replace("-", "_"), HERE / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EX33 = _load("33_docker_workspace.py")  # the agent, the scripted model, the operator and the checks


def vm_ready() -> str | None:
    """Why this example cannot use VirtualBox here, or None."""
    if _vboxmanage() is None:
        return "virtualbox not ready: VBoxManage not found"
    if not (VM_HOME / "image.txt").exists() or not (VM_HOME / "id_ed25519").exists():
        return "virtualbox not ready: no template (run scripts/vm/build_template.py)"
    return None


def image() -> str:
    return (VM_HOME / "image.txt").read_text().strip()


def vm_provider() -> VirtualBoxProvider:
    return VirtualBoxProvider(image().partition("@")[0], VM_HOME / "id_ed25519")


def on_vm() -> None:
    """Example 33's agent, its workspace the template's image; everything else as it is."""
    shown = EX33.agent

    def agent(model_id: str):
        spec = shown(model_id)
        return dataclasses.replace(spec, workspace=dataclasses.replace(spec.workspace, image=image()))

    EX33.agent = agent


PROBE = ("id -un; id -u; echo net=$(ls /sys/class/net); touch /etc/x 2>/dev/null; echo root=$?; "
         "sudo -n true 2>/dev/null; echo sudo=$?; "
         "c=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup); "  # the command's unit's own cgroup
         "cat $c/memory.max $c/memory.swap.max $c/cpu.max $c/pids.max; echo $GREETING > report.txt")


async def hardening(vm: VirtualBoxProvider) -> list:
    spec = EX33.agent("x").workspace
    handle = await vm.create(spec, {"agentsdk.tenant": EX33.TENANT, "agentsdk.project": EX33.PROJECT})
    try:
        outcome = await vm.run(handle, ["sh", "-c", PROBE], timeout=60)
        lines = outcome.stdout.decode().splitlines()
        print("  inside a command:", lines)
        with tarfile.open(fileobj=io.BytesIO(await vm.export(handle, "report.txt"))) as tar:
            [member] = tar.getmembers()
            exported = (member.name, member.isfile(), tar.extractfile(member).read())
        print(f"  exported: {exported[0]} ({len(exported[2])} B)")
    finally:
        await vm.remove(handle)
    listed = subprocess.run([_vboxmanage(), "list", "vms"], capture_output=True, text=True).stdout
    return [
        ("a command runs as the user agent, uid 1500, and sudo is refused",
         lines[:2] == ["agent", "1500"] and lines[4:5] == ["sudo=1"]),
        ("a command has no network interface but loopback (PrivateNetwork)", lines[2:3] == ["net=lo"]),
        ("the VM's system is read-only to a command", lines[3:4] == ["root=1"]),
        ("the unit's memory, swap, CPU and pid limits are the spec's",
         lines[5:9] == [str(spec.memory_bytes), "0", "100000 100000", str(spec.pids)]),
        ("a file the command wrote was exported as a regular file in a tar stream",
         exported == ("report.txt", True, (EX33.GREETING + "\n").encode())),
        ("the workspace's VM is gone once it is removed", f'"{PREFIX}{handle.workspace_id}"' not in listed),
    ]


async def offline(provider_name: str = "fake"):
    if provider_name == "virtualbox":
        on_vm()
        chosen = vm_provider()
    else:
        chosen = EX33.provider("fake")
    runner = Runner({"scripted": EX33.ScriptedModel()}, workspace_provider=chosen)
    try:
        checks, _ = await EX33.demonstrate(runner, "scripted:model", live=False, persisted=False,
                                           provider_name=provider_name)
        if provider_name == "virtualbox":
            checks += await hardening(chosen)
    finally:
        await runner.aclose()
    return [(label, passed is True) for label, passed in checks]


def live():
    from dotenv import load_dotenv

    from agentsdk import Persistence
    from agentsdk.config import Settings, normalise_database_url
    from agentsdk.postgres import close_pools
    from agentsdk.providers import OpenAICompatibleModelClient

    load_dotenv()
    on_vm()
    persistence = Persistence.postgres(normalise_database_url(os.environ["DATABASE_URL"]))
    settings = Settings.from_env(load_dotfile=False)

    async def go():
        client = OpenAICompatibleModelClient(base_url=settings.base_url, api_key=settings.api_key,
                                             model=settings.default_model)
        vm = vm_provider()
        runner = Runner({"m": client}, workspace_provider=vm, persistence=persistence)
        try:
            checks, runs = await EX33.demonstrate(runner, f"m:{settings.default_model}", live=True, persisted=True,
                                                  provider_name="virtualbox")
            print(f"\nrun ids (to remove the demo's rows): {' '.join(runs)}")
            return checks + await hardening(vm)
        finally:
            await runner.aclose()
            await client.aclose()

    try:
        return asyncio.run(go())
    finally:
        close_pools()


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="in memory, scripted model, FakeProvider")
    mode.add_argument("--scripted", action="store_true", help="in memory, scripted model, VirtualBox")
    args = parser.parse_args()
    if not args.offline and (why := vm_ready()) is not None:
        print(f"[SKIP] {why}")
        raise SystemExit(0)
    if args.offline or args.scripted:
        checks = asyncio.run(offline("fake" if args.offline else "virtualbox"))
    else:
        checks = live()
    failed = EX33.report(checks, live=not (args.offline or args.scripted))
    if failed:
        raise SystemExit(f"failed: {failed}")
