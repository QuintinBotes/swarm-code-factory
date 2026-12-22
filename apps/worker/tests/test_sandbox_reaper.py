"""Worker sandbox reaper task + boot hook + beat schedule (F19 AC12)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import LocalSandboxProvider, SandboxSettings
from scf_contracts import SandboxKind
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus
from scf_worker.beat import BEAT_SCHEDULE, SANDBOX_REAP_TASK, configure_beat
from scf_worker.celery_app import celery_app
from scf_worker.tasks import sandbox as sandbox_task


class _FakeProvider:
    """Records the ended runs it was given; returns a fixed count."""

    kind = SandboxKind.CONTAINER

    def __init__(self, removed: int) -> None:
        self._removed = removed
        self.seen: dict[str, datetime] | None = None

    async def reap_orphans(self, *, ended_runs: Mapping[str, datetime] | None = None) -> int:
        self.seen = dict(ended_runs or {})
        return self._removed


def test_run_reap_pass_worktree_is_noop_without_docker_or_db() -> None:
    result = sandbox_task.run_reap_pass(
        provider=LocalSandboxProvider(),
        settings=SandboxSettings(kind=SandboxKind.WORKTREE),
    )
    assert result == {"removed": 0, "kind": "worktree"}


def test_run_reap_pass_container_uses_injected_provider() -> None:
    provider = _FakeProvider(removed=3)
    result = sandbox_task.run_reap_pass(
        provider=provider,
        settings=SandboxSettings(kind=SandboxKind.CONTAINER),
        session_factory=None,  # no DB -> no ended runs, still reaps by heuristic
    )
    assert result == {"removed": 3, "kind": "container"}
    assert provider.seen == {}


def test_the_reaper_learns_which_runs_ended_and_when(pg_database) -> None:
    now = datetime.now(UTC)
    workspace = uuid.uuid4()
    with Session(pg_database) as session:
        # A server that is not on UTC must not move the end of a run past its checks' start.
        session.execute(text("SET TIME ZONE 'Asia/Tokyo'"))
        session.add(Workspace(id=workspace, name="Acme", slug=f"acme-{workspace.hex}"))
        session.flush()
        done, old, live = (
            AgentRun(workspace_id=workspace, status=status, completed_at=ended)
            for status, ended in [
                (RunStatus.FAILED, now),
                (RunStatus.SUCCEEDED, now - timedelta(hours=7)),
                (RunStatus.RUNNING, None),
            ]
        )
        session.add_all([done, old, live])
        session.flush()

        assert sandbox_task.ended_runs(session, since=now - timedelta(hours=6)) == {
            str(done.id): now
        }


def test_a_reap_pass_hands_the_ended_runs_to_the_provider(monkeypatch) -> None:
    ended = {"run-1": datetime.now(UTC)}
    monkeypatch.setattr(sandbox_task, "ended_runs", lambda session, *, since: ended)
    provider = _FakeProvider(removed=1)
    sandbox_task.run_reap_pass(
        provider=provider,
        settings=SandboxSettings(kind=SandboxKind.CONTAINER),
        session_factory=sessionmaker(),
    )
    assert provider.seen == ended


def test_reap_task_is_registered() -> None:
    assert "sandbox.reap_orphans" in celery_app.tasks or _task_known()


def _task_known() -> bool:
    # The decorated task object exists even before autodiscovery finalizes.
    return sandbox_task.reap_orphans_task.name == "sandbox.reap_orphans"


def test_worker_ready_hook_is_safe() -> None:
    # Best-effort: with the default (worktree) settings this is a clean no-op.
    sandbox_task.reap_on_worker_ready()


def test_beat_schedule_has_reaper_entry() -> None:
    assert "sandbox-reap-orphans" in BEAT_SCHEDULE
    assert BEAT_SCHEDULE["sandbox-reap-orphans"]["task"] == SANDBOX_REAP_TASK
    # Re-configuring is idempotent and reads the env cadence.
    schedule = configure_beat(celery_app)
    assert schedule["sandbox-reap-orphans"]["schedule"] > 0
