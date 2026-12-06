"""FR-222 (M71): build the VirtualBox template VirtualBoxProvider clones.

    python scripts/vm/build_template.py [--name agentsdk-vm] [--out ~/.agentsdk/vm]

Downloads the Ubuntu 24.04 cloud image and refuses it unless its SHA-256 is the one Ubuntu
publishes; makes the provider's SSH key pair in --out; creates a VM from the image, seeded by a
NoCloud server bound to 127.0.0.1 only, which sets root to log in by that key alone, adds the user
`agent` (uid 1500, no sudo) owning /workspace, masks the units that slow a boot and disables
cloud-init after its first run; records the VM's SSH host key; powers it off, snapshots it `base`
and writes its base disk's SHA-256 to its extradata. Prints the `WorkspaceSpec.image` to use, also
written to --out/image.txt.

It touches no VM but the one it creates, and stops at the first step that fails, naming it.
Standard library only, plus VirtualBox and the OpenSSH client.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

IMAGE_URL = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.vmdk"
SUMS_URL = "https://cloud-images.ubuntu.com/noble/current/SHA256SUMS"
IMAGE_NAME = "noble-server-cloudimg-amd64.vmdk"
# The units the study (2026-12-04) found slowing a clone's boot; none is needed in a workspace.
MASKED = ("snapd.seeded.service", "snapd.service", "snapd.socket", "apport.service", "grub-common.service",
          "grub-initrd-fallback.service", "systemd-networkd-wait-online.service", "ModemManager.service",
          "multipathd.service", "multipathd.socket", "unattended-upgrades.service", "apt-daily.timer",
          "apt-daily-upgrade.timer", "motd-news.timer", "fwupd-refresh.timer", "e2scrub_reap.service")


class StepFailed(Exception):
    pass


def step(name: str):
    print(f"[..] {name}", flush=True)
    return name


def vboxmanage() -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from agentsdk.workspace.virtualbox import _vboxmanage

    found = _vboxmanage()
    if found is None:
        raise StepFailed("VBoxManage was not found: install VirtualBox")
    return found


def run(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess:
    done = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        raise StepFailed(f"{Path(args[0]).name} {args[1] if len(args) > 1 else ''} exited {done.returncode}: "
                         f"{(done.stderr or done.stdout).strip()[-400:]}")
    return done


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(2**20):
            digest.update(chunk)
    return digest.hexdigest()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def user_data(public_key: str) -> str:
    return f"""#cloud-config
disable_root: false
ssh_pwauth: false
users:
  - name: root
    lock_passwd: true
    ssh_authorized_keys: ["{public_key}"]
  - name: agent
    uid: 1500
    lock_passwd: true
    shell: /bin/bash
    no_create_home: true
write_files:
  - path: /etc/ssh/sshd_config.d/10-agentsdk.conf
    content: |
      PermitRootLogin prohibit-password
      PasswordAuthentication no
      UseDNS no
runcmd:
  - [mkdir, -p, /workspace]
  - [chown, "1500:1500", /workspace]
  - [chmod, "0755", /workspace]
  - [ln, -sf, /usr/bin/python3, /usr/local/bin/python]  # the examples' commands call python, as on Docker
  - [sh, -c, "systemctl mask {' '.join(MASKED)}"]
  - [sh, -c, "sed -i 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=0/' /etc/default/grub && update-grub"]
  - [touch, /etc/cloud/cloud-init.disabled]
"""


def serve_seed(files: dict[str, bytes]) -> tuple[http.server.HTTPServer, int]:
    """The NoCloud seed, on 127.0.0.1 only: the VM reaches it as 10.0.2.2, its NAT's host."""

    class Seed(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = files.get(self.path.lstrip("/"))
            self.send_response(200 if body is not None else 404)
            self.end_headers()
            if body is not None:
                self.wfile.write(body)
                if self.path.endswith("user-data"):
                    fetched.set()

        def log_message(self, format, *args):  # noqa: A002 - the base class's name
            print(f"     the VM fetched {self.path}: {format % args}", flush=True)

    fetched = threading.Event()
    # Threaded: one connection the guest holds open must not stall its other fetches.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Seed)
    server.fetched = fetched
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="agentsdk-vm")
    parser.add_argument("--out", default=str(Path.home() / ".agentsdk" / "vm"))
    options = parser.parse_args()
    name, out = options.name, Path(options.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    vbox = vboxmanage()
    created = False
    server = None
    first = out / "known_hosts.first"  # the first boot's key, trusted on first use; never kept (F11)
    try:
        step("checking no VM is named " + name)
        if run(vbox, "showvminfo", name, check=False).returncode == 0:
            raise StepFailed(f"a VM named {name!r} exists: choose another --name, or delete it yourself")

        step("downloading the image and Ubuntu's sums")
        image = out / IMAGE_NAME
        sums = urllib.request.urlopen(SUMS_URL, timeout=60).read().decode()
        published = next((line.split()[0] for line in sums.splitlines() if line.endswith("*" + IMAGE_NAME)), None)
        if published is None:
            raise StepFailed("Ubuntu's sums name no " + IMAGE_NAME)
        if not image.exists() or sha256(image) != published:
            with urllib.request.urlopen(IMAGE_URL, timeout=60) as response, image.open("wb") as f:
                shutil.copyfileobj(response, f, 2**20)
        if sha256(image) != published:
            image.unlink()
            raise StepFailed("the image's SHA-256 is not the one Ubuntu publishes")

        step("making the provider's key pair")
        key = out / "id_ed25519"
        if not key.exists():
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "agentsdk-vm", "-f", str(key))
        public_key = key.with_suffix(".pub").read_text().strip()

        step("creating the VM")
        disk = out / f"{name}.vdi"
        if disk.exists():
            raise StepFailed(f"{disk} exists: remove it, or choose another --name")
        run(vbox, "clonemedium", "disk", str(image), str(disk), "--format", "VDI")
        # Cloning registers the image; left registered, a rerun's clone of it fails on its UUID.
        run(vbox, "closemedium", "disk", str(image))
        run(vbox, "createvm", "--name", name, "--ostype", "Ubuntu_64", "--register", "--basefolder", str(out))
        created = True
        port = free_port()
        run(vbox, "modifyvm", name, "--memory", "1024", "--cpus", "1", "--nic1", "nat",
            "--natpf1", f"ssh,tcp,127.0.0.1,{port},,22", "--audio-driver", "none", "--graphicscontroller", "vmsvga",
            "--boot1", "disk", "--boot2", "none", "--boot3", "none", "--boot4", "none",
            "--rtc-use-utc", "on",  # Linux reads the hardware clock as UTC
            # The seed is served on the host's loopback, which VirtualBox 7's NAT hides from a VM by
            # default: reachable while the template is built, hidden again before its snapshot.
            "--nat-localhostreachable1", "on",
            # The image's kernel writes its console to ttyS0: logged to a file while the template is
            # built, for a failed first boot to be read; disconnected before the snapshot.
            "--uart1", "0x3F8", "4", "--uartmode1", "file", str(out / f"{name}-serial.log"))
        run(vbox, "storagectl", name, "--name", "SATA", "--add", "sata", "--controller", "IntelAhci",
            "--portcount", "1")
        run(vbox, "storageattach", name, "--storagectl", "SATA", "--port", "0", "--type", "hdd", "--medium", str(disk))

        step("seeding and booting it (its first boot takes a few minutes)")
        server, seed_port = serve_seed({"user-data": user_data(public_key).encode(),
                                        "meta-data": f"instance-id: {name}\nlocal-hostname: {name}\n".encode(),
                                        "vendor-data": b""})
        serial = "VBoxInternal/Devices/pcbios/0/Config/DmiSystemSerial"
        run(vbox, "setextradata", name, serial, f"ds=nocloud;s=http://10.0.2.2:{seed_port}/")
        run(vbox, "startvm", name, "--type", "headless")
        # A VM that cannot reach its seed waits on it for good: say so, rather than wait on SSH.
        if not server.fetched.wait(600):
            raise StepFailed("the VM did not fetch its seed within 10 minutes")
        first.unlink(missing_ok=True)
        ssh =["ssh", "-F", "none", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
               "-o", f"UserKnownHostsFile={first}", "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR", "-p", str(port), "root@127.0.0.1"]
        deadline = time.monotonic() + 900
        while run(*ssh, "cloud-init status --wait >/dev/null 2>&1; test -f /etc/cloud/cloud-init.disabled",
                  check=False, timeout=600).returncode != 0:
            if time.monotonic() > deadline:
                raise StepFailed("the VM did not finish its first boot within 15 minutes")
            time.sleep(5)

        step("recording its host key")
        host_key = run(*ssh, "cat /etc/ssh/ssh_host_ed25519_key.pub").stdout.split()
        if len(host_key) < 2 or host_key[0] != "ssh-ed25519":
            raise StepFailed("the VM printed no ed25519 host key")
        (out / "known_hosts").write_text(f"{name} {host_key[0]} {host_key[1]}\n")

        step("checking the sandbox a command will run in")
        probe = run(*ssh, "systemd-run --quiet --wait --pipe -p User=agent -p PrivateNetwork=yes "
                          "-p WorkingDirectory=/workspace sh -c 'id -un; ls /sys/class/net'").stdout.split()
        if probe != ["agent", "lo"]:
            raise StepFailed(f"a sandboxed command saw {probe}, not the user agent and lo alone")

        step("powering it off and snapshotting it")
        run(*ssh, "poweroff", check=False)
        deadline = time.monotonic() + 120
        while 'VMState="poweroff"' not in run(vbox, "showvminfo", name, "--machinereadable").stdout:
            if time.monotonic() > deadline:
                raise StepFailed("the VM did not power off within 2 minutes")
            time.sleep(2)
        run(vbox, "setextradata", name, serial)  # the seed is gone: no clone looks for it
        run(vbox, "modifyvm", name, "--natpf1", "delete", "ssh")  # each clone forwards its own port
        run(vbox, "modifyvm", name, "--uartmode1", "disconnected")  # a serial port, but no clone's file
        run(vbox, "modifyvm", name, "--nat-localhostreachable1", "off")  # no clone reaches the host's loopback
        run(vbox, "snapshot", name, "take", "base")

        step("recording its base disk's digest")
        digest = sha256(disk)
        run(vbox, "setextradata", name, "agentsdk/digest", digest)
        reference = f"{name}@sha256:{digest}"
        (out / "image.txt").write_text(reference + "\n")
        print(f"[OK] template {name} built\n  WorkspaceSpec.image = {reference}\n"
              f"  VirtualBoxProvider({name!r}, {str(key)!r})")
        return 0
    except (StepFailed, OSError, subprocess.SubprocessError) as exc:
        print(f"[FAIL] {exc}", flush=True)
        if created:
            print(f"  the VM {name!r} is left as it is, for you to inspect or delete", flush=True)
        return 1
    finally:
        first.unlink(missing_ok=True)
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
