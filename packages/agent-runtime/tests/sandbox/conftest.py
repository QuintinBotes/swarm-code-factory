"""Fixtures for the F19 sandbox suite (fakes live in ``_sandbox_fakes``)."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _sandbox_fakes import FakeDockerClient, FakeObjectStore

from scf_agent.sandbox import detect_registered_runtimes
from scf_contracts import SandboxKind, SandboxResourceLimits, SandboxSpec


@pytest.fixture
def run_volume(tmp_path) -> Iterator[str]:
    """Real-daemon lanes: a worktree volume (bound to ``tmp_path``) holding the run dir ``run``."""
    docker = pytest.importorskip("docker")
    (tmp_path / "run").mkdir()
    client = docker.from_env()
    volume = client.volumes.create(
        name=f"scf-test-wt-{uuid.uuid4().hex[:8]}",
        driver="local",
        driver_opts={"type": "none", "o": "bind", "device": str(tmp_path)},
    )
    yield volume.name
    with contextlib.suppress(Exception):  # still in use if a test kept its container
        volume.remove(force=True)


@pytest.fixture
def fake_docker_client() -> FakeDockerClient:
    return FakeDockerClient()


@pytest.fixture
def fake_object_store() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def container_spec() -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path="/srv/worktrees/runA/tree",
        worktree_volume="forge_repos",
        worktree_subpath="runA/tree",
        image="ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0",
        limits=SandboxResourceLimits(cpus=2.0, memory_mb=4096, pids_limit=512, tmpfs_mb=1024),
    )


@pytest.fixture
def tmp_worktree(tmp_path) -> Iterator[str]:
    work = tmp_path / "tree"
    work.mkdir()
    yield str(work)


def _kernel_spec(kind: SandboxKind, runtime: str, **overrides) -> SandboxSpec:
    base = {
        "agent_run_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "kind": kind,
        "host_worktree_path": "/srv/worktrees/runA/tree",
        "worktree_volume": "forge_repos",
        "worktree_subpath": "runA/tree",
        "image": "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0",
        "limits": SandboxResourceLimits(cpus=2.0, memory_mb=4096, pids_limit=512, tmpfs_mb=1024),
        "runtime": runtime,
    }
    base.update(overrides)
    return SandboxSpec(**base)


@pytest.fixture
def gvisor_spec() -> SandboxSpec:
    return _kernel_spec(SandboxKind.GVISOR, "runsc")


@pytest.fixture
def microvm_spec() -> SandboxSpec:
    return _kernel_spec(SandboxKind.MICROVM, "kata-fc")


def _live_client_or_skip(required_runtime: str | None = None) -> Any:
    """A live daemon client; skip when the daemon or ``required_runtime`` is absent."""
    docker = pytest.importorskip("docker")
    client = docker.from_env()
    try:
        client.ping()
    except Exception as exc:  # daemon down -> skip the integration tier
        pytest.skip(f"docker daemon unreachable: {exc}")
    if required_runtime and required_runtime not in detect_registered_runtimes(client):
        pytest.skip(f"OCI runtime {required_runtime!r} not registered with the daemon")
    return client


def _with_cleanup(client: Any) -> Iterator[tuple[Any, list[str]]]:
    created: list[str] = []
    yield client, created
    for name in created:
        with contextlib.suppress(Exception):
            client.containers.get(name).remove(force=True)


@pytest.fixture
def real_docker() -> Iterator[tuple[Any, list[str]]]:
    yield from _with_cleanup(_live_client_or_skip())


@pytest.fixture
def real_gvisor() -> Iterator[tuple[Any, list[str]]]:
    yield from _with_cleanup(_live_client_or_skip("runsc"))


@pytest.fixture
def real_firecracker() -> Iterator[tuple[Any, list[str]]]:
    client = _live_client_or_skip("kata-fc")
    if not os.path.exists("/dev/kvm"):
        pytest.skip("/dev/kvm absent — microvm tier needs a KVM-capable host")
    yield from _with_cleanup(client)
