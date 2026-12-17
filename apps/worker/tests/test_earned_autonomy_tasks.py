"""The scheduled side of #624: proposals when the bar is met, and the fuse."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import autonomy
from scf_api.services.autonomy import Evidence
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    FactoryPause,
    IntegrationQueueEntry,
    RepositoryAutonomy,
    RepositoryConnection,
    Workspace,
)
from scf_worker import earned_autonomy
from scf_worker.beat import BEAT_SCHEDULE

WS = uuid.UUID("00000000-0000-0000-0000-000000006240")
NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
REPO = "acme/tasks-624"
#: Both bars met, but for readiness, which only the worker can tell.
MET = Evidence(
    settled_governed_changes=60,
    audited_changes=40,
    gate_audits={"red_team": (80, 0)},
    revert_rate=0.0,
    revert_rate_provisional=False,
    failed_verdict_share=0.0,
    unmeasured_verdict_share=0.0,
    agreement=dict.fromkeys(("spec", "plan", "pr"), (80, 80)),
    estimate_miss_share=0.0,
    canary_restore_rehearsed=True,
    open_security_work=False,
)


@pytest.fixture(autouse=True)
def _no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)


def _connect(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as s:
        s.add(Workspace(id=WS, name="w", slug="w-624"))
        conn = RepositoryConnection(workspace_id=WS, repo_id="1", name=REPO, default_branch="main")
        s.add(conn)
        s.commit()
        return conn.id


def _row(factory: sessionmaker[Session]) -> RepositoryAutonomy:
    with factory() as s:
        return s.scalars(select(RepositoryAutonomy)).one()


class Readiness:
    def __init__(self, gaps: list[dict[str, str]]) -> None:
        self.gaps, self.asked = gaps, 0

    def __call__(self, *_: Any) -> list[dict[str, str]]:
        self.asked += 1
        return self.gaps


def _evidence(monkeypatch: pytest.MonkeyPatch, ev: Evidence) -> None:
    monkeypatch.setattr(autonomy, "gather", lambda *_, ready, **__: replace(ev, ready=ready))


def test_a_met_bar_opens_one_proposal_and_asks_readiness_last(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(factory)
    _evidence(monkeypatch, MET)
    ready = Readiness([])

    assert earned_autonomy.propose_promotions(factory, readiness=ready, now=NOW) == 1
    row = _row(factory)
    assert (row.level, row.proposed_level) == ("supervised", "exception_only")
    # A pending proposal waits for its admin: nothing is asked again.
    assert earned_autonomy.propose_promotions(factory, readiness=ready, now=NOW) == 0
    assert ready.asked == 1


def test_an_unmet_bar_proposes_nothing_and_starts_no_sandbox(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(factory)
    _evidence(monkeypatch, replace(MET, audited_changes=3))
    ready = Readiness([])
    assert earned_autonomy.propose_promotions(factory, readiness=ready, now=NOW) == 0
    assert ready.asked == 0 and _row(factory).proposed_level is None


def test_a_benchmark_regression_proposes_nothing(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(factory)
    _evidence(monkeypatch, MET)
    monkeypatch.setattr(earned_autonomy, "promotion_hold", lambda _s, ws: "benchmark_regression")
    ready = Readiness([])
    assert earned_autonomy.propose_promotions(factory, readiness=ready, now=NOW) == 0
    assert ready.asked == 0 and _row(factory).proposed_level is None


def test_a_repository_that_is_not_ready_is_not_proposed(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(factory)
    _evidence(monkeypatch, MET)
    ready = Readiness([{"code": "no_tests_command", "detail": "none"}])
    assert earned_autonomy.propose_promotions(factory, readiness=ready, now=NOW) == 0
    assert _row(factory).proposed_level is None


def test_a_paused_repository_is_not_proposed(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(factory)
    with factory() as s:
        s.add(FactoryPause(workspace_id=WS, reason="r", paused_by="user:x", paused_at=NOW))
        s.commit()
    _evidence(monkeypatch, MET)
    assert earned_autonomy.propose_promotions(factory, readiness=Readiness([]), now=NOW) == 0


def test_the_fuse_check_drops_a_repository_with_two_reverted_policy_changes(
    factory: sessionmaker[Session],
) -> None:
    conn_id = _connect(factory)
    with factory() as s:
        s.add(
            RepositoryAutonomy(
                workspace_id=WS,
                repository_connection_id=conn_id,
                path_area="",
                level="dark",
                level_since=NOW - timedelta(days=40),
                history=[],
            )
        )
        for number in (1, 2):
            s.add(
                IntegrationQueueEntry(
                    workspace_id=WS,
                    repository=REPO,
                    target_branch="main",
                    pr_number=number,
                    queued_head="a" * 40,
                    head_sha="a" * 40,
                    merge_method="squash",
                    risk_class="low",
                    classification_id=uuid.uuid4(),
                    authorisation_id=uuid.uuid4(),
                    state="integrated",
                    reason="integrated",
                )
            )
            run = AgentRun(workspace_id=WS)
            s.add(run)
            s.flush()
            s.add(
                ChangeOutcome(
                    workspace_id=WS,
                    agent_run_id=run.id,
                    repo_full_name=REPO,
                    pr_number=number,
                    outcome="landed",
                    outcome_at=NOW - timedelta(days=3),
                    reverted_at=NOW - timedelta(days=1),
                )
            )
        s.commit()

    assert earned_autonomy.check_fuses(factory, now=NOW) == 1
    row = _row(factory)
    assert row.level == "supervised" and row.history[-1]["actor"] == "fuse"
    assert earned_autonomy.check_fuses(factory, now=NOW) == 0


def test_both_tasks_are_scheduled() -> None:
    tasks = {entry["task"] for entry in BEAT_SCHEDULE.values()}
    assert {earned_autonomy.FUSE_TASK, earned_autonomy.PROPOSE_TASK} <= tasks
