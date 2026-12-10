"""``GET /autonomy/agreement``: how often the auto-approver agrees with people (#615)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.services.auto_approver import (
    GATE_OPINION,
    GateOpinion,
    agreement_lower_bound,
    record_opinion,
)
from scf_contracts import RiskClass, UserRole
from scf_db.base import Base
from scf_db.models import ApprovalRequest, User, Workspace
from scf_db.models.audit import AuditLog
from scf_db.models.enums import ApprovalGate, ApprovalStatus

WS = uuid.UUID("00000000-0000-0000-0000-000000000615")
OTHER = uuid.UUID("00000000-0000-0000-0000-000000000616")
PERSON = uuid.UUID("00000000-0000-0000-0000-00000000a615")
APPROVED, REJECTED = ApprovalStatus.APPROVED, ApprovalStatus.REJECTED


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        for ws in (WS, OTHER):
            s.add(Workspace(id=ws, name=str(ws), slug=str(ws)))
        s.flush()
        s.add(User(id=PERSON, workspace_id=WS, email="sam@example.test"))
        s.commit()
    yield sf
    engine.dispose()


@pytest.fixture
def read(factory: sessionmaker[Session]) -> Callable[..., Any]:
    """The report as a viewer of a workspace reads it."""
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db

    def _read(workspace_id: uuid.UUID = WS) -> list[dict[str, Any]]:
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            user_id=uuid.uuid4(),
            workspace_id=workspace_id,
            role=UserRole.VIEWER,
            auth_method="session_jwt",
        )
        response = TestClient(app).get("/autonomy/agreement")
        assert response.status_code == 200, response.text
        return list(response.json()["repositories"])

    return _read


def _judged(
    factory: sessionmaker[Session],
    status: ApprovalStatus,
    *reasons: str,
    gate: str = "spec",
    repository: str = "acme/app",
    workspace_id: uuid.UUID = WS,
    decided_by: uuid.UUID | None = PERSON,
    judged_late: bool = True,
    **classes: RiskClass,
) -> uuid.UUID:
    """A gate with an opinion and, unless pending, a decision."""
    pending = status is ApprovalStatus.PENDING
    offset = timedelta(minutes=-1 if judged_late else 1)
    with factory() as s:
        request = ApprovalRequest(
            workspace_id=workspace_id,
            gate=ApprovalGate(gate),
            status=status,
            decided_by_id=None if pending else decided_by,
            decided_at=None if pending else datetime.now(UTC) + offset,
        )
        s.add(request)
        s.flush()
        opinion = GateOpinion(
            gate=gate,
            repository=repository,
            decider="policy:auto-approver@sha256:" + "0" * 64,
            reasons=list(reasons),
            **classes,  # type: ignore[arg-type]
        )
        record_opinion(s, request, opinion)
        s.commit()
        return request.id


def test_agreement_is_per_repository_and_gate(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    for _ in range(3):
        _judged(factory, APPROVED)
    _judged(factory, REJECTED, "risk_class_high")
    wrong = _judged(factory, REJECTED)
    _judged(factory, APPROVED, gate="pr")
    _judged(factory, APPROVED, repository="acme/other")

    app, other = read()

    assert (app["repository"], other["repository"]) == ("acme/app", "acme/other")
    spec, pr = app["gates"]
    assert (spec["gate"], spec["decisions"], spec["agreed"]) == ("spec", 5, 4)
    assert spec["agreement_rate"] == 0.8
    assert spec["lower_bound"] == pytest.approx(0.376, abs=0.001)
    assert (pr["gate"], pr["decisions"], pr["disagreements"]) == ("pr", 1, [])
    [disagreement] = spec["disagreements"]
    assert disagreement["approval_id"] == str(wrong)
    assert (disagreement["would_approve"], disagreement["decision"]) == (True, "rejected")


def test_a_disagreement_gives_the_reasons_and_not_who_decided(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    _judged(factory, APPROVED, "no_held_out_scenarios")
    _judged(factory, ApprovalStatus.CHANGES_REQUESTED)

    [report] = read()

    first, second = report["gates"][0]["disagreements"]
    assert (first["would_approve"], first["decision"]) == (False, "approved")
    assert first["reasons"] == ["no_held_out_scenarios"]
    assert (second["would_approve"], second["decision"]) == (True, "changes_requested")
    assert str(PERSON) not in str(report)


def test_only_a_persons_decision_counts(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    """Nor does one show before a person has made theirs."""
    _judged(factory, ApprovalStatus.PENDING, "no_plan")
    _judged(factory, ApprovalStatus.EXPIRED, decided_by=None)
    _judged(factory, APPROVED, decided_by=None)

    [report] = read()

    assert report["gates"] == []
    assert "no_plan" not in str(report)


def test_a_pr_gate_judged_only_before_its_decision_does_not_count(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    _judged(factory, REJECTED, "missing: required_checks_green", gate="pr", judged_late=False)
    _judged(factory, REJECTED, "risk_class_high", gate="plan", judged_late=False)

    [report] = read()

    assert [gate["gate"] for gate in report["gates"]] == ["plan"]


def test_a_gates_newest_opinion_is_the_one_that_counts(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    approval_id = _judged(factory, APPROVED, "missing: required_checks_green", gate="pr")
    with factory() as s:
        request = s.get(ApprovalRequest, approval_id)
        assert request is not None
        details = s.scalars(select(AuditLog.details).where(AuditLog.action == GATE_OPINION)).one()
        record_opinion(s, request, GateOpinion.model_validate({**details, "reasons": []}))
        s.commit()

    [report] = read()

    [gate] = report["gates"]
    assert (gate["decisions"], gate["agreed"]) == (1, 1)


def test_estimate_misses_are_counted(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    low, high = RiskClass.LOW, RiskClass.HIGH
    _judged(factory, APPROVED, gate="pr", estimated_class=low, final_class=low)
    _judged(factory, APPROVED, gate="pr", estimated_class=high, final_class=low)
    _judged(factory, ApprovalStatus.PENDING, gate="pr", estimated_class=low, final_class=high)
    _judged(factory, APPROVED, gate="pr", final_class=high)
    _judged(factory, APPROVED, estimated_class=low)

    [report] = read()

    assert (report["estimates"], report["estimate_misses"]) == (3, 1)


def test_another_workspaces_gates_are_not_reported(
    factory: sessionmaker[Session], read: Callable[..., Any]
) -> None:
    _judged(factory, APPROVED)

    assert read(OTHER) == []
    assert len(read()) == 1


def test_the_lower_bound_is_the_wilson_one() -> None:
    assert agreement_lower_bound(0, 10) == 0.0
    assert agreement_lower_bound(10, 10) == pytest.approx(0.7225, abs=0.0001)
    assert agreement_lower_bound(95, 100) == pytest.approx(0.8882, abs=0.0001)
    # No amount of agreement is certainty.
    assert 0.99 < agreement_lower_bound(1000, 1000) < 1.0
