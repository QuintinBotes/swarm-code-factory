"""Real-runtime kernel-boundary integration tests (F34 — @pytest.mark.gvisor /
@pytest.mark.firecracker).

These exercise ACs 6-11 against a **live** daemon with the gVisor (``runsc``)
and Kata+Firecracker (``kata-fc``) OCI runtimes registered — a virtualization-
enabled CI tier (bare metal or nested virt). They are opt-in via
``FORGE_SANDBOX_DOCKER_TESTS=1`` + a curated image, and skip (parked, never
faked) when the runtime is unregistered or ``/dev/kvm`` is absent.
"""

from __future__ import annotations

import os
import uuid

import pytest

from scf_agent.sandbox import GvisorSandboxProvider, MicroVMSandboxProvider
from scf_contracts import SandboxKind, SandboxSpec
from scf_contracts.env import getenv

_OPT_IN = getenv("FORGE_SANDBOX_DOCKER_TESTS") == "1"
_SANDBOX_IMAGE = getenv("FORGE_SANDBOX_IMAGE_PYTHON", "")

skip_unless_docker = pytest.mark.skipif(
    not (_OPT_IN and _SANDBOX_IMAGE),
    reason=(
        "PARKED: real-runtime kernel-boundary tests need FORGE_SANDBOX_DOCKER_TESTS=1 "
        "+ a curated FORGE_SANDBOX_IMAGE_PYTHON on a virtualization-enabled runner "
        "(runsc / kata-fc registered, /dev/kvm for microvm). Run in the "
        "virtualization-gated CI job to close."
    ),
)


def _spec(kind: SandboxKind, runtime: str, volume: str) -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=kind,
        host_worktree_path="/workspace",
        worktree_volume=volume,
        worktree_subpath="run",
        image=_SANDBOX_IMAGE,
        runtime=runtime,
    )


@pytest.mark.gvisor
@skip_unless_docker
async def test_gvisor_inspect_runtime(real_gvisor, run_volume) -> None:
    """AC6 — HostConfig.Runtime == runsc on the live container."""
    client, created = real_gvisor
    provider = GvisorSandboxProvider(client=client)
    spec = _spec(SandboxKind.GVISOR, "runsc", run_volume)
    session = await provider.create(spec)
    created.append(f"forge-sbx-{spec.agent_run_id}")
    info = client.containers.get(session.sandbox_id).attrs
    assert info["HostConfig"]["Runtime"] == "runsc"
    await session.teardown(reason="completed")


@pytest.mark.gvisor
@skip_unless_docker
async def test_gvisor_kernel_boundary(real_gvisor, run_volume) -> None:
    """AC6 — /proc/version identifies gVisor's userspace kernel."""
    client, created = real_gvisor
    provider = GvisorSandboxProvider(client=client)
    spec = _spec(SandboxKind.GVISOR, "runsc", run_volume)
    session = await provider.create(spec)
    created.append(f"forge-sbx-{spec.agent_run_id}")
    out = await session.run("cat /proc/version", cwd="/workspace", timeout_s=30)
    assert out.exit_code == 0
    assert "gVisor" in out.stdout
    await session.teardown(reason="completed")


@pytest.mark.firecracker
@skip_unless_docker
async def test_microvm_inspect_runtime(real_firecracker, run_volume) -> None:
    """AC7 — HostConfig.Runtime == kata-fc on the live container."""
    client, created = real_firecracker
    provider = MicroVMSandboxProvider(client=client)
    spec = _spec(SandboxKind.MICROVM, "kata-fc", run_volume)
    session = await provider.create(spec)
    created.append(f"forge-sbx-{spec.agent_run_id}")
    info = client.containers.get(session.sandbox_id).attrs
    assert info["HostConfig"]["Runtime"] == "kata-fc"
    await session.teardown(reason="completed")


@pytest.mark.firecracker
@skip_unless_docker
async def test_microvm_separate_kernel(real_firecracker, run_volume) -> None:
    """AC7 — the guest `uname -r` differs from the host kernel."""
    client, created = real_firecracker
    provider = MicroVMSandboxProvider(client=client)
    spec = _spec(SandboxKind.MICROVM, "kata-fc", run_volume)
    session = await provider.create(spec)
    created.append(f"forge-sbx-{spec.agent_run_id}")
    assert session.guest_kernel_version, "guest kernel must be captured post-start"
    assert session.guest_kernel_version != os.uname().release
    await session.teardown(reason="completed")
