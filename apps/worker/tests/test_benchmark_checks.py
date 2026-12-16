"""Scheduled benchmark checks and their drift alarm (#627)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_db.benchmark_checks import SCHEDULED, BenchmarkSchedule, promotion_hold
from scf_db.models import AuditLog, FactoryPause, Workspace
from scf_db.models.benchmark import BenchmarkSubmission, SelfEvalBaseline
from scf_db.models.paging import Page
from scf_worker import benchmark_checks as bc
from scf_worker.beat import BEAT_SCHEDULE, BENCHMARK_CHECK_TASK
from scf_worker.celery_app import celery_app

Factory = sessionmaker[Session]
NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
CONFIG: dict[str, Any] = {
    "models": {"builder": "model-a", "provider": "anthropic"},
    "models_digest": "m1",
    "policies": {"repo-1": "p1"},
    "policy_digest": "pd1",
    "prompts_digest": "pr1",
}


def _workspace(factory: Factory, **schedule: Any) -> uuid.UUID:
    ws = uuid.uuid4()
    settings = {"benchmarks": schedule} if schedule else {}
    with factory() as session:
        session.add(Workspace(id=ws, name="w", slug=f"w-{ws.hex[:8]}", settings=settings))
        session.commit()
    return ws


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch, factory: Factory) -> dict[str, Any]:
    """No spend refusal, a fixed configuration, and the cases queued instead of sent."""
    state: dict[str, Any] = {"config": dict(CONFIG), "refusal": None}
    monkeypatch.setattr(bc, "start_refusal", lambda *_a: state["refusal"])
    monkeypatch.setattr(bc, "configuration", lambda *_a: dict(state["config"]))
    return state


def _results(*outcomes: str) -> bc.Measure:
    """A measure that ends case ``i`` with ``outcomes[i]``."""

    def measure(
        _f: Factory, _ws: uuid.UUID, slug: str, index: int
    ) -> tuple[list[dict[str, Any]], int]:
        return [{"case_id": f"{slug}-{index}", "outcome": outcomes[index]}], len(outcomes)

    return measure


def _run(factory: Factory, check_id: uuid.UUID, measure: bc.Measure) -> None:
    index: int | None = 0
    while index is not None:
        index = bc.run_step(factory, check_id, index, measure=measure)


def _factory_bench_check(factory: Factory, ws: uuid.UUID, at: datetime = NOW) -> uuid.UUID:
    ids = bc.start_due(factory, ws, now=at)
    with factory() as session:
        return session.scalars(
            select(BenchmarkSubmission.id).where(
                BenchmarkSubmission.id.in_(ids),
                BenchmarkSubmission.benchmark_suite_id == bc._suite(session, bc.FACTORY_BENCH).id,
            )
        ).one()


def test_the_beat_runs_the_check_hourly() -> None:
    entry = BEAT_SCHEDULE["benchmark-check"]
    assert entry == {"task": BENCHMARK_CHECK_TASK, "schedule": 3600.0}
    assert {bc.CHECK_TASK, bc.CASE_TASK} <= set(celery_app.tasks)


def test_off_by_default(factory: Factory, started: dict[str, Any]) -> None:
    ws = _workspace(factory)
    assert BenchmarkSchedule().enabled is False
    assert bc.start_due(factory, ws, now=NOW) == []


def test_due_first_then_on_each_change_then_on_schedule() -> None:
    every = BenchmarkSchedule(enabled=True, interval_days=7)
    assert bc.due(None, CONFIG, every, NOW) == "first"
    last = BenchmarkSubmission(status="scored", config=dict(CONFIG), submitted_at=NOW)
    assert bc.due(last, CONFIG, every, NOW + timedelta(hours=1)) is None  # within the gap
    later = NOW + timedelta(hours=7)
    assert bc.due(last, CONFIG, every, later) is None  # nothing changed
    for part, key, value in (
        ("models", "models_digest", "m2"),
        ("policy", "policies", {"repo-1": "p2"}),
        ("prompts", "prompts_digest", "pr2"),
    ):
        now = {**CONFIG, key: value}
        assert bc.changed(CONFIG, now) == [part]
        assert bc.due(last, now, every, later) == "config_change"
    # A repository connected later changes no policy a run reads.
    assert bc.changed(CONFIG, {**CONFIG, "policies": {"repo-1": "p1", "repo-2": "x"}}) == []
    assert bc.due(last, CONFIG, every, NOW + timedelta(days=7)) == "schedule"
    last.status = "pending"
    assert bc.due(last, {**CONFIG, "models_digest": "m2"}, every, later) is None  # one at a time
    last.status = "rejected"
    assert bc.due(last, CONFIG, every, later) is None
    assert bc.due(last, CONFIG, every, NOW + timedelta(days=1)) == "retry"


def test_a_due_check_records_model_ids_and_policy_digest(
    factory: Factory, started: dict[str, Any]
) -> None:
    ws = _workspace(factory, enabled=True)
    ids = bc.start_due(factory, ws, now=NOW)
    assert len(ids) == 2  # forge-factory-bench and the ctxbench proxy
    assert bc.start_due(factory, ws, now=NOW + timedelta(minutes=5)) == []  # never twice
    with factory() as session:
        row = session.get(BenchmarkSubmission, ids[0])
        assert row is not None
        assert (row.agent_mode, row.status, row.model_label) == (SCHEDULED, "pending", "model-a")
        assert row.config["models"]["builder"] == "model-a"
        assert row.config["policy_digest"] == "pd1"
        assert row.config["prompts_digest"] == "pr1"
        assert row.config["trigger"] == "first"


def test_a_spent_cap_or_hold_starts_nothing_and_stops_a_running_check(
    factory: Factory, started: dict[str, Any]
) -> None:
    ws = _workspace(factory, enabled=True)
    started["refusal"] = "hard cap spent"
    assert bc.start_due(factory, ws, now=NOW) == []
    started["refusal"] = None
    check = _factory_bench_check(factory, ws)
    assert bc.run_step(factory, check, 0, measure=_results("resolved", "resolved")) == 1
    started["refusal"] = "hard cap spent"
    measured: list[int] = []

    def measure(*args: Any) -> Any:
        measured.append(1)
        return _results("resolved", "resolved")(*args)

    assert bc.run_step(factory, check, 1, measure=measure) is None
    assert measured == []
    with factory() as session:
        row = session.get(BenchmarkSubmission, check)
        assert row is not None and row.status == "rejected"
        assert row.config["reason"] == "hard cap spent"


def test_a_regression_beyond_the_margin_holds_promotion_and_is_audited(
    factory: Factory, started: dict[str, Any]
) -> None:
    ws = _workspace(factory, enabled=True, margin=0.25)
    first = _factory_bench_check(factory, ws)
    _run(factory, first, _results("resolved", "resolved", "resolved", "resolved"))
    with factory() as session:
        baseline = session.scalars(select(SelfEvalBaseline)).one()
        assert baseline.baseline_rate == 1.0  # the first result freezes the baseline
        assert promotion_hold(session, ws) is None

    # Three of four is within a 25% margin.
    started["config"] = {**CONFIG, "models_digest": "m2"}
    within = _factory_bench_check(factory, ws, NOW + timedelta(hours=7))
    _run(factory, within, _results("resolved", "resolved", "resolved", "not_resolved"))
    with factory() as session:
        assert session.get(BenchmarkSubmission, within).status == "scored"  # type: ignore[union-attr]
        assert promotion_hold(session, ws) is None

    # Two of four is not: the model change that did it is on the record.
    started["config"] = {**CONFIG, "models": {"builder": "model-b"}, "models_digest": "m3"}
    worse = _factory_bench_check(factory, ws, NOW + timedelta(hours=14))
    _run(factory, worse, _results("resolved", "resolved", "not_resolved", "not_resolved"))
    with factory() as session:
        row = session.get(BenchmarkSubmission, worse)
        assert row is not None and row.status == "flagged"
        assert row.composite_score == 0.5
        assert row.config["changed"] == ["models"]
        assert session.scalars(select(SelfEvalBaseline)).one().baseline_rate == 1.0  # frozen
        hold = promotion_hold(session, ws)
        assert hold is not None and hold.startswith("benchmark_regression: forge-factory-bench")
        audit = session.scalars(
            select(AuditLog).where(AuditLog.action == "benchmark.regression")
        ).one()
        assert audit.severity == "critical"
        assert audit.details["models"] == {"builder": "model-b"}
        pages = session.scalars(select(Page)).all()
        assert [(p.workspace_id, p.reason) for p in pages] == [(ws, "benchmark_regression")]


def test_a_redelivered_case_is_never_paid_for_twice(
    factory: Factory, started: dict[str, Any]
) -> None:
    ws = _workspace(factory, enabled=True)
    check = _factory_bench_check(factory, ws)
    with factory() as session:
        row = session.get(BenchmarkSubmission, check)
        assert row is not None
        row.scores = {"cases": [], "started": 0}  # the worker died during case 0
        session.commit()

    def never(*_a: Any) -> Any:
        raise AssertionError("measured twice")

    assert bc.run_step(factory, check, 0, measure=never) is None
    with factory() as session:
        row = session.get(BenchmarkSubmission, check)
        assert row is not None and row.status == "rejected"


def test_a_case_that_cannot_be_scored_ends_the_check_without_a_baseline(
    factory: Factory, started: dict[str, Any]
) -> None:
    ws = _workspace(factory, enabled=True)
    check = _factory_bench_check(factory, ws)
    _run(factory, check, _results("infrastructure_error", "resolved"))
    with factory() as session:
        row = session.get(BenchmarkSubmission, check)
        assert row is not None and row.status == "rejected"
        assert session.scalars(select(SelfEvalBaseline)).first() is None


def test_start_refusal_asks_the_schedule_the_caps_and_the_budgets(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scf_api.services import observability_analytics_service as analytics

    class Caps:
        cap: Any = None
        hold: Any = None

        def hard_cap_refusal(self, **_kw: Any) -> Any:
            return self.cap

        def automatic_start_hold(self, **_kw: Any) -> Any:
            return self.hold

    caps = Caps()
    monkeypatch.setattr(analytics, "build_analytics_service", lambda _f: caps)
    off, on = _workspace(factory), _workspace(factory, enabled=True)
    assert (bc.start_refusal(factory, off) or "").startswith("benchmarks_off")
    assert bc.start_refusal(factory, on) is None
    caps.hold = type("Hold", (), {"reason": "budget_paused"})()
    assert bc.start_refusal(factory, on) == "budget_paused"
    caps.cap = type("Cap", (), {"reason": "hard_cap_spent"})()
    assert bc.start_refusal(factory, on) == "hard_cap_spent"
    with factory() as session:
        session.add(FactoryPause(workspace_id=on, reason="x", paused_by="user:x", paused_at=NOW))
        session.commit()
    assert (bc.start_refusal(factory, on) or "").startswith("factory_paused")


def test_prompts_digest_covers_the_system_prompts() -> None:
    import scf_worker.review

    marker = '"You' + " are "
    assert marker in Path(scf_worker.review.__file__).read_text(encoding="utf-8")
    assert bc.prompts_digest().startswith("sha256:")


def test_a_factory_bench_case_runs_the_builder_and_scores_it(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Case 0 end to end: the known-good change scores, then the builder's (canned) run."""
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    ws = _workspace(factory, enabled=True)
    results, total = bc.measure(factory, ws, bc.FACTORY_BENCH, 0)
    assert total == 20
    # The canned client changes nothing, so the case is scored and not resolved.
    assert results[0]["outcome"] == "not_resolved", results


@pytest.mark.postgres
def test_the_ctxbench_proxy_scores_and_leaves_no_rows(pg_database: Any) -> None:
    """The free proxy ingests its corpus, searches each question, then rolls it all back."""
    from sqlalchemy import func

    factory = sessionmaker(bind=pg_database, expire_on_commit=False, class_=Session)
    results, total = bc.measure(factory, uuid.uuid4(), bc.CTXBENCH, 0)
    resolved = sum(r["outcome"] == "resolved" for r in results)
    assert total == len(results) > 0
    assert resolved / total >= 0.9  # the committed baseline is 0.98
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Workspace)) == 0
