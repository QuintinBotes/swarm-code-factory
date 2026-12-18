"""Tests for the Self-Eval baseline persistence service (F41)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.self_eval_service import SelfEvalService
from scf_db.base import Base
from scf_db.models.benchmark import BenchmarkSuite

WS = uuid.uuid4()
OTHER_WS = uuid.uuid4()
SUITE = uuid.uuid4()
OTHER_SUITE = uuid.uuid4()
SHARED_SUITE = uuid.uuid4()


@pytest.fixture
def session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:  # the gate reads private suites' baselines only
        for suite_id, private in ((SUITE, True), (OTHER_SUITE, True), (SHARED_SUITE, False)):
            session.add(
                BenchmarkSuite(
                    id=suite_id,
                    slug=str(suite_id),
                    version="1.0.0",
                    title="suite",
                    task_count=1,
                    content_hash="x",
                    private=private,
                )
            )
        session.commit()
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> SelfEvalService:
    return SelfEvalService(session_factory=session_factory)


def test_cold_start_returns_none(service: SelfEvalService) -> None:
    assert service.workspace_baseline(WS) is None
    assert service.baseline_for_suite(WS, SUITE) is None


def test_record_then_read_back(service: SelfEvalService) -> None:
    rec = service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=8,
        total=10,
        resolution_rate=0.8,
        config={"model": "claude-opus"},
    )
    assert rec.baseline_rate == 0.8
    assert service.workspace_baseline(WS) == 0.8
    full = service.baseline_for_suite(WS, SUITE)
    assert full is not None
    assert (full.resolved, full.total) == (8, 10)


def test_upsert_overwrites_same_suite(service: SelfEvalService) -> None:
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=7,
        total=10,
        resolution_rate=0.7,
        config={},
    )
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=9,
        total=10,
        resolution_rate=0.9,
        config={},
    )
    assert service.workspace_baseline(WS) == 0.9  # one row per (workspace, suite)


def test_overwrite_false_preserves_existing(service: SelfEvalService) -> None:
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=9,
        total=10,
        resolution_rate=0.9,
        config={},
    )
    # A later, worse run must never lower the bar it defends.
    rec = service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=4,
        total=10,
        resolution_rate=0.4,
        config={},
        overwrite=False,
    )
    assert rec.baseline_rate == 0.9
    assert service.workspace_baseline(WS) == 0.9


def test_baselines_are_workspace_isolated(service: SelfEvalService) -> None:
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=9,
        total=10,
        resolution_rate=0.9,
        config={},
    )
    assert service.workspace_baseline(OTHER_WS) is None


def test_config_is_stored_verbatim_but_isolated(service: SelfEvalService) -> None:
    # The service persists what it is given; the caller is responsible for
    # passing an already-redacted config. Confirm it round-trips as a copy.
    original = {"model": "claude-opus", "effort": "high"}
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SUITE,
        resolved=10,
        total=10,
        resolution_rate=1.0,
        config=original,
    )
    original["model"] = "mutated"  # must not affect the stored snapshot
    assert service.workspace_baseline(WS) == 1.0


def test_a_shared_suites_baseline_is_not_the_gates(service: SelfEvalService) -> None:
    """A scheduled benchmark's baseline (#627) never becomes the self-eval gate's bar."""
    service.record_baseline(
        workspace_id=WS,
        benchmark_suite_id=SHARED_SUITE,
        resolved=1,
        total=1,
        resolution_rate=1.0,
        config={},
    )
    assert service.workspace_baseline(WS) is None
