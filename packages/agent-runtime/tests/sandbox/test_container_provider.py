"""Container provider unit tests (fake Docker client) — AC3,4,7,8,9,16,18."""

from __future__ import annotations

import asyncio
import shlex
import time
import uuid

import pytest
from _sandbox_fakes import FakeDockerClient, FakeExecResult

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    SandboxExecError,
    SandboxSettings,
    SandboxStartupError,
    build_sandbox_provider,
)
from scf_contracts import SandboxKind, SandboxNetwork, SandboxSpec


async def test_create_args_hardening(fake_docker_client: FakeDockerClient, container_spec) -> None:
    """AC3/AC4 — create kwargs carry the full hardening matrix + single mount."""
    provider = ContainerSandboxProvider(client=fake_docker_client)
    await provider.create(container_spec)

    kwargs = fake_docker_client.create_kwargs
    assert kwargs is not None
    assert kwargs["user"] == "10001:10001"
    assert kwargs["read_only"] is True
    assert kwargs["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in kwargs["security_opt"]
    assert kwargs["mem_limit"] == "4096m"
    assert kwargs["nano_cpus"] == 2_000_000_000
    assert kwargs["pids_limit"] == 512
    assert kwargs["network_mode"] == "none"
    assert kwargs["labels"]["scf.sandbox"] == "true"
    assert kwargs["labels"]["scf.agent_run_id"] == str(container_spec.agent_run_id)
    assert kwargs["name"] == f"scf-sbx-{container_spec.agent_run_id}"

    # Exactly one mount, targeting /workspace at the run's subpath.
    mounts = kwargs["mounts"]
    assert len(mounts) == 1
    assert mounts[0]["Target"] == "/workspace"
    assert mounts[0]["Source"] == "scf_repos"
    assert mounts[0]["VolumeOptions"]["Subpath"] == "runA/tree"

    # The container was actually started.
    assert fake_docker_client.created[0].started is True


async def test_every_tmpfs_is_writable_by_the_sandbox_user(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """#660: a tmpfs over an image directory (HOME) is otherwise root 0755."""
    await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)

    tmpfs = fake_docker_client.create_kwargs["tmpfs"]
    assert {"/tmp", "/home/forge"} <= set(tmpfs)
    home = tmpfs["/home/forge"].split(",")
    assert f"uid={container_spec.run_as_uid}" in home
    assert f"gid={container_spec.run_as_gid}" in home
    assert tmpfs["/tmp"].startswith("size=")


async def test_a_setup_sandbox_is_named_for_the_registries_it_may_reach(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """#693: sandbox-proxy reads a setup's registries from its container's name."""
    spec = container_spec.model_copy(
        update={"network": SandboxNetwork.EGRESS, "registries": ["npm", "crates"]}
    )
    await ContainerSandboxProvider(client=fake_docker_client).create(spec)
    name = f"scf-setup-{spec.agent_run_id.hex}.npm.crates"
    assert fake_docker_client.create_kwargs["name"] == name


async def test_a_sandbox_with_package_caches_mounts_them_beside_its_checkout(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """#693: what a setup downloads is on the volume, where the checks' sandbox finds it."""
    provider = ContainerSandboxProvider(client=fake_docker_client)
    await provider.create(container_spec.model_copy(update={"deps_subpath": "runA/deps"}))
    kwargs = fake_docker_client.create_kwargs
    assert {m["Target"]: m["VolumeOptions"]["Subpath"] for m in kwargs["mounts"]} == {
        "/workspace": "runA/tree",
        "/deps": "runA/deps",
    }
    assert kwargs["environment"]["CARGO_HOME"] == "/deps/cargo"
    assert kwargs["environment"]["CARGO_TARGET_DIR"] == "/deps/target"
    assert kwargs["environment"]["npm_config_store_dir"] == "/deps/pnpm"

    with pytest.raises(SandboxStartupError, match="refusing worktree subpath"):
        await provider.create(container_spec.model_copy(update={"deps_subpath": "../other"}))


async def test_an_empty_subpath_is_refused_before_any_container(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """#237 — never mount the whole worktree volume (every run's checkout)."""
    provider = ContainerSandboxProvider(client=fake_docker_client)
    with pytest.raises(SandboxStartupError, match="SCF_SANDBOX_WORKTREE_ROOT"):
        await provider.create(container_spec.model_copy(update={"worktree_subpath": ""}))
    assert fake_docker_client.created == []


@pytest.mark.parametrize(("api", "ok"), [("1.44", False), ("", False), ("1.45", True)])
async def test_preflight_needs_an_engine_that_mounts_volume_subpaths(api: str, ok: bool) -> None:
    """#237 — Engine 26.1 (API 1.45) is the first to honour a volume subpath."""
    preflight = ContainerSandboxProvider(client=FakeDockerClient(api_version=api)).preflight()
    if ok:
        await preflight
    else:
        with pytest.raises(SandboxStartupError, match=r"26\.1"):
            await preflight


async def test_run_command_shape_and_timeout(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """AC7/AC8 — only the literal command is interpolated; exit 124 => timed_out."""
    fake_docker_client.exec_results = [FakeExecResult(exit_code=124, stdout=b"", stderr=b"")]
    provider = ContainerSandboxProvider(client=fake_docker_client)
    session = await provider.create(container_spec)

    out = await session.run("pytest -q", cwd="/workspace", timeout_s=30)
    call = fake_docker_client.exec_create_calls[0]
    quoted = shlex.quote("umask 0000; pytest -q")
    assert call["cmd"] == [
        "/bin/sh",
        "-lc",
        f"timeout --kill-after=10s 30s sh -lc {quoted}",
    ]
    assert call["kwargs"]["user"] == "10001:10001"
    assert call["kwargs"]["workdir"] == "/workspace"
    assert out.timed_out is True
    assert out.exit_code == 124
    assert out.sandbox_kind is SandboxKind.CONTAINER
    assert out.container_id == session.sandbox_id


async def test_run_demux_stdout_stderr(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    fake_docker_client.exec_results = [
        FakeExecResult(exit_code=0, stdout=b"out-data", stderr=b"err-data")
    ]
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    out = await session.run("echo hi", cwd="/workspace", timeout_s=30)
    assert out.stdout == "out-data"
    assert out.stderr == "err-data"
    assert out.exit_code == 0


async def test_the_daemon_gives_a_commands_exit_status(
    fake_docker_client: FakeDockerClient, container_spec, monkeypatch
) -> None:
    monkeypatch.setattr("scf_agent.sandbox.container.time.sleep", lambda _: None)
    reports = [
        {"ExitCode": None, "Running": True},
        {"ExitCode": None, "Running": True},
        {"ExitCode": 3, "Running": False},
    ]
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    monkeypatch.setattr(fake_docker_client.api, "exec_inspect", lambda _: reports.pop(0))
    out = await session.run("make test", cwd="/workspace", timeout_s=30)
    assert out.exit_code == 3


async def test_a_command_still_running_at_its_limit_is_killed(
    fake_docker_client: FakeDockerClient, container_spec, monkeypatch
) -> None:
    monkeypatch.setattr("scf_agent.sandbox.container._KILL_GRACE_SECONDS", -5)  # no grace
    polls: list[int] = []

    def still_running(_: str) -> dict[str, object]:
        polls.append(1)
        return {"ExitCode": None, "Running": True}

    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    monkeypatch.setattr(fake_docker_client.api, "exec_inspect", still_running)
    started = time.monotonic()
    out = await session.run("make test", cwd="/workspace", timeout_s=1)
    assert time.monotonic() - started < 10
    assert (out.timed_out, out.exit_code) == (True, 124)
    assert fake_docker_client.created[0].killed
    await asyncio.sleep(1.5)
    seen = len(polls)
    await asyncio.sleep(1.5)
    assert len(polls) == seen  # nothing waits for it any more


@pytest.mark.parametrize("report", [{"ExitCode": None, "Running": False}, {}])
async def test_a_command_with_no_exit_status_is_an_error(
    fake_docker_client: FakeDockerClient, container_spec, monkeypatch, report
) -> None:
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    monkeypatch.setattr(fake_docker_client.api, "exec_inspect", lambda _: report)
    with pytest.raises(SandboxExecError, match="exit status is unknown"):
        await session.run("make test", cwd="/workspace", timeout_s=30)


async def test_oom_killed_reported(fake_docker_client: FakeDockerClient, container_spec) -> None:
    """AC9 — OOMKilled inspect surfaces oom_killed=True without crashing."""
    fake_docker_client.exec_results = [FakeExecResult(exit_code=137, stdout=b"", stderr=b"")]
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    fake_docker_client.created[0].attrs = {"State": {"OOMKilled": True, "Status": "running"}}
    out = await session.run("python -c 'x=[0]*10**12'", cwd="/workspace", timeout_s=30)
    assert out.oom_killed is True
    assert out.exit_code == 137


async def test_teardown_removes_container(
    fake_docker_client: FakeDockerClient, container_spec
) -> None:
    """AC11 (unit) — teardown removes the container."""
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)
    assert session.removed is False
    await session.teardown(reason="completed")
    assert fake_docker_client.created[0].removed is True
    assert session.removed is True


@pytest.mark.parametrize(("status", "gone"), [(404, True), (500, False), (None, False)])
async def test_teardown_says_whether_the_container_is_gone(
    fake_docker_client: FakeDockerClient,
    container_spec,
    monkeypatch: pytest.MonkeyPatch,
    status: int | None,
    gone: bool,
) -> None:
    session = await ContainerSandboxProvider(client=fake_docker_client).create(container_spec)

    class Refused(Exception):
        status_code = status

    def remove(*, force: bool = False) -> None:
        raise Refused

    monkeypatch.setattr(fake_docker_client.created[0], "remove", remove)
    await session.teardown()
    assert session.removed is gone


async def test_env_carries_no_secrets(fake_docker_client: FakeDockerClient) -> None:
    """AC16 (unit) — only non-secret SandboxSpec.env reaches the container."""
    spec = SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path="/wt/tree",
        worktree_volume="scf_repos",
        worktree_subpath="runA/tree",
        image="ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0",
        env={"CI": "true", "LANG": "C.UTF-8"},
    )
    session = await ContainerSandboxProvider(client=fake_docker_client).create(spec)
    environment = fake_docker_client.create_kwargs["environment"]
    assert environment == {"CI": "true", "LANG": "C.UTF-8"}
    # exec env is exactly what the caller passes (no implicit secret injection).
    await session.run("env", cwd="/workspace", timeout_s=10, env={"PIP_NO_INPUT": "1"})
    exec_env = fake_docker_client.exec_create_calls[0]["kwargs"]["environment"]
    assert exec_env == {"PIP_NO_INPUT": "1"}
    blob = " ".join(str(v) for v in (*environment.values(), *exec_env.values()))
    for secret_marker in ("sk-ant", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "ghp_"):
        assert secret_marker not in blob


async def test_no_silent_downgrade_on_unreachable_daemon(container_spec) -> None:
    """AC18 — an unreachable daemon raises SandboxStartupError (no host fallback)."""
    # No injected client + a connection-refused host: _ensure_client must raise.
    provider = ContainerSandboxProvider(docker_host="tcp://127.0.0.1:1")
    with pytest.raises(SandboxStartupError):
        await provider.create(container_spec)


async def test_missing_image_raises_startup_error(
    fake_docker_client: FakeDockerClient,
) -> None:
    """A container spec without an image fails loudly (never a host fallback)."""
    spec = SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path="/wt/tree",
        image=None,
    )
    with pytest.raises(SandboxStartupError):
        await ContainerSandboxProvider(client=fake_docker_client).create(spec)


_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


@pytest.mark.parametrize(
    ("network", "network_mode", "proxied"),
    [(SandboxNetwork.NONE, "none", False), (SandboxNetwork.EGRESS, "forge_egress", True)],
)
async def test_create_kwargs_per_network_mode(
    fake_docker_client: FakeDockerClient,
    container_spec: SandboxSpec,
    network: SandboxNetwork,
    network_mode: str,
    proxied: bool,
) -> None:
    """AC6 (unit) — egress joins only the egress network, with the proxy env set."""
    spec = container_spec.model_copy(
        update={"network": network, "env": {"HTTPS_PROXY": "http://elsewhere:1", "KEEP": "1"}}
    )
    provider = ContainerSandboxProvider(
        client=fake_docker_client, egress_network="forge_egress", egress_proxy="http://px:3128"
    )
    await provider.create(spec)
    kwargs = fake_docker_client.create_kwargs
    env = kwargs["environment"]
    assert kwargs["network_mode"] == network_mode
    assert fake_docker_client.networks_got == []  # never attached to a second network
    assert env["KEEP"] == "1"
    if proxied:
        assert {name: env[name] for name in _PROXY_NAMES} == dict.fromkeys(
            _PROXY_NAMES, "http://px:3128"
        )
        assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1"
    else:
        assert env["HTTPS_PROXY"] == "http://elsewhere:1"  # no proxy without a network
        assert "HTTP_PROXY" not in env


def test_factory_returns_container_for_container_kind() -> None:
    provider = build_sandbox_provider(
        SandboxSettings(kind=SandboxKind.CONTAINER), docker_client=FakeDockerClient()
    )
    assert isinstance(provider, ContainerSandboxProvider)


@pytest.mark.parametrize("tier", ["container", "gvisor", "microvm"])
async def test_the_container_tiers_never_hand_a_command_the_github_app_variables(
    fake_docker_client: FakeDockerClient,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tier: str,
) -> None:
    """#186: the worker's SCF_GITHUB_* variables reach neither the container nor an exec."""
    from scf_agent.sandbox import GvisorSandboxProvider, MicroVMSandboxProvider
    from scf_agent.sandbox import microvm as microvm_module

    monkeypatch.setattr(microvm_module, "kvm_present", lambda device: True)
    monkeypatch.setenv("SCF_GITHUB_APP_ID", "99")
    monkeypatch.setenv("SCF_GITHUB_APP_PRIVATE_KEY_PATH", "/run/secrets/github-app.pem")
    fake_docker_client.registered_runtimes = ("runc", "runsc", "kata-fc")
    provider, spec = {
        "container": (ContainerSandboxProvider, "container_spec"),
        "gvisor": (GvisorSandboxProvider, "gvisor_spec"),
        "microvm": (MicroVMSandboxProvider, "microvm_spec"),
    }[tier]
    session = await provider(client=fake_docker_client).create(request.getfixturevalue(spec))

    await session.run("env", cwd="/workspace", timeout_s=10)

    environments = [
        fake_docker_client.create_kwargs["environment"],
        *(call["kwargs"].get("environment") or {} for call in fake_docker_client.exec_create_calls),
    ]
    assert fake_docker_client.exec_create_calls, "the command ran"
    assert not [name for env in environments for name in env if name.startswith("SCF_GITHUB_")]


@pytest.mark.parametrize("read_only", [True, False])
async def test_the_checkout_is_mounted_read_only_when_the_spec_says_so(
    fake_docker_client: FakeDockerClient, container_spec, read_only: bool
) -> None:
    spec = container_spec.model_copy(update={"read_only_workspace": read_only})
    await ContainerSandboxProvider(client=fake_docker_client).create(spec)
    assert fake_docker_client.create_kwargs["mounts"][0]["ReadOnly"] is read_only
