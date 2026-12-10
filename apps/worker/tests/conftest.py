"""Worker test defaults.

Tests are the one place canned model output is allowed (ADR-0007): opt the
hermetic lane into the scripted client. Tests of the refusal path unset it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from temporalio.testing import ActivityEnvironment

from scf_api.routers.spec import SpecEngineRegistry
from scf_contracts import AcceptanceCriterion, Requirement
from scf_db.base import Base
from scf_spec import spec_id_for_key


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """A database for tests whose code runs on several threads, such as a Temporal worker's."""
    # A file, so each thread gets its own connection: on one shared in-memory connection,
    # a thread's commit or rollback takes another's unfinished write with it (#823).
    engine = create_engine(
        f"sqlite:///{tmp_path / 'scf.db'}",
        connect_args={"check_same_thread": False, "timeout": 60},
    )
    # Throwaway, so it need not wait for the disk: creating the tables would take seconds.
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA synchronous=OFF"))
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


@pytest.fixture(autouse=True)
def _allow_scripted_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_ALLOW_SCRIPTED_AGENT", "1")


class _WriterGitHub:
    """GitHub answering that every label sender may write (#391)."""

    def collaborator_permission(self, repo: str, user: str) -> str:
        return "write"

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _github_says_senders_can_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatch asks GitHub for the label sender's permission; tests that check
    that read replace this answer."""
    from scf_worker.tasks import pm_dispatch

    monkeypatch.setattr(pm_dispatch, "_github_client_for", lambda *_: _WriterGitHub())
    monkeypatch.setattr(pm_dispatch, "_permission_cache", {})


@pytest.fixture(autouse=True)
def _activities_have_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Temporal's test activity ends one second after 1970; a run's commands stop with
    their activity (#693)."""
    info = ActivityEnvironment.default_info

    def running() -> object:
        return replace(
            info(), started_time=datetime.now(UTC), start_to_close_timeout=timedelta(hours=2)
        )

    monkeypatch.setattr(ActivityEnvironment, "default_info", staticmethod(running))


@pytest.fixture
def specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SpecEngineRegistry:
    """The spec engine, on a store of this test's own: what the API writes and SCF reads."""
    registry = SpecEngineRegistry(tmp_path / "specs")
    monkeypatch.setattr("scf_api.routers.spec.get_spec_registry", lambda: registry)
    return registry


@pytest.fixture
def approved_spec(specs: SpecEngineRegistry) -> Callable[..., uuid.UUID]:
    """Make a spec and approve it through the spec engine; its id is what a task carries."""

    def make(workspace_id: uuid.UUID, criteria: list[str]) -> uuid.UUID:
        engine = specs.for_workspace(workspace_id)
        manifest = engine.spec_create(uuid.uuid4(), "Health", [Requirement(id="R1", text="health")])
        manifest.repos = ["acme/app"]
        manifest.acceptance_criteria = [
            AcceptanceCriterion(id=c, text=c, req_refs=["R1"]) for c in criteria
        ]
        engine.edit_manifest(manifest)
        engine.approve_spec(spec_id_for_key(manifest.id))
        return spec_id_for_key(manifest.id)

    return make
