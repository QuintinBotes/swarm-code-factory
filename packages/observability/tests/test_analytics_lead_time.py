"""Commit-to-production lead time per change, waiting and active apart (#227)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import AgentRun, ApprovalGate, ApprovalRequest, ChangeOutcome, Project, Workspace
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_obs.analytics.lead_time import ChangeTimeline, SqlLeadTimeReader, compute_lead_time

T0 = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
H = timedelta(hours=1)


def _timeline(**overrides: object) -> ChangeTimeline:
    fields: dict[str, object] = {
        "change_id": uuid.uuid4(),
        "repo_full_name": "org/api",
        "pr_number": 7,
        "first_commit_at": T0,
        "landed_at": T0 + 5 * H,
        "deployment_requested_at": T0 + 6 * H,
        "deployment_started_at": T0 + 6 * H + timedelta(minutes=30),
        "deployed_at": T0 + 7 * H,
    }
    return ChangeTimeline(**(fields | overrides))  # type: ignore[arg-type]


def test_lead_time_is_deployment_finished_minus_first_commit() -> None:
    report = compute_lead_time([_timeline()])
    (change,) = report.changes
    assert change.lead_time_seconds == 7 * 3600 == report.lead_time_seconds
    assert (report.measured, report.unmeasured) == (1, 0)


def test_waiting_is_the_recorded_queues_and_active_is_the_rest() -> None:
    """Waiting: an approval gate (1h-2h), landing to the deploy request (5h-6h) and the
    request to the start (6h-6h30). An overlapping gate (1h30-2h30) counts once."""
    gates = [(T0 + H, T0 + 2 * H), (T0 + H + timedelta(minutes=30), T0 + 2.5 * H)]
    (change,) = compute_lead_time([_timeline(approval_waits=gates)]).changes
    assert change.waiting_seconds == (1.5 + 1 + 0.5) * 3600
    assert change.active_seconds == (7 - 3) * 3600
    assert change.waiting_seconds + change.active_seconds == change.lead_time_seconds


def test_a_queue_outside_the_change_counts_only_inside_it() -> None:
    gates = [(T0 - 3 * H, T0 + H)]  # opened before the first commit
    (change,) = compute_lead_time([_timeline(approval_waits=gates)]).changes
    assert change.waiting_seconds == (1 + 1 + 0.5) * 3600


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ({"first_commit_at": None}, "no_first_commit"),
        ({"landed_at": None}, "not_landed"),
        ({"deployed_at": None}, "not_deployed"),
    ],
)
def test_a_change_missing_a_time_is_unmeasured_and_left_out(
    missing: dict[str, object], reason: str
) -> None:
    measured = _timeline(deployed_at=T0 + 2 * H)
    report = compute_lead_time([measured, _timeline(**missing)])
    assert (report.measured, report.unmeasured) == (1, 1)
    assert report.lead_time_seconds == 2 * 3600  # the measured change's alone
    unmeasured = report.changes[1]
    assert unmeasured.unmeasured == reason
    # The promotion's own duration never stands in for it.
    assert (unmeasured.lead_time_seconds, unmeasured.waiting_seconds) == (None, None)


def test_no_measured_change_reports_no_lead_time() -> None:
    report = compute_lead_time([_timeline(first_commit_at=None)])
    assert (report.lead_time_seconds, report.waiting_seconds, report.active_seconds) == (
        None,
        None,
        None,
    )


# --- the SQL reader ----------------------------------------------------------- #


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


def _seed_workspace(session: Session) -> tuple[uuid.UUID, uuid.UUID, dict[str, uuid.UUID]]:
    ws = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    session.add(ws)
    session.flush()
    project = Project(workspace_id=ws.id, name="SCF", key=f"L{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    pipeline = EnvironmentPipeline(workspace_id=ws.id, project_id=project.id, repo_id="org/api")
    session.add(pipeline)
    session.flush()
    envs = {
        name: Environment(workspace_id=ws.id, pipeline_id=pipeline.id, name=name, rank=rank)
        for rank, name in enumerate(["staging", "production"])
    }
    session.add_all(envs.values())
    session.flush()
    return ws.id, project.id, {name: env.id for name, env in envs.items()} | {"_p": pipeline.id}


def _deploy(session: Session, ws: uuid.UUID, project: uuid.UUID, envs: dict, **kw) -> None:
    env = kw.pop("env", "production")
    session.add(
        Deployment(
            workspace_id=ws,
            project_id=project,
            pipeline_id=envs["_p"],
            environment_id=envs[env],
            environment_name=env,
            repo_id="org/api",
            initiated_by="agent",
            **({"state": "succeeded", "commit_sha": "f" * 40} | kw),
        )
    )


def _change(session: Session, ws: uuid.UUID, number: int, **kw) -> uuid.UUID:
    run = AgentRun(workspace_id=ws)
    session.add(run)
    session.flush()
    session.add(
        ChangeOutcome(
            workspace_id=ws,
            agent_run_id=run.id,
            repo_full_name="org/api",
            pr_number=number,
            outcome="landed",
            **({"outcome_at": T0 + 5 * H, "first_commit_at": T0} | kw),
        )
    )
    return run.id


@pytest.mark.usefixtures("pg_engine")
def test_sql_reader_times_each_change_to_its_first_production_deploy(factory) -> None:
    with factory() as session:
        ws, project, envs = _seed_workspace(session)
        by_sha = "a" * 40
        _change(session, ws, 1, merge_commit_sha=by_sha)
        run = _change(session, ws, 2)
        _change(session, ws, 3)  # landed, never deployed
        _change(session, ws, 4, first_commit_at=None, merge_commit_sha="b" * 40)
        session.add(
            ApprovalRequest(
                workspace_id=ws,
                agent_run_id=run,
                gate=ApprovalGate.PR,
                created_at=T0 + H,
                decided_at=T0 + 2 * H,
            )
        )
        # Change 1: staging first, then production twice; the first production deploy counts.
        _deploy(session, ws, project, envs, env="staging", commit_sha=by_sha, finished_at=T0 + H)
        for finished in (T0 + 8 * H, T0 + 9 * H):
            _deploy(
                session,
                ws,
                project,
                envs,
                commit_sha=by_sha,
                requested_at=T0 + 6 * H,
                started_at=T0 + 6 * H,
                finished_at=finished,
            )
        # Change 2, named by its run: a failed deploy does not deliver it.
        _deploy(session, ws, project, envs, agent_run_id=run, state="failed", finished_at=T0)
        _deploy(
            session,
            ws,
            project,
            envs,
            agent_run_id=run,
            requested_at=T0 + 5 * H,
            started_at=T0 + 5 * H,
            finished_at=T0 + 6 * H,
        )
        _deploy(session, ws, project, envs, commit_sha="b" * 40, finished_at=T0 + 6 * H)
        # Another workspace's change and deployment of the same commit.
        other, other_project, other_envs = _seed_workspace(session)
        _change(session, other, 1, merge_commit_sha=by_sha)
        _deploy(session, other, other_project, other_envs, commit_sha=by_sha, finished_at=T0 + H)
        session.commit()

    report = SqlLeadTimeReader(factory).report(workspace_id=ws, frm=T0, to=T0 + 24 * H)
    by_pr = {c.pr_number: c for c in report.changes}
    assert sorted(by_pr) == [1, 2, 3, 4]
    assert by_pr[1].lead_time_seconds == 8 * 3600
    assert by_pr[1].waiting_seconds == 1 * 3600  # landed (5h) to requested (6h)
    assert by_pr[2].lead_time_seconds == 6 * 3600
    assert by_pr[2].waiting_seconds == 1 * 3600  # the approval gate (1h-2h)
    assert (by_pr[3].unmeasured, by_pr[4].unmeasured) == ("not_deployed", "no_first_commit")
    assert (report.measured, report.unmeasured) == (2, 2)
    assert report.lead_time_seconds == 7 * 3600

    elsewhere = SqlLeadTimeReader(factory).report(workspace_id=ws, project_id=uuid.uuid4())
    assert (elsewhere.measured, elsewhere.changes) == (0, [])
