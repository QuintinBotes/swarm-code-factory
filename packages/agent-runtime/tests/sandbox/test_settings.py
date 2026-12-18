"""Settings env-binding (SCF_SANDBOX_*)."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    LocalSandboxProvider,
    SandboxError,
    SandboxSettings,
    SandboxStartupError,
    SandboxTierNotAllowed,
    build_sandbox_provider,
    resolve_sandbox_settings,
)
from scf_agent.sandbox.settings import DEV_ENVIRONMENTS
from scf_contracts import SandboxKind, SandboxNetwork


def test_defaults() -> None:
    s = SandboxSettings()
    assert s.kind is SandboxKind.CONTAINER
    assert SandboxSettings.from_env({}).kind is SandboxKind.CONTAINER
    assert s.docker_host == "tcp://docker-proxy:2375"
    assert s.network is SandboxNetwork.NONE
    assert s.egress_proxy == "http://sandbox-proxy:3128"
    assert s.output_cap_bytes == 262144
    assert s.run_uid == 10001
    assert s.resolved_allowed_images() == (
        s.image_python,
        s.image_node,
        s.image_go,
        s.image_rust,
        s.image_dotnet,
        s.image_polyglot,
    )


def test_from_env_overrides() -> None:
    env = {
        "SCF_SANDBOX_KIND": "container",
        "SCF_SANDBOX_DOCKER_HOST": "tcp://docker-proxy:2375",
        "SCF_SANDBOX_MEMORY_MB": "8192",
        "SCF_SANDBOX_CPUS": "4.0",
        "SCF_SANDBOX_NETWORK": "egress",
        "SCF_SANDBOX_ALLOWED_IMAGES": "a:1,b:2",
        "SCF_SANDBOX_EGRESS_ALLOWLIST": "pypi.org,files.pythonhosted.org",
        "SCF_SANDBOX_EGRESS_PROXY": "http://proxy.internal:3128",
        "SCF_SANDBOX_OUTPUT_CAP_BYTES": "1024",
        "SCF_SANDBOX_MAX_TTL_SECONDS": "60",
    }
    s = SandboxSettings.from_env(env)
    assert s.kind is SandboxKind.CONTAINER
    assert s.memory_mb == 8192
    assert s.cpus == 4.0
    assert s.network is SandboxNetwork.EGRESS
    assert s.resolved_allowed_images() == ("a:1", "b:2")
    assert s.egress_allowlist == ("pypi.org", "files.pythonhosted.org")
    assert s.egress_proxy == "http://proxy.internal:3128"
    provider = build_sandbox_provider(s, docker_client=object())
    assert isinstance(provider, ContainerSandboxProvider)
    assert provider._egress_proxy == s.egress_proxy
    assert s.output_cap_bytes == 1024
    assert s.max_ttl_seconds == 60


@pytest.mark.parametrize("environment", ["production", "staging", "Production"])
def test_worktree_outside_development_is_refused(monkeypatch, environment: str) -> None:
    """#184: settings and the provider both refuse the host-process tier."""
    env = {"SCF_SANDBOX_KIND": "worktree", "SCF_ENVIRONMENT": environment}
    with pytest.raises(
        SandboxTierNotAllowed, match="SCF_SANDBOX_KIND=worktree is development-only"
    ):
        SandboxSettings.from_env(env)
    monkeypatch.setenv("SCF_ENVIRONMENT", environment)
    with pytest.raises(SandboxTierNotAllowed, match="SCF_SANDBOX_KIND"):
        build_sandbox_provider(SandboxSettings(kind=SandboxKind.WORKTREE))
    assert issubclass(SandboxTierNotAllowed, SandboxError)


def test_the_deprecated_environment_alias_is_honoured() -> None:
    env = {"SCF_SANDBOX_KIND": "worktree", "SCF_ENV": "production"}
    with pytest.raises(SandboxTierNotAllowed):
        SandboxSettings.from_env(env)


@pytest.mark.parametrize("environment", [None, "", *sorted(DEV_ENVIRONMENTS), "Development"])
def test_worktree_set_explicitly_in_development_is_allowed(
    monkeypatch, environment: str | None
) -> None:
    env = {"SCF_SANDBOX_KIND": "worktree"}
    if environment is None:
        monkeypatch.delenv("SCF_ENVIRONMENT", raising=False)
    else:
        env["SCF_ENVIRONMENT"] = environment
        monkeypatch.setenv("SCF_ENVIRONMENT", environment)
    monkeypatch.delenv("SCF_ENV", raising=False)
    settings = SandboxSettings.from_env(env)
    assert settings.kind is SandboxKind.WORKTREE
    assert isinstance(build_sandbox_provider(settings), LocalSandboxProvider)


def test_container_tiers_are_allowed_in_production() -> None:
    for kind in ("container", "gvisor", "microvm"):
        env = {"SCF_SANDBOX_KIND": kind, "SCF_ENVIRONMENT": "production"}
        assert SandboxSettings.from_env(env).kind.value == kind


def test_an_unknown_tier_fails_at_settings_construction() -> None:
    with pytest.raises(ValueError, match="bogus"):
        SandboxSettings.from_env({"SCF_SANDBOX_KIND": "bogus"})


def test_the_development_names_match_the_api() -> None:
    service = pytest.importorskip("scf_api.auth.service")
    assert DEV_ENVIRONMENTS == service._DEV_ENVIRONMENTS


def test_the_default_tier_with_an_unreachable_daemon_is_loud() -> None:
    """#184 criterion 3: the new default never yields the host-process provider."""
    settings = SandboxSettings.from_env({"SCF_SANDBOX_DOCKER_HOST": "tcp://127.0.0.1:1"})
    provider = build_sandbox_provider(settings)
    assert isinstance(provider, ContainerSandboxProvider)
    spec = resolve_sandbox_settings(
        settings,
        None,
        language="python",
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        host_worktree_path="/tmp/unused",
    )
    assert spec.kind is SandboxKind.CONTAINER
    with pytest.raises(SandboxStartupError):
        asyncio.run(provider.create(spec))


def test_image_for_language() -> None:
    s = SandboxSettings()
    assert s.image_for("typescript") == s.image_node
    assert s.image_for("golang") == s.image_go
    assert s.image_for("Rust") == s.image_rust
    assert s.image_for("csharp") == s.image_dotnet
    assert s.image_for("polyglot") == s.image_polyglot
    assert s.image_for(None) == s.image_python


def test_the_toolchain_images_come_from_env() -> None:
    s = SandboxSettings.from_env(
        {
            "SCF_SANDBOX_IMAGE_RUST": "r:1",
            "SCF_SANDBOX_IMAGE_DOTNET": "d:1",
            "SCF_SANDBOX_IMAGE_POLYGLOT": "p:1",
        }
    )
    assert (s.image_rust, s.image_dotnet, s.image_polyglot) == ("r:1", "d:1", "p:1")


@pytest.mark.parametrize(
    ("languages", "toolchain"),
    [
        ([], "python"),
        (["yaml", "markdown"], "python"),
        (["typescript"], "node"),
        (["typescript", "javascript"], "node"),
        (["rust"], "rust"),
        (["F#"], "dotnet"),
        (["rust", "typescript"], "polyglot"),
        (["python", "go", "yaml"], "polyglot"),
        (["csharp", "typescript"], "polyglot"),
    ],
)
def test_a_repositorys_languages_select_one_toolchain_image(
    languages: list[str], toolchain: str
) -> None:
    """#598: one toolchain gets its image; more than one gets the polyglot image."""
    from scf_agent.sandbox.settings import sandbox_toolchain

    assert sandbox_toolchain(languages) == toolchain
