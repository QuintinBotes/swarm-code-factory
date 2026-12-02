"""Sampling delivered changes for a person's audit, and each gate's error rate (#403)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.services.change_audit import (
    AUDITED_GATES,
    gate_outcomes,
    gate_report,
    in_audit_sample,
    select_for_audit,
)
from scf_contracts import RiskClass, UserRole
from scf_db.base import Base
from scf_db.models import (
    Project,
    RiskClassification,
    RiskGateObservation,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.change_audit import ChangeAudit

WS = uuid.UUID("00000000-0000-0000-0000-0000000001c3")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000002c3")


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


def _check(gate: str, passed: bool) -> dict[str, Any]:
    return {"id": gate, "passed": passed, "exit_code": 0 if passed else 1}


#: Review failed on attempt 0 and passed on 1; red team passed once; tests are no gate.
CONTEXT = {
    "checks": [
        {"attempt": 0, "checks": [_check("tests", True), _check("independent_review", False)]},
        {
            "attempt": 1,
            "checks": [
                _check("tests", True),
                _check("independent_review", True),
                _check("red_team", True),
            ],
        },
    ]
}


def _run(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID = WS,
    *,
    rate: float | None = None,
    run_id: uuid.UUID | None = None,
) -> WorkflowRun:
    with factory() as s:
        if s.get(Workspace, workspace_id) is None:
            settings = {} if rate is None else {"audit_sample_rate": rate}
            s.add(
                Workspace(
                    id=workspace_id,
                    name=str(workspace_id),
                    slug=str(workspace_id),
                    settings=settings,
                )
            )
            s.flush()
        project = Project(workspace_id=workspace_id, name="Core", key=f"C{uuid.uuid4().hex[:4]}")
        s.add(project)
        s.flush()
        task = Task(workspace_id=workspace_id, project_id=project.id, key="CORE-1", title="Refunds")
        s.add(task)
        s.flush()
        run = WorkflowRun(
            id=run_id or uuid.uuid4(), workspace_id=workspace_id, task_id=task.id, context=CONTEXT
        )
        s.add(run)
        s.commit()
        return run


def _select(factory: sessionmaker[Session], run: WorkflowRun) -> ChangeAudit | None:
    with factory() as s:
        row = select_for_audit(s, s.get_one(WorkflowRun, run.id), ["AC-1", "AC-2"])
        s.commit()
        return row


def _sampled_id(rate: float, inside: bool) -> uuid.UUID:
    return next(
        u for i in range(1000) if in_audit_sample(u := uuid.uuid5(WS, str(i)), rate) is inside
    )


# --------------------------------------------------------------------------- #
# Criterion 1: selection                                                       #
# --------------------------------------------------------------------------- #


def test_the_sample_is_a_deterministic_share_of_run_ids() -> None:
    ids = [uuid.uuid5(WS, str(i)) for i in range(4000)]
    picked = [u for u in ids if in_audit_sample(u, 0.1)]
    assert 300 < len(picked) < 500
    assert picked == [u for u in ids if in_audit_sample(u, 0.1)], "the same every time"
    assert not any(in_audit_sample(u, 0) for u in ids)
    assert all(in_audit_sample(u, 1) for u in ids)


def test_a_run_in_the_sample_is_selected_once_with_its_gates_at_that_moment(
    factory: sessionmaker[Session],
) -> None:
    run = _run(factory, rate=0.1, run_id=_sampled_id(0.1, inside=True))

    first = _select(factory, run)
    again = _select(factory, run)

    assert first is not None and again is not None and first.id == again.id
    assert (first.reason, first.criteria) == ("sampled", ["AC-1", "AC-2"])
    assert first.gates == {
        "independent_review": {"passed": True, "failed_before": True},
        "red_team": {"passed": True, "failed_before": False},
    }


def test_a_run_outside_the_sample_is_not_selected_and_the_rate_defaults_to_a_tenth(
    factory: sessionmaker[Session],
) -> None:
    run = _run(factory, run_id=_sampled_id(0.1, inside=False))  # no setting: 0.1

    assert _select(factory, run) is None


def test_a_change_a_shadow_mode_gate_would_have_blocked_is_always_selected(
    factory: sessionmaker[Session],
) -> None:
    run = _run(factory, rate=0)
    with factory() as s:
        classification = RiskClassification(
            workspace_id=WS,
            workflow_run_id=run.id,
            commit_sha="a" * 40,
            derived_class=RiskClass.HIGH,
            final_class=RiskClass.HIGH,
            enforcement_mode="shadow",
        )
        s.add(classification)
        s.flush()
        s.add(
            RiskGateObservation(
                workspace_id=WS,
                classification_id=classification.id,
                gate_name="merge",
                actual_decision="pass",
                risk_decision="block",
                agreed=False,
            )
        )
        s.commit()

    row = _select(factory, run)

    assert row is not None and row.reason == "shadow_block"


# --------------------------------------------------------------------------- #
# Criteria 3 and 5: verdicts over the API, and the report                     #
# --------------------------------------------------------------------------- #


def _person(
    role: UserRole = UserRole.MEMBER, workspace_id: uuid.UUID = WS, *, decides: bool = True
) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        role=role,
        auth_method="session_jwt" if decides else "api_key",
        scopes=["*"],
        decides=decides,
        credential_id=None if decides else uuid.uuid4(),
    )


@pytest.fixture
def client_as(factory: sessionmaker[Session]) -> Callable[[Principal], TestClient]:
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db

    def _client(principal: Principal) -> TestClient:
        app.dependency_overrides[get_current_principal] = lambda: principal
        return TestClient(app)

    return _client


def _selected(factory: sessionmaker[Session], workspace_id: uuid.UUID = WS) -> uuid.UUID:
    run = _run(factory, workspace_id, rate=1)
    row = _select(factory, run)
    assert row is not None
    return row.id


VERDICT = {"verdicts": {"AC-1": "met", "AC-2": "not_met"}, "would_accept": False, "note": "n"}


def test_a_person_with_write_access_records_a_verdict_per_criterion(
    factory: sessionmaker[Session], client_as: Callable[[Principal], TestClient]
) -> None:
    audit_id = _selected(factory)
    client = client_as(_person())
    [pending] = client.get("/change-audits").json()
    assert pending["id"] == str(audit_id) and pending["would_accept"] is None

    recorded = client.put(f"/change-audits/{audit_id}", json=VERDICT)

    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["verdicts"] == VERDICT["verdicts"]
    assert client.get("/change-audits").json() == []
    assert len(client.get("/change-audits", params={"pending": False}).json()) == 1


@pytest.mark.parametrize(
    "verdicts",
    [{"AC-1": "met"}, {"AC-1": "met", "AC-2": "met", "AC-9": "met"}, {"AC-1": "x", "AC-2": "met"}],
)
def test_a_verdict_must_judge_exactly_the_changes_criteria(
    factory: sessionmaker[Session],
    client_as: Callable[[Principal], TestClient],
    verdicts: dict[str, str],
) -> None:
    audit_id = _selected(factory)
    body = {"verdicts": verdicts, "would_accept": True}

    assert client_as(_person()).put(f"/change-audits/{audit_id}", json=body).status_code == 422


def test_reads_and_writes_are_refused_without_write_access_or_outside_the_workspace(
    factory: sessionmaker[Session], client_as: Callable[[Principal], TestClient]
) -> None:
    audit_id = _selected(factory)
    _selected(factory, WS2)
    viewer = client_as(_person(UserRole.VIEWER))
    assert viewer.get("/change-audits").status_code == 403
    assert viewer.put(f"/change-audits/{audit_id}", json=VERDICT).status_code == 403
    key = client_as(_person(decides=False))
    assert key.put(f"/change-audits/{audit_id}", json=VERDICT).status_code == 403

    other = client_as(_person(workspace_id=WS2))
    assert other.put(f"/change-audits/{audit_id}", json=VERDICT).status_code == 404
    assert str(audit_id) not in other.get("/change-audits").text


def test_an_admin_sets_the_sample_rate_within_zero_to_one(
    factory: sessionmaker[Session], client_as: Callable[[Principal], TestClient]
) -> None:
    _run(factory)
    admin = client_as(_person(UserRole.ADMIN))
    assert admin.get("/change-audits/settings").json() == {"audit_sample_rate": 0.1}

    assert admin.put("/change-audits/settings", json={"audit_sample_rate": 0.5}).status_code == 200
    assert admin.get("/change-audits/settings").json() == {"audit_sample_rate": 0.5}
    assert admin.put("/change-audits/settings", json={"audit_sample_rate": 1.5}).status_code == 422
    member = client_as(_person())
    assert member.put("/change-audits/settings", json={"audit_sample_rate": 1}).status_code == 403


def _row(gates: dict[str, dict[str, bool]], verdicts: dict[str, str], accept: bool | None) -> Any:
    return ChangeAudit(gates=gates, verdicts=verdicts, would_accept=accept)


def test_the_report_counts_each_gates_false_accepts_and_false_rejects() -> None:
    """Criterion 4, as a pure function over the stored rows."""
    passed = {"passed": True, "failed_before": False}
    overturned = {"passed": True, "failed_before": True}
    rows = [
        _row({"independent_review": passed, "red_team": passed}, {"AC-1": "not_met"}, True),
        _row({"independent_review": passed}, {"AC-1": "met"}, False),
        _row({"independent_review": overturned, "red_team": passed}, {"AC-1": "met"}, True),
        _row({"independent_review": passed}, {"AC-1": "cannot_tell"}, True),
        _row({"independent_review": passed}, {}, None),  # not audited yet
    ]

    report = gate_report(rows)

    assert set(report) == set(AUDITED_GATES)
    review = report["independent_review"]
    assert (review.audited, review.false_accepts, review.false_rejects) == (4, 2, 1)
    red_team = report["red_team"]
    assert (red_team.audited, red_team.false_accepts, red_team.false_rejects) == (2, 1, 0)
    assert report["criterion_proof"].audited == 0
    assert {r.failed_outcomes for r in report.values()} == {"unmeasured"}


def test_the_report_route_covers_a_window_and_never_names_the_auditor(
    factory: sessionmaker[Session], client_as: Callable[[Principal], TestClient]
) -> None:
    audit_id = _selected(factory)
    auditor = _person()
    client = client_as(auditor)
    client.put(f"/change-audits/{audit_id}", json=VERDICT)
    now = datetime.now(UTC)
    window = {"since": (now - timedelta(days=1)).isoformat(), "until": now.isoformat()}

    report = client.get("/change-audits/report", params=window)

    assert report.status_code == 200, report.text
    review = report.json()["gates"]["independent_review"]
    assert review == {
        "audited": 1,
        "false_accepts": 1,
        "false_rejects": 0,
        "failed_outcomes": "unmeasured",
    }
    assert str(auditor.user_id) not in report.text and "audited_by" not in report.text
    assert str(auditor.user_id) not in client.get("/change-audits", params={"pending": False}).text
    later = {"since": now.isoformat(), "until": (now + timedelta(days=1)).isoformat()}
    assert (
        client.get("/change-audits/report", params=later).json()["gates"]["red_team"]["audited"]
        == 0
    )


def test_gate_outcomes_read_only_the_audited_gates() -> None:
    assert set(gate_outcomes(CONTEXT)) == {"independent_review", "red_team"}
    assert gate_outcomes({}) == {}
