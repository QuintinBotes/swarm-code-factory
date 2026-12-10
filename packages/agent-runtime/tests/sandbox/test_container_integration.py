"""Real-daemon container integration tests (F19 — @pytest.mark.docker).

These exercise the hardening matrix, cross-task isolation, network posture,
timeout/oom, uid round-trip and teardown against a **live** Docker daemon with the
curated sandbox images present. They are the Docker-gated CI tier: opt in with
``SCF_SANDBOX_DOCKER_TESTS=1`` (building/pulling images needs network, so the
default offline gate skips them — parked, never faked).
"""

from __future__ import annotations

import contextlib
import uuid

import pytest

from scf_agent.sandbox import ContainerSandboxProvider, SandboxStartupError
from scf_contracts import SandboxKind, SandboxNetwork, SandboxSpec
from scf_contracts.env import getenv

pytestmark = pytest.mark.docker

_OPT_IN = getenv("SCF_SANDBOX_DOCKER_TESTS") == "1"
_SANDBOX_IMAGE = getenv("SCF_SANDBOX_IMAGE_PYTHON", "")

skip_unless_docker = pytest.mark.skipif(
    not (_OPT_IN and _SANDBOX_IMAGE),
    reason=(
        "PARKED: real-daemon sandbox tests need SCF_SANDBOX_DOCKER_TESTS=1 + a "
        "curated SCF_SANDBOX_IMAGE_PYTHON; image pulls need network unavailable "
        "in the offline gate. Run in the Docker-gated CI job to close."
    ),
)


def _spec(volume: str, subpath: str) -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path="/workspace",
        worktree_volume=volume,
        worktree_subpath=subpath,
        image=_SANDBOX_IMAGE,
    )


@skip_unless_docker
async def test_container_inspect_hardening(real_docker, run_volume) -> None:
    """AC3 — inspect shows the hardening matrix on a real container."""
    client, created = real_docker
    provider = ContainerSandboxProvider(client=client)
    spec = _spec(run_volume, "run")
    session = await provider.create(spec)
    created.append(f"scf-sbx-{spec.agent_run_id}")
    info = client.containers.get(session.sandbox_id).attrs
    host_config = info["HostConfig"]
    assert info["Config"]["User"] == "10001:10001"
    assert host_config["ReadonlyRootfs"] is True
    assert "ALL" in host_config["CapDrop"]
    assert any("no-new-privileges" in opt for opt in host_config["SecurityOpt"])
    assert info["Config"]["Labels"]["scf.sandbox"] == "true"
    await session.teardown(reason="completed")


@skip_unless_docker
async def test_network_none_blocks_egress(real_docker, run_volume) -> None:
    """AC5 — with network=none, outbound DNS/egress fails inside the container."""
    client, created = real_docker
    provider = ContainerSandboxProvider(client=client)
    spec = _spec(run_volume, "run")
    session = await provider.create(spec)
    created.append(f"scf-sbx-{spec.agent_run_id}")
    out = await session.run("getent hosts pypi.org", cwd="/workspace", timeout_s=20)
    assert out.exit_code != 0
    await session.teardown(reason="completed")


@skip_unless_docker
async def test_the_sandbox_user_can_write_home(real_docker, run_volume) -> None:
    """#660: HOME is a tmpfs over an image directory; uid 10001 must be able to write it."""
    client, created = real_docker
    provider = ContainerSandboxProvider(client=client)
    spec = _spec(run_volume, "run")
    session = await provider.create(spec)
    created += [f"scf-sbx-{spec.agent_run_id}", f"forge-sbx-{spec.agent_run_id}"]
    out = await session.run(
        'touch "$HOME/.probe" && mkdir -p "$HOME/.cache/x" && id -u',
        cwd="/workspace",
        timeout_s=20,
    )
    assert out.exit_code == 0, out.stderr
    assert out.stdout.strip() == "10001"
    await session.teardown(reason="completed")


@skip_unless_docker
async def test_the_python_image_answers_to_python(real_docker, run_volume) -> None:
    """#663: a tests_command of ``python -m ...`` needs ``python``, not only ``python3``."""
    client, created = real_docker
    provider = ContainerSandboxProvider(client=client)
    spec = _spec(run_volume, "run")
    session = await provider.create(spec)
    created += [f"scf-sbx-{spec.agent_run_id}", f"forge-sbx-{spec.agent_run_id}"]
    out = await session.run("id -u && python --version", cwd="/workspace", timeout_s=20)
    assert out.exit_code == 0, out.stderr
    uid, name, version = out.stdout.split()
    assert (uid, name) == ("10001", "Python")
    assert version.startswith("3.")
    await session.teardown(reason="completed")


#: Serves on a loopback port and fetches from it, as an end-to-end check's app would.
_REACH_LOOPBACK = (
    'python3 -c "import http.server, threading, urllib.request; '
    "s = http.server.HTTPServer(('127.0.0.1', 0), http.server.SimpleHTTPRequestHandler); "
    "threading.Thread(target=s.serve_forever, daemon=True).start(); "
    "urllib.request.urlopen(f'http://127.0.0.1:{s.server_port}/', timeout=5)\""
)
#: Connects to an outside address by IP, so a missing resolver cannot explain a failure.
_REACH_OUTSIDE = (
    "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)\""
)


@skip_unless_docker
async def test_network_none_keeps_loopback_and_nothing_else(real_docker, run_volume) -> None:
    """#404 criterion 5: the e2e check's posture reaches a local port, not the outside."""
    client, created = real_docker
    provider = ContainerSandboxProvider(client=client)
    spec = _spec(run_volume, "run")
    session = await provider.create(spec)
    created.append(f"scf-sbx-{spec.agent_run_id}")
    local = await session.run(_REACH_LOOPBACK, cwd="/workspace", timeout_s=20)
    outside = await session.run(_REACH_OUTSIDE, cwd="/workspace", timeout_s=20)
    assert local.exit_code == 0, local.stderr
    assert outside.exit_code != 0
    await session.teardown(reason="completed")


@skip_unless_docker
async def test_egress_joins_only_the_internal_network_with_the_proxy_env(
    real_docker, run_volume
) -> None:
    """AC6 — an egress sandbox is on the egress network alone, never ``bridge``."""
    client, _ = real_docker
    network = client.networks.create(f"scf-test-egress-{uuid.uuid4().hex[:8]}", internal=True)
    spec = _spec(run_volume, "run").model_copy(update={"network": SandboxNetwork.EGRESS})
    try:
        provider = ContainerSandboxProvider(
            client=client, egress_network=network.name, egress_proxy="http://sandbox-proxy:3128"
        )
        session = await provider.create(spec)
        info = client.containers.get(session.sandbox_id).attrs
        assert info["HostConfig"]["NetworkMode"] == network.name
        assert set(info["NetworkSettings"]["Networks"]) == {network.name}
        outside = await session.run(_REACH_OUTSIDE, cwd="/workspace", timeout_s=20)
        assert outside.exit_code != 0
        env = await session.run("env", cwd="/workspace", timeout_s=20)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            assert f"{name}=http://sandbox-proxy:3128" in env.stdout.splitlines()
        assert "NO_PROXY=localhost,127.0.0.1" in env.stdout.splitlines()
    finally:
        with contextlib.suppress(Exception):  # the network cannot go while a container is on it
            client.containers.get(f"scf-sbx-{spec.agent_run_id}").remove(force=True)
        network.remove()


@skip_unless_docker
async def test_a_commands_exit_status_is_the_daemons(real_docker, run_volume, monkeypatch) -> None:
    client, created = real_docker
    spec = _spec(run_volume, "run")
    session = await ContainerSandboxProvider(client=client).create(spec)
    created.append(f"scf-sbx-{spec.agent_run_id}")
    start = client.api.exec_start

    def detached(exec_id: str, **_: object):
        start(exec_id, detach=True)
        return iter(())

    monkeypatch.setattr(client.api, "exec_start", detached)
    out = await session.run("sleep 3; exit 3", cwd="/workspace", timeout_s=30)
    assert out.exit_code == 3
    out = await session.run("sleep 30", cwd="/workspace", timeout_s=2)
    assert out.timed_out
    await session.teardown(reason="completed")


def test_unreachable_daemon_is_loud() -> None:
    """AC18 (always-on) — an unreachable proxy raises rather than downgrading."""
    import asyncio

    provider = ContainerSandboxProvider(docker_host="tcp://127.0.0.1:1")
    with pytest.raises(SandboxStartupError):
        asyncio.run(provider.create(_spec("forge_repos", "run")))
