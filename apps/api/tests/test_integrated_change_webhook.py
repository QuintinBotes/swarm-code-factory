"""A merged pull request completes the governed run that waits on it (#614)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import test_review_changes_requested as _base
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.routers.integration import get_review_engine_factory
from scf_contracts import RiskClass, RiskEvaluation
from scf_db.models import ChangeOutcome, IntegrationQueueEntry, WorkflowRun
from scf_db.risk_repository import RiskRepository
from scf_integrations import sign_github_payload
from scf_workflow.temporal.payloads import ChangeIntegrated

globals().update({name: getattr(_base, name) for name in ("factory", "github", "client")})

PERSON = {"login": "dev", "type": "User"}
APP = {"login": "scf[bot]", "type": "Bot"}


class FakeEngine:
    def __init__(self) -> None:
        self.told: list[tuple[uuid.UUID, ChangeIntegrated]] = []
        self.down = False

    async def achange_integrated(self, run_id: uuid.UUID, change: ChangeIntegrated) -> bool:
        if self.down:
            raise ConnectionError("no workflow server")
        self.told.append((run_id, change))
        return True


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


def _run(factory: sessionmaker[Session], number: int = 7) -> uuid.UUID:
    """A governed run that opened pull request #7, whose workflow recorded ``number``."""
    run_id = _base._run(factory)
    assert run_id is not None
    with factory() as s:
        s.get_one(WorkflowRun, run_id).context = {"pull_request": {"number": number}}
        s.commit()
    return run_id


def _queued(factory: sessionmaker[Session], state: str) -> None:
    with factory() as s:
        classification = RiskRepository(s).record_classification(
            _base.WS,
            RiskEvaluation(derived_class=RiskClass.LOW, final_class=RiskClass.LOW),
            commit_sha="h",
            signals={},
            enforcement_mode="enforcing",
        )
        s.add(
            IntegrationQueueEntry(
                workspace_id=_base.WS,
                repository=_base.REPO,
                target_branch="main",
                pr_number=7,
                queued_head="h",
                head_sha="h",
                merge_method="squash",
                risk_class="low",
                classification_id=classification.id,
                state=state,
            )
        )
        s.commit()


def _closed(client: TestClient, *, merged: bool = True, by: dict[str, str] | None = None) -> None:
    payload = {
        "action": "closed",
        "repository": {"full_name": _base.REPO},
        "pull_request": {
            "number": 7,
            "head": {"ref": "scf/feature"},
            "merged": merged,
            "merged_by": by,
            "merged_at": "2026-12-01T10:00:00Z",
            "closed_at": "2026-12-01T10:00:00Z",
            "merge_commit_sha": "a" * 40,
        },
    }
    body = json.dumps(payload).encode()
    response = client.post(
        "/integration/github/webhooks",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": sign_github_payload(_base.SECRET, body),
        },
    )
    assert response.status_code == 200, response.text


def test_a_person_who_merged_the_change_is_recorded(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    run_id = _run(factory)

    _closed(client, by=PERSON)

    [(told, change)] = engine.told
    assert told == run_id
    assert (change.reason, change.actor) == ("integrated_by_person", "github:dev")
    assert change.details == {"pull_request": 7, "commit": "a" * 40}


@pytest.mark.parametrize(
    ("state", "by", "reason"),
    [
        ("integrated", APP, "integrated_by_policy"),
        ("queued", APP, "integrated_by_policy"),  # the delivery outran the queue's commit
        ("queued", PERSON, "integrated_by_person"),  # a person did not wait for the queue
        ("left", APP, "integrated_on_host"),
        (None, APP, "integrated_on_host"),
    ],
)
def test_only_what_the_queue_held_counts_as_integrated_by_policy(
    client: TestClient,
    factory: sessionmaker[Session],
    engine: FakeEngine,
    state: str | None,
    by: dict[str, str],
    reason: str,
) -> None:
    _run(factory)
    if state is not None:
        _queued(factory, state)

    _closed(client, by=by)

    assert [change.reason for _, change in engine.told] == [reason]


@pytest.mark.parametrize(
    "prepare",
    [
        lambda factory: _run(factory, number=8),  # the run's own pull request is another
        lambda factory: _base._run(factory, governed=False),
        lambda factory: None,
    ],
    ids=["another-pull-request", "ungoverned", "no-run"],
)
def test_a_merge_that_is_not_the_run_s_own_change_moves_no_run(
    client: TestClient,
    factory: sessionmaker[Session],
    engine: FakeEngine,
    prepare: Callable[[sessionmaker[Session]], object],
) -> None:
    prepare(factory)
    _closed(client, by=PERSON)
    assert engine.told == []


def test_a_pull_request_closed_unmerged_moves_no_run(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    _run(factory)
    _closed(client, merged=False)
    assert engine.told == []


def test_the_delivery_is_recorded_though_the_run_could_not_be_told(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    _run(factory)
    engine.down = True
    _closed(client, by=PERSON)
    with factory() as s:
        assert s.scalars(select(ChangeOutcome.outcome)).all() == ["landed"]


def test_an_engine_whose_runs_do_not_wait_is_left_alone(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    @contextmanager
    def other(workspace_id: uuid.UUID) -> Iterator[Any]:
        yield object()

    client.app.dependency_overrides[get_review_engine_factory] = lambda: other  # type: ignore[attr-defined]
    _run(factory)
    _closed(client, by=PERSON)
    assert engine.told == []
