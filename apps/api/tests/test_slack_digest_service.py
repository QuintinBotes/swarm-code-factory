"""The daily Slack digest's builder and collector (#395, criteria 2 and 4)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.slack_digest import (
    EMPTY_DAY,
    DigestChange,
    DigestPendingApproval,
    DigestRun,
    DigestSettingIn,
    DigestSnapshot,
    build_digest,
    collect_snapshot,
    due_local_date,
)
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    ChangeOutcome,
    CostEvent,
    ModelPrice,
    Project,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, CostEventKind, RunStatus

WS = uuid.UUID("00000000-0000-0000-0000-0000000395a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000395a2")
NOW = datetime(2026, 6, 12, 9, 0, tzinfo=UTC)
TODAY = NOW - timedelta(hours=3)
LAST_WEEK = NOW - timedelta(days=7)
SECRET = "ghp_" + "a" * 36


# --------------------------------------------------------------------------- #
# The pure builder                                                            #
# --------------------------------------------------------------------------- #


def test_an_empty_day_posts_one_line() -> None:
    assert build_digest(DigestSnapshot(workspace_id=WS, until=NOW)) == EMPTY_DAY


def test_each_kind_has_its_section_and_empty_sections_are_left_out() -> None:
    text = build_digest(
        DigestSnapshot(
            workspace_id=WS,
            until=NOW,
            merged=[DigestChange("Add login", "https://github.com/acme/app/pull/7")],
            stopped=[DigestRun("Fix cache", "parked", "no acceptance criterion proven")],
            approvals=[DigestPendingApproval("Deploy to prod", NOW - timedelta(hours=5))],
            spend_usd=Decimal("12.345"),
            unpriced_cost_events=2,
        )
    )

    assert "*Merged (1)*\n• <https://github.com/acme/app/pull/7|Add login>" in text
    assert "• Fix cache: parked (no acceptance criterion proven)" in text
    assert "• Deploy to prod: waiting 5h" in text
    assert "*Spend:* $12.35, plus 2 unpriced usage events not counted" in text
    # Nothing was opened, so that section is absent rather than empty.
    assert "opened" not in text


def test_spend_without_unpriced_usage_says_nothing_about_it() -> None:
    text = build_digest(DigestSnapshot(workspace_id=WS, until=NOW, spend_usd=Decimal("3")))
    assert text.endswith("*Spend:* $3.00")


def test_titles_and_reasons_are_redacted_and_cannot_inject_slack_markup() -> None:
    text = build_digest(
        DigestSnapshot(
            workspace_id=WS,
            until=NOW,
            merged=[DigestChange(f"Rotate {SECRET} <!channel>", None)],
            stopped=[DigestRun("Run", "failed", f"push failed with token {SECRET}")],
        )
    )

    assert SECRET not in text
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text


def test_the_setting_refuses_a_bad_time_zone_time_or_channel() -> None:
    good = {"enabled": True, "channel": "#factory", "local_time": "09:00", "timezone": "UTC"}
    DigestSettingIn(**good)
    for bad in (
        {"timezone": "Mars/Olympus"},
        {"local_time": "9am"},
        {"local_time": "24:00"},
        {"channel": "two words"},
    ):
        with pytest.raises(ValidationError):
            DigestSettingIn(**(good | bad))


def test_the_digest_is_due_on_the_local_day_after_the_set_time() -> None:
    # 09:00 UTC is 11:00 in Amsterdam (summer time) and 05:00 in New York.
    assert due_local_date(local_time="10:30", timezone="Europe/Amsterdam", now=NOW) == NOW.date()
    assert due_local_date(local_time="10:30", timezone="America/New_York", now=NOW) is None
    late = datetime(2026, 6, 12, 23, 30, tzinfo=UTC)
    # Already the 13th in Tokyo.
    assert due_local_date(
        local_time="08:00", timezone="Asia/Tokyo", now=late
    ) == late.date() + timedelta(days=1)


# --------------------------------------------------------------------------- #
# The collector                                                               #
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="A", slug="a"), Workspace(id=WS2, name="B", slug="b")]
        )
        session.commit()
    yield sf
    engine.dispose()


def _task(session: Session, workspace_id: uuid.UUID, title: str) -> Task:
    project = Project(workspace_id=workspace_id, name="P", key=f"P{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    task = Task(
        workspace_id=workspace_id, project_id=project.id, key=project.key + "-1", title=title
    )
    session.add(task)
    session.flush()
    return task


def _run(
    session: Session,
    workspace_id: uuid.UUID = WS,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    at: datetime = TODAY,
    task: Task | None = None,
    output: dict | None = None,
    workflow_run_id: uuid.UUID | None = None,
) -> AgentRun:
    run = AgentRun(
        workspace_id=workspace_id,
        status=status,
        task_id=task.id if task else None,
        workflow_run_id=workflow_run_id,
        inputs={"objective": "issue body text that must never reach Slack"},
        output=output,
        created_at=at - timedelta(hours=1),
        updated_at=at,
        completed_at=at,
    )
    session.add(run)
    session.flush()
    return run


def _seed(session: Session, workspace_id: uuid.UUID, label: str) -> None:
    landed = _run(session, workspace_id, task=_task(session, workspace_id, f"{label} landed"))
    session.add(
        ChangeOutcome(
            workspace_id=workspace_id,
            agent_run_id=landed.id,
            repo_full_name="acme/app",
            pr_number=7,
            outcome="landed",
            outcome_at=TODAY,
        )
    )
    old = _run(session, workspace_id, at=LAST_WEEK)
    session.add(
        ChangeOutcome(
            workspace_id=workspace_id,
            agent_run_id=old.id,
            repo_full_name="acme/app",
            pr_number=1,
            outcome="landed",
            outcome_at=LAST_WEEK,
        )
    )
    _run(
        session,
        workspace_id,
        task=_task(session, workspace_id, f"{label} open"),
        output={
            "artifacts": {
                "pull_request": {
                    "status": "opened",
                    "number": 8,
                    "url": "https://github.com/acme/app/pull/8",
                }
            }
        },
    )
    # A governed pull request is recorded on its workflow run.
    flow = WorkflowRun(
        workspace_id=workspace_id,
        task_id=_task(session, workspace_id, f"{label} governed").id,
        status=RunStatus.RUNNING,
        context={"pull_request": {"number": 9, "url": "https://github.com/acme/app/pull/9"}},
        updated_at=TODAY,
    )
    session.add(flow)
    session.flush()
    _run(session, workspace_id, workflow_run_id=flow.id)
    _run(
        session,
        workspace_id,
        status=RunStatus.FAILED,
        output={"error": f"pull request could not be opened: token {SECRET}"},
    )
    _run(
        session,
        workspace_id,
        status=RunStatus.ESCALATED,
        output={"error": "no acceptance criterion proven"},
    )
    session.add(
        ApprovalRequest(
            workspace_id=workspace_id,
            gate=ApprovalGate.PR,
            status=ApprovalStatus.PENDING,
            summary=f"{label} approve merge",
            created_at=NOW - timedelta(hours=26),
        )
    )
    session.add(
        ApprovalRequest(
            workspace_id=workspace_id,
            gate=ApprovalGate.PR,
            status=ApprovalStatus.APPROVED,
            summary=f"{label} already decided",
        )
    )
    price = ModelPrice(provider="anthropic", model=f"m-{label}", effective_from=LAST_WEEK)
    session.add(price)
    session.flush()
    for usd, price_id in (("1.50", price.id), ("0", None)):
        session.add(
            CostEvent(
                workspace_id=workspace_id,
                agent_run_id=landed.id,
                kind=CostEventKind.COMPLETION,
                provider="anthropic",
                model=f"m-{label}",
                cost_usd=Decimal(usd),
                price_id=price_id,
                request_id=uuid.uuid4().hex,
                occurred_at=TODAY,
            )
        )


def test_the_snapshot_holds_one_workspace_s_day_and_nothing_else(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        _seed(session, WS, "Ours")
        _seed(session, WS2, "Theirs")
        session.commit()

    snapshot = collect_snapshot(factory, workspace_id=WS, until=NOW)

    assert snapshot.merged == [DigestChange("Ours landed", "https://github.com/acme/app/pull/7")]
    assert sorted(snapshot.opened, key=lambda c: c.title) == [
        DigestChange("Ours governed", "https://github.com/acme/app/pull/9"),
        DigestChange("Ours open", "https://github.com/acme/app/pull/8"),
    ]
    assert sorted(r.status for r in snapshot.stopped) == ["failed", "parked"]
    assert [a.title for a in snapshot.approvals] == ["Ours approve merge"]
    assert snapshot.spend_usd == Decimal("1.5")
    assert snapshot.unpriced_cost_events == 1

    text = build_digest(snapshot)
    assert "Theirs" not in text
    assert SECRET not in text
    assert "issue body text" not in text
    assert "• Ours approve merge: waiting 26h" in text


def test_a_pull_request_with_an_outcome_is_not_listed_as_open(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        run = _run(
            session,
            output={"artifacts": {"pull_request": {"status": "opened", "number": 3}}},
        )
        session.add(
            ChangeOutcome(
                workspace_id=WS,
                agent_run_id=run.id,
                repo_full_name="acme/app",
                pr_number=3,
                outcome="closed",
                outcome_at=TODAY,
            )
        )
        session.commit()

    snapshot = collect_snapshot(factory, workspace_id=WS, until=NOW)
    assert snapshot.opened == []
    assert build_digest(snapshot) == EMPTY_DAY


def test_what_waits_on_a_person_is_counted_by_reason(factory: sessionmaker[Session]) -> None:
    """#625: the inbox's items, without the failures of another day."""
    with factory() as session:
        for at, ws in ((TODAY, WS), (LAST_WEEK, WS), (TODAY, WS2)):
            for state, reason in (("needs_human_input", "tests_weakened: a"), ("failed", "x")):
                step = {"to_state": state, "payload": {"reason": reason}}
                session.add(
                    WorkflowRun(
                        workspace_id=ws,
                        task_id=_task(session, ws, "Secret plan").id,
                        status=RunStatus.FAILED if state == "failed" else RunStatus.ESCALATED,
                        current_state=state,
                        context={"transitions": [step]},
                        created_at=at,
                        updated_at=at,
                        completed_at=at,
                    )
                )
        session.commit()

    snapshot = collect_snapshot(factory, workspace_id=WS, until=NOW)
    assert snapshot.waiting == {"tests_weakened": 2, "run_failed": 1}
    text = build_digest(snapshot)
    assert text.endswith("*Waiting on a person (3)*\n• tests weakened: 2\n• run failed: 1")
    assert "Secret plan" not in text


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_a_completed_run_s_pull_request_is_not_listed_as_open(
    factory: sessionmaker[Session], state: str
) -> None:
    """#614: the integration queue can complete a run no delivery gave an outcome."""
    with factory() as session:
        session.add(
            WorkflowRun(
                workspace_id=WS,
                task_id=_task(session, WS, "governed").id,
                status=RunStatus.SUCCEEDED,
                current_state=state,
                context={"pull_request": {"number": 9}},
                updated_at=TODAY,
            )
        )
        session.commit()

    assert collect_snapshot(factory, workspace_id=WS, until=NOW).opened == []
