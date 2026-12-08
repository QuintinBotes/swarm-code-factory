"""A run records the sandbox tier its commands ran in on its ``agent_run`` row (#184).

Against SQLite and a host-process stand-in for the container provider: no Docker.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.run_workspace as run_workspace_module
from scf_agent.sandbox import LocalSandboxProvider
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, AgentRunResult, RunStatus, SandboxKind
from scf_db.base import Base
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.enums import SandboxKind as DbSandboxKind
from scf_worker.agent_runner import _record_run_outcome
from scf_worker.run_workspace import prepared_workspace

WS = uuid.UUID("00000000-0000-0000-0000-000000000184")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "sample"
    root.mkdir()
    (root / "README.md").write_text("sample\n")
    for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-q", "-m", "init")):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True
        )
    return root


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with session_factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
    yield session_factory
    engine.dispose()


def _tier(repo: Path, settings: SandboxSettings | None) -> SandboxKind | None:
    with prepared_workspace(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        run_id=uuid.uuid4(),
        workspace_id=WS,
        settings=settings,
    ) as workspace:
        assert workspace is not None
        return workspace.sandbox_kind


def test_an_explicit_worktree_tier_is_the_workspace_tier(repo: Path) -> None:
    assert _tier(repo, SandboxSettings(kind=SandboxKind.WORKTREE)) is SandboxKind.WORKTREE


def test_the_default_tier_is_container(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FORGE_SANDBOX_KIND", raising=False)
    # the container tier mounts the checkout from the worktree volume (#237)
    monkeypatch.setenv("FORGE_SANDBOX_WORKTREE_ROOT", str(tmp_path))
    built: list[SandboxKind] = []

    def provider(settings: SandboxSettings) -> LocalSandboxProvider:
        built.append(settings.kind)
        return LocalSandboxProvider()  # stands in for the daemon

    monkeypatch.setattr(run_workspace_module, "build_sandbox_provider", provider)
    assert _tier(repo, None) is SandboxKind.CONTAINER
    assert built == [SandboxKind.CONTAINER]


def _record(factory: sessionmaker[Session], artifacts: dict[str, object]) -> AgentRun:
    run_id = uuid.uuid4()
    with factory() as s:
        s.add(AgentRun(id=run_id, workspace_id=WS, status=DbRunStatus.RUNNING, inputs={}))
        s.commit()
    result = AgentRunResult(run_id=run_id, status=RunStatus.SUCCEEDED, artifacts=artifacts)
    _record_run_outcome(run_id, WS, result, session_factory=factory)
    with factory() as s:
        row = s.get(AgentRun, run_id)
        assert row is not None
        return row


@pytest.mark.parametrize("kind", ["worktree", "container", "gvisor"])
def test_the_outcome_records_the_runs_tier(factory: sessionmaker[Session], kind: str) -> None:
    assert _record(factory, {"sandbox_kind": kind}).sandbox_kind is DbSandboxKind(kind)


@pytest.mark.parametrize("artifacts", [{}, {"sandbox_kind": "bogus"}, {"sandbox_kind": [1]}])
def test_an_unknown_tier_never_fails_the_record(
    factory: sessionmaker[Session], artifacts: dict[str, object]
) -> None:
    row = _record(factory, artifacts)
    assert row.status is DbRunStatus.SUCCEEDED
    assert row.sandbox_kind is DbSandboxKind.WORKTREE  # the column default, untouched
