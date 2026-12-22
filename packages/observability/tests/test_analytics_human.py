"""Human touch rate and person wait time (#611): the formulas and the rows they read."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    ApprovalStatus,
    ChangeOutcome,
    Project,
    RunIntervention,
    RunStatus,
    SubAgentRun,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.deployment import (
    Deployment,
    DeploymentApproval,
    DeploymentTransition,
    Environment,
    EnvironmentPipeline,
)
from scf_obs.analytics.factory import (
    Attempt,
    FactoryMetricsReport,
    SqlFactoryMetricsReader,
    compute_factory_metrics,
)
from scf_obs.analytics.human import human_evidence

SINCE = datetime(2026, 6, 1, tzinfo=UTC)
UNTIL = datetime(2026, 7, 1, tzinfo=UTC)
NOW = datetime(2026, 9, 1, tzinfo=UTC)
T0 = datetime(2026, 6, 10, tzinfo=UTC)
WS = uuid.UUID("00000000-0000-0000-0000-0000000611a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000611a2")
HOUR = timedelta(hours=1)


def _landed(
    hours: float, *touches: str, waited: float | None = 0, repository: str = "org/api"
) -> Attempt:
    return Attempt(
        run_id=uuid.uuid4(),
        created_at=T0,
        ended_at=T0,
        produced_change=True,
        outcome="landed",
        outcome_at=T0 + hours * HOUR,
        touches=touches,
        person_wait_seconds=None if waited is None else waited * 3600,
        repository=repository,
    )


def _fixture() -> list[Attempt]:
    """The worked example's six landed changes (A1 to A6), and one that closed."""
    return [
        _landed(1),
        _landed(2, "gate_decision", "gate_decision", waited=1),
        _landed(3),
        _landed(4, "gate_decision", "resume", "deploy_decision", waited=1),
        _landed(5, "review_changes_requested", "gate_decision", waited=2),
        _landed(10, "foreign_commit", waited=1),
        replace(_landed(1, "gate_decision"), outcome="closed"),
    ]


def _report(attempts: list[Attempt]) -> FactoryMetricsReport:
    return compute_factory_metrics(attempts, since=SINCE, until=UNTIL, now=NOW)


def test_the_worked_example_matches_the_written_formulas() -> None:
    report = _report(_fixture())

    touch = report.human_touch_rate
    assert (touch.numerator, touch.denominator, touch.sample_size) == (8, 6, 6)
    assert touch.value == pytest.approx(8 / 6)
    assert (touch.zero_touch_changes, touch.zero_touch_share) == (2, pytest.approx(2 / 6))
    assert touch.by_kind == {
        "deploy_decision": 1,
        "foreign_commit": 1,
        "gate_decision": 4,
        "resume": 1,
        "review_changes_requested": 1,
    }

    wait = report.person_wait_time
    # Shares 0, 0.5, 0, 0.25, 0.4, 0.1 of the cycle time; hours 0, 1, 0, 1, 2, 1.
    assert wait.value == wait.median_share == pytest.approx(0.175)
    assert wait.p90_share == pytest.approx(0.45)
    assert wait.median_seconds == pytest.approx(3600)
    assert wait.p90_seconds == pytest.approx(1.5 * 3600)
    assert (wait.denominator, wait.sample_size, wait.unknown) == (6, 6, 0)

    # Approving a gate is still no intervention: these two numbers are the ones that see it.
    assert report.autonomous_merge_rate.numerator == 6


def test_both_are_reported_per_repository() -> None:
    report = _report(
        [
            _landed(1, repository="org/web"),
            _landed(2, "gate_decision", waited=1),
            _landed(2, "gate_decision", "resume", waited=2),
        ]
    )

    assert [r.repository for r in report.by_repository] == ["org/api", "org/web"]
    api, web = report.by_repository
    assert (api.human_touch_rate.value, api.human_touch_rate.zero_touch_share) == (1.5, 0)
    assert api.person_wait_time.median_share == pytest.approx(0.75)
    assert (web.human_touch_rate.value, web.human_touch_rate.zero_touch_share) == (0, 1)
    assert web.person_wait_time.value == 0


def test_what_is_not_known_is_left_out_never_zero() -> None:
    unread = replace(_landed(1, waited=None), touches=None)
    report = _report([unread, _landed(2, "resume", waited=None), _landed(2, waited=1)])

    assert (report.human_touch_rate.denominator, report.human_touch_rate.numerator) == (2, 1)
    wait = report.person_wait_time
    assert (wait.denominator, wait.unknown, wait.value) == (1, 2, pytest.approx(0.5))

    for nothing in (_report([unread]), _report([])):
        for metric in (nothing.human_touch_rate, nothing.person_wait_time):
            assert (metric.available, metric.value) == (False, None)
            assert metric.reason
        assert nothing.human_touch_rate.zero_touch_share is None
        assert nothing.person_wait_time.p90_share is None
    assert _report([unread]).human_touch_rate.reason != _report([]).human_touch_rate.reason


# --------------------------------------------------------------------------- #
# The rows, on SQLite, and on Postgres when one is configured                  #
# --------------------------------------------------------------------------- #


@pytest.fixture(params=["sqlite", "postgres"])
def factory(request: pytest.FixtureRequest) -> Iterator[sessionmaker[Session]]:
    if request.param == "postgres":
        engine = request.getfixturevalue("pg_engine")
    else:
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="A", slug="h611a"), Workspace(id=WS2, name="B", slug="h611b")]
        )
        session.commit()
    yield sf
    if request.param == "postgres":
        Base.metadata.drop_all(engine)
    else:
        engine.dispose()


def _add[T](session: Session, row: T) -> T:
    session.add(row)
    session.flush()
    return row


def _task(session: Session, workspace_id: uuid.UUID = WS) -> Task:
    project = _add(
        session, Project(workspace_id=workspace_id, name="P", key=f"P{uuid.uuid4().hex[:4]}")
    )
    return _add(
        session,
        Task(workspace_id=workspace_id, project_id=project.id, key=uuid.uuid4().hex[:8], title="T"),
    )


def _user(session: Session, workspace_id: uuid.UUID = WS) -> User:
    return _add(session, User(workspace_id=workspace_id, email=f"{uuid.uuid4().hex}@scf.test"))


def _governed(
    session: Session,
    *,
    workspace_id: uuid.UUID = WS,
    transitions: list[dict[str, Any]] | None = None,
) -> tuple[AgentRun, WorkflowRun, Task]:
    """A governed run whose second attempt's change landed ten hours after the run started."""
    task = _task(session, workspace_id)
    flow = _add(
        session,
        WorkflowRun(
            workspace_id=workspace_id,
            task_id=task.id,
            status=RunStatus.SUCCEEDED,
            context={"transitions": transitions or []},
            created_at=T0,
            completed_at=T0 + 10 * HOUR,
        ),
    )
    for hour in (4, 5):
        run = _add(
            session,
            AgentRun(
                workspace_id=workspace_id,
                workflow_run_id=flow.id,
                status=RunStatus.SUCCEEDED,
                created_at=T0 + hour * HOUR,
                completed_at=T0 + (hour + 1) * HOUR,
            ),
        )
    _add(
        session,
        ChangeOutcome(
            workspace_id=workspace_id,
            agent_run_id=run.id,
            repo_full_name="org/api",
            pr_number=1,
            outcome="landed",
            outcome_at=T0 + 10 * HOUR,
            merge_commit_sha="c" * 40,
        ),
    )
    return run, flow, task


def _gate(
    session: Session,
    *,
    start: float,
    end: float | None,
    votes: int = 1,
    workspace_id: uuid.UUID = WS,
    **subject: Any,
) -> None:
    gate = _add(
        session,
        ApprovalRequest(
            workspace_id=workspace_id,
            gate=ApprovalGate.PR,
            status=ApprovalStatus.PENDING if end is None else ApprovalStatus.APPROVED,
            created_at=T0 + start * HOUR,
            decided_at=None if end is None else T0 + end * HOUR,
            **subject,
        ),
    )
    for _ in range(votes):
        _add(
            session,
            ApprovalDecision(
                workspace_id=workspace_id,
                approval_request_id=gate.id,
                approver_user_id=_user(session, workspace_id).id,
                decision="approve",
            ),
        )


def _evidence(factory: sessionmaker[Session], run: AgentRun) -> Any:
    with factory() as session:
        return human_evidence(session, WS, [run.id])[run.id]


def test_every_human_act_on_the_change_is_a_touch(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        run, flow, task = _governed(
            session,
            transitions=[
                {"event": "low_confidence", "actor": "system", "at": (T0 + 6 * HOUR).isoformat()},
                {"event": "resume", "actor": "user:x", "at": (T0 + 7 * HOUR).isoformat()},
                {"event": "low_confidence", "actor": "system", "at": (T0 + 7 * HOUR).isoformat()},
                # Not a person's.
                {"event": "resume", "actor": "system", "at": (T0 + 8 * HOUR).isoformat()},
            ],
        )
        first = (
            session.query(AgentRun)
            .filter(AgentRun.workflow_run_id == flow.id, AgentRun.id != run.id)
            .one()
        )
        # A gate with two votes, and one on a sub-agent run of the first attempt.
        _gate(session, start=1, end=3, votes=2, workflow_run_id=flow.id)
        child = _add(session, AgentRun(workspace_id=WS, created_at=T0, role="coder"))
        _add(
            session,
            SubAgentRun(
                workspace_id=WS, parent_agent_run_id=first.id, agent_run_id=child.id, role="coder"
            ),
        )
        _gate(session, start=4, end=4.5, agent_run_id=child.id)
        for kind, on in (
            ("foreign_commit", first),
            ("review_changes_requested", run),
            ("review_comment", run),
        ):
            _add(
                session,
                RunIntervention(
                    workspace_id=WS,
                    agent_run_id=on.id,
                    kind=kind,
                    source_key=kind,
                    occurred_at=T0,
                ),
            )
        pipeline = _add(
            session, EnvironmentPipeline(workspace_id=WS, project_id=task.project_id, repo_id="r")
        )
        env = _add(
            session, Environment(workspace_id=WS, pipeline_id=pipeline.id, name="prod", rank=0)
        )
        # Named by the run, and by the commit its merge made.
        for names in ({"agent_run_id": run.id, "commit_sha": "d" * 40}, {"commit_sha": "c" * 40}):
            deployment = _add(
                session,
                Deployment(
                    workspace_id=WS,
                    project_id=task.project_id,
                    pipeline_id=pipeline.id,
                    environment_id=env.id,
                    environment_name="prod",
                    repo_id="r",
                    initiated_by="user:y",
                    state="gate_rejected",
                    **names,
                ),
            )
        _add(
            session,
            DeploymentApproval(
                workspace_id=WS,
                deployment_id=deployment.id,
                approver_user_id=_user(session).id,
                decision="approve",
            ),
        )
        for sequence, actor in enumerate(("user:z", "system")):
            _add(
                session,
                DeploymentTransition(
                    workspace_id=WS,
                    deployment_id=deployment.id,
                    sequence=sequence,
                    from_state="awaiting_approval",
                    to_state="gate_rejected",
                    event="reject",
                    actor=actor,
                ),
            )
        session.commit()

    found = _evidence(factory, run)
    assert sorted(found.touches) == [
        "deploy_decision",
        "deploy_decision",
        "foreign_commit",
        "gate_decision",
        "gate_decision",
        "gate_decision",
        "resume",
        "review_changes_requested",
        "review_comment",
    ]
    # The gates' two hours and half hour, and the hour it was paused.
    assert found.person_wait_seconds == 3.5 * 3600
    assert (found.started_at, found.repository) == (T0, "org/api")


def test_overlapping_waits_count_once_and_only_until_the_change_landed(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        run, flow, _ = _governed(session)
        _gate(session, start=1, end=3, workflow_run_id=flow.id)
        _gate(session, start=2, end=4, workflow_run_id=flow.id)
        _gate(session, start=9, end=30, workflow_run_id=flow.id)
        _gate(session, start=5, end=None, votes=0, workflow_run_id=flow.id)
        session.commit()

    assert _evidence(factory, run).person_wait_seconds == 4 * 3600


def test_a_pause_recorded_without_its_time_is_a_touch_and_an_unknown_wait(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        run, flow, _ = _governed(
            session,
            transitions=[
                {"event": "low_confidence", "actor": "system"},
                {"event": "resume", "actor": "user:x"},
            ],
        )
        _gate(session, start=1, end=3, workflow_run_id=flow.id)
        session.commit()

    found = _evidence(factory, run)
    assert sorted(found.touches) == ["gate_decision", "resume"]
    assert found.person_wait_seconds is None


def test_the_report_reads_them_for_this_workspace_only(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        _, flow, _ = _governed(session)
        _, theirs, _ = _governed(session, workspace_id=WS2)
        _gate(session, start=1, end=3, workflow_run_id=flow.id)
        _gate(session, start=1, end=9, workspace_id=WS2, votes=3, workflow_run_id=theirs.id)
        session.commit()

    reader = SqlFactoryMetricsReader(factory)
    report = reader.report(workspace_id=WS, since=SINCE, until=UNTIL, now=NOW)

    assert report.human_touch_rate.by_kind == {"gate_decision": 1}
    # Two of the ten hours from the run's start, spec and plan gates included, to landing.
    assert report.person_wait_time.value == pytest.approx(0.2)
    assert [r.repository for r in report.by_repository] == ["org/api"]
    other = reader.report(workspace_id=WS, since=SINCE, until=UNTIL, now=NOW, repository="org/none")
    assert (other.human_touch_rate.available, other.by_repository) == (False, [])


def test_a_review_comment_touches_a_change_but_is_no_intervention(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        run, _, _ = _governed(session)
        _add(
            session,
            RunIntervention(
                workspace_id=WS,
                agent_run_id=run.id,
                kind="review_comment",
                source_key="review:1",
                occurred_at=T0,
            ),
        )
        session.commit()

    report = SqlFactoryMetricsReader(factory).report(
        workspace_id=WS, since=SINCE, until=UNTIL, now=NOW
    )
    assert report.human_touch_rate.numerator == 1
    assert report.human_intervention_rate.numerator == 0
    # Two attempts in the run; only the second opened the pull request that landed.
    assert report.autonomous_merge_rate.numerator == 1
