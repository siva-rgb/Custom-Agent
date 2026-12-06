"""Where scripts/vm/build_template.py left the template: for the examples that run on VirtualBox."""

from __future__ import annotations

import os
from pathlib import Path

from agentsdk.workspace.virtualbox import VirtualBoxProvider, _vboxmanage

VM_HOME = Path(os.environ.get("AGENTSDK_VM_HOME") or Path.home() / ".agentsdk" / "vm")  # empty: the default


def ready() -> str | None:
    """Why an example cannot use VirtualBox here, or None."""
    if _vboxmanage() is None:
        return "virtualbox not ready: VBoxManage not found"
    if not (VM_HOME / "image.txt").exists() or not (VM_HOME / "id_ed25519").exists():
        return "virtualbox not ready: no template (run scripts/vm/build_template.py)"
    return None


def image() -> str:
    """The template's `WorkspaceSpec.image`: `<template>@sha256:<its base disk's digest>`."""
    return (VM_HOME / "image.txt").read_text().strip()


def provider() -> VirtualBoxProvider:
    return VirtualBoxProvider(image().partition("@")[0], VM_HOME / "id_ed25519")
