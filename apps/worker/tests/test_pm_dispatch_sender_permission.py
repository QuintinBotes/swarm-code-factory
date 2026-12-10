"""The label sender's GitHub permission on the target repository gates dispatch (#391).

* below ``min_sender_permission`` (default ``write``) the issue is skipped with
  ``sender_permission_insufficient``;
* a non-empty ``allowed_senders`` must also list the sender; an empty one lets the
  permission alone decide on GitHub Issues (other trackers: still nobody);
* when GitHub cannot answer, nothing dispatches, ``sender_permission_unknown`` is
  audited and the delivery retries;
* GitHub is asked about the routed repository, and its answer is reused for five
  minutes per (repository, login);
* every audited decision after the read carries the resolved permission.

Hermetic: the fixtures of ``test_pm_dispatch`` and a fake GitHub client.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import test_pm_dispatch as _base
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.audit import AuditLog
from scf_api.schemas.pm import PMDispatchConfig
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import AgentObjective
from scf_db.models import AgentRun, Budget, CostEvent
from scf_db.models.enums import BudgetScope, CostEventKind, PMDeliveryStatus, RunStatus
from scf_integrations.errors import GitHubError
from scf_worker.reliability import TransientError
from scf_worker.tasks import pm_dispatch as pm_dispatch_module
from scf_worker.tasks.pm_sync import process_webhook

globals().update(
    {
        name: getattr(_base, name)
        for name in ("factory", "project_id", "connections", "fake_adapter")
    }
)


class FakeGitHub:
    """Answers one permission, or raises; records who was asked about what."""

    def __init__(self, answer: str | Exception) -> None:
        self.answer = answer
        self.asked: list[tuple[uuid.UUID, str, str]] = []

    def client_for(self, _session: Session, workspace_id: uuid.UUID, repo: str) -> Any:
        fake = self

        class _Client:
            def collaborator_permission(self, repo_: str, user: str) -> str:
                fake.asked.append((workspace_id, repo_, user))
                if isinstance(fake.answer, Exception):
                    raise fake.answer
                return fake.answer

            def close(self) -> None:
                pass

        assert repo == "acme/widgets"  # the routed repository, never another
        return _Client()


def _github(monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> FakeGitHub:
    fake = FakeGitHub(answer)
    monkeypatch.setattr(pm_dispatch_module, "_github_client_for", fake.client_for)
    return fake


def _run(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    audit: AuditLog,
    **dispatch: Any,
) -> tuple[dict, list[AgentObjective], uuid.UUID]:
    connection_id = _base._seed_connection(
        factory, project_id, dispatch=_base._dispatch_config(**dispatch)
    )
    row_id = _base._seed_delivery(factory, connection_id)
    enqueued: list[AgentObjective] = []
    result = process_webhook(
        factory,
        row_id,
        connections=connections,
        payload=_base._payload(),
        enqueue_run=enqueued.append,
        audit=audit,
    )
    return result, enqueued, row_id


@pytest.mark.parametrize(
    ("permission", "minimum", "allowed", "outcome"),
    [
        ("write", "write", ["octocat"], "dispatched"),
        ("admin", "write", ["octocat"], "dispatched"),
        ("maintain", "maintain", ["octocat"], "dispatched"),
        ("read", "write", ["octocat"], "sender_permission_insufficient"),
        ("triage", "write", ["octocat"], "sender_permission_insufficient"),
        ("none", "write", ["octocat"], "sender_permission_insufficient"),
        ("write", "maintain", ["octocat"], "sender_permission_insufficient"),
        ("maintain", "admin", ["octocat"], "sender_permission_insufficient"),
        # An empty list: the permission alone decides (criterion 3).
        ("write", "write", [], "dispatched"),
        ("read", "write", [], "sender_permission_insufficient"),
        # A non-empty list must name the sender, whatever GitHub says.
        ("admin", "write", ["someone-else"], "sender_not_allowed"),
    ],
)
def test_the_senders_repository_permission_decides_dispatch(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    fake_adapter: Any,
    monkeypatch: pytest.MonkeyPatch,
    permission: str,
    minimum: str,
    allowed: list[str],
    outcome: str,
) -> None:
    github = _github(monkeypatch, permission)
    audit = AuditLog()
    result, enqueued, _ = _run(
        factory,
        connections,
        project_id,
        audit,
        allowed_senders=allowed,
        min_sender_permission=minimum,
    )

    if outcome == "dispatched":
        assert result["dispatch_action"] == "dispatched"
        assert len(enqueued) == 1
        [row] = [e for e in audit.store.all() if e.action == "pm_dispatch"]
    else:
        assert result["dispatch_reason"] == outcome
        assert enqueued == []
        assert _base._runs(factory) == []
        [row] = [e for e in audit.store.all() if e.status == outcome]
    if outcome == "sender_not_allowed":
        assert github.asked == []  # refused before GitHub is asked
        assert "sender_permission" not in row.metadata
    else:
        assert github.asked == [(_base.WS_ID, "acme/widgets", "octocat")]
        assert row.metadata["sender_permission"] == permission  # criterion 6


@pytest.mark.parametrize(
    "answer", [GitHubError("bad gateway", status_code=502), GitHubError("timed out"), None]
)
def test_when_github_cannot_answer_nothing_dispatches_and_the_delivery_retries(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    fake_adapter: Any,
    monkeypatch: pytest.MonkeyPatch,
    answer: Exception | None,
) -> None:
    if answer is None:  # no App credentials for the workspace
        monkeypatch.setattr(pm_dispatch_module, "_github_client_for", lambda *_: None)
    else:
        _github(monkeypatch, answer)
    audit = AuditLog()
    row_id = _base._seed_delivery(factory, _base._seed_connection(factory, project_id))
    enqueued: list[AgentObjective] = []
    with pytest.raises(TransientError):  # ScfTask retries it under its budget
        process_webhook(
            factory,
            row_id,
            connections=connections,
            payload=_base._payload(),
            enqueue_run=enqueued.append,
            audit=audit,
        )

    assert enqueued == []
    assert _base._runs(factory) == []
    delivery = _base._delivery(factory, row_id)
    assert delivery.status == PMDeliveryStatus.ERROR
    assert "sender_permission_unknown" in (delivery.error or "")
    [row] = [e for e in audit.store.all() if e.status == "sender_permission_unknown"]
    assert row.metadata["sender_permission"] == "unknown"
    # Never cached: the next try asks GitHub again.
    assert pm_dispatch_module._permission_cache == {}


def test_githubs_answer_is_reused_for_five_minutes_per_repository_and_login(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github(monkeypatch, "write")
    now = [1000.0]
    monkeypatch.setattr(pm_dispatch_module, "_monotonic", lambda: now[0])
    ask = pm_dispatch_module._sender_permission

    assert ask(factory, _base.WS_ID, "acme/widgets", "octocat") == "write"
    now[0] += 299
    assert ask(factory, _base.WS_ID, "Acme/Widgets", "OctoCat") == "write"
    assert len(github.asked) == 1
    assert ask(factory, _base.WS_ID, "acme/widgets", "hubot") == "write"  # another login
    assert len(github.asked) == 2
    now[0] += 2  # past five minutes since the first answer
    github.answer = "read"
    assert ask(factory, _base.WS_ID, "acme/widgets", "octocat") == "read"
    assert len(github.asked) == 3


def test_min_sender_permission_defaults_to_write_and_takes_only_writer_levels() -> None:
    assert PMDispatchConfig().min_sender_permission == "write"
    assert PMDispatchConfig(min_sender_permission="admin").min_sender_permission == "admin"
    for level in ("read", "triage", "none", "owner"):
        with pytest.raises(ValidationError):
            PMDispatchConfig(min_sender_permission=level)  # type: ignore[arg-type]


def test_an_empty_allow_list_still_allows_nobody_unless_permission_decides() -> None:
    config = PMDispatchConfig()
    assert config.sender_allowed("octocat") is False  # Jira, Linear, GitLab
    assert config.sender_allowed("octocat", empty_allows=True) is True  # GitHub Issues
    assert config.sender_allowed(None, empty_allows=True) is False
    listed = PMDispatchConfig(allowed_senders=["OctoCat"])
    assert listed.sender_allowed("octocat", empty_allows=True) is True
    assert listed.sender_allowed("mallory", empty_allows=True) is False


@pytest.mark.parametrize(
    ("sender_type", "spent", "outcome"),
    [("Bot", "10", "held"), ("Bot", "1", "automatic"), ("User", "10", "person")],
)
def test_a_label_an_app_added_starts_a_run_only_within_the_budget(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    fake_adapter: Any,
    monkeypatch: pytest.MonkeyPatch,
    sender_type: str,
    spent: str,
    outcome: str,
) -> None:
    """#626: no person started it, so the budgets are asked first; a person is not."""
    _github(monkeypatch, "write")
    connection_id = _base._seed_connection(
        factory, project_id, dispatch=_base._dispatch_config(allowed_senders=[])
    )
    row_id = _base._seed_delivery(factory, connection_id)
    with factory() as session:
        session.add(
            Budget(
                workspace_id=_base.WS_ID,
                name="night",
                scope=BudgetScope.REPOSITORY,
                repository="acme/widgets",
                amount=Decimal("10"),
                automatic_only=True,
                hard_cap=False,
            )
        )
        earlier = AgentRun(
            workspace_id=_base.WS_ID,
            status=RunStatus.SUCCEEDED,
            inputs={"context": {"repo_full_name": "acme/widgets", "automatic": True}},
        )
        session.add(earlier)
        session.flush()
        session.add(
            CostEvent(
                workspace_id=_base.WS_ID,
                agent_run_id=earlier.id,
                kind=CostEventKind.COMPLETION,
                provider="anthropic",
                model="m",
                cost_usd=Decimal(spent),
                request_id="earlier",
                occurred_at=datetime.now(UTC),
            )
        )
        session.commit()
    enqueued: list[AgentObjective] = []
    result = process_webhook(
        factory,
        row_id,
        connections=connections,
        payload=_base._payload(sender_type=sender_type),
        enqueue_run=enqueued.append,
    )

    if outcome == "held":
        assert result["dispatch_reason"].startswith("budget_pause: budget 'night'")
        assert enqueued == []
    else:
        assert result["dispatch_action"] == "dispatched"
        assert enqueued[0].context.get("automatic", False) is (outcome == "automatic")
