"""Run checkouts live on the worktree volume; a container sandbox mounts one run's (#237)."""

from __future__ import annotations

import subprocess
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scf_agent.sandbox import ContainerSandboxProvider, SandboxStartupError
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, SandboxKind
from scf_worker import run_workspace
from scf_worker.run_workspace import prepared_workspace, resolve_sandbox

IMAGE = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "sample"
    root.mkdir()
    (root / "README.md").write_text("sample\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def volume(tmp_path: Path) -> Path:
    root = tmp_path / "worktrees"
    root.mkdir()
    return root


class _Daemon:
    """Just enough of ``docker.DockerClient`` for one container sandbox session."""

    def __init__(self) -> None:
        self.containers = self
        self.created: list[dict[str, Any]] = []

    def version(self) -> dict[str, str]:
        return {"ApiVersion": "1.47"}

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.created.append(kwargs)
        return SimpleNamespace(id="cid", start=lambda: None, remove=lambda force=False: None)


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> _Daemon:
    fake = _Daemon()
    monkeypatch.setattr(
        run_workspace,
        "build_sandbox_provider",
        lambda settings: ContainerSandboxProvider(client=fake),
    )
    return fake


def _container(root: Path | None) -> SandboxSettings:
    return SandboxSettings(
        kind=SandboxKind.CONTAINER, worktree_root=str(root or ""), image_python=IMAGE
    )


def _prepare(repo: Path, settings: SandboxSettings) -> Any:
    return prepared_workspace(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )


def test_a_set_root_holds_the_checkout_in_a_per_run_directory_removed_on_exit(
    repo: Path, volume: Path
) -> None:
    settings = SandboxSettings(kind=SandboxKind.WORKTREE, worktree_root=str(volume))
    with _prepare(repo, settings) as workspace:
        assert workspace is not None
        run_dir = workspace.path.parent
        assert run_dir.parent == volume
        assert (workspace.path / "README.md").is_file()
    assert not run_dir.exists()
    assert list(volume.iterdir()) == []


def test_an_unset_root_keeps_the_worktree_tier_in_the_temp_directory(repo: Path) -> None:
    with _prepare(repo, SandboxSettings(kind=SandboxKind.WORKTREE)) as workspace:
        assert workspace is not None
        assert workspace.path.parent.parent == Path(tempfile.gettempdir())


def test_a_container_sandbox_mounts_only_the_runs_subpath(
    repo: Path, volume: Path, daemon: _Daemon
) -> None:
    with _prepare(repo, _container(volume)) as workspace:
        assert workspace is not None
        subpath = workspace.path.relative_to(volume).as_posix()
    [created] = daemon.created
    [mount] = created["mounts"]
    assert mount["Target"] == "/workspace"
    assert mount["Source"] == "scf_repos"
    assert mount["VolumeOptions"] == {"Subpath": subpath}


def test_a_root_that_is_a_directory_of_the_volume_mounts_from_there(
    repo: Path, volume: Path, daemon: _Daemon
) -> None:
    """A run Job sees only its area; its sandbox pods mount from the whole claim (#241)."""
    settings = _container(volume).model_copy(update={"worktree_subpath": "runs/a"})
    with _prepare(repo, settings) as workspace:
        assert workspace is not None
        subpath = workspace.path.relative_to(volume).as_posix()
    [mount] = daemon.created[0]["mounts"]
    assert mount["VolumeOptions"] == {"Subpath": f"runs/a/{subpath}"}


def test_the_spec_given_to_the_provider_names_the_runs_subpath(
    repo: Path, volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    real = ContainerSandboxProvider.create

    async def create(self: ContainerSandboxProvider, spec: Any) -> Any:
        seen.append(spec)
        return await real(self, spec)

    monkeypatch.setattr(ContainerSandboxProvider, "create", create)
    monkeypatch.setattr(
        run_workspace,
        "build_sandbox_provider",
        lambda settings: ContainerSandboxProvider(client=_Daemon()),
    )
    with _prepare(repo, _container(volume)) as workspace:
        assert workspace is not None
        assert [spec.worktree_subpath for spec in seen] == [
            workspace.path.relative_to(volume).as_posix()
        ]


def test_a_container_sandbox_without_a_root_fails_naming_the_setting(
    repo: Path, daemon: _Daemon
) -> None:
    with (
        pytest.raises(SandboxStartupError, match="SCF_SANDBOX_WORKTREE_ROOT"),
        _prepare(repo, _container(None)),
    ):
        pass
    assert daemon.created == []


def test_a_checkout_outside_the_root_fails_naming_the_setting(tmp_path: Path, volume: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    for checkout in (outside, volume):  # the root itself would mount every run
        with pytest.raises(SandboxStartupError, match="SCF_SANDBOX_WORKTREE_ROOT"):
            resolve_sandbox(
                checkout,
                None,
                run_id=uuid.uuid4(),
                workspace_id=uuid.uuid4(),
                settings=_container(volume),
            )


def test_two_concurrent_runs_get_disjoint_subpaths(
    repo: Path, volume: Path, daemon: _Daemon
) -> None:
    with _prepare(repo, _container(volume)) as first, _prepare(repo, _container(volume)) as second:
        assert first is not None and second is not None
        assert first.path != second.path
    a, b = (c["mounts"][0]["VolumeOptions"]["Subpath"] for c in daemon.created)
    assert not a.startswith(b) and not b.startswith(a)
