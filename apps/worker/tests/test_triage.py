"""Issue triage part 1: likely duplicates and already-fixed issues (#398)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.schemas.pm import PMDispatchConfig
from scf_contracts.pm import ExternalTask, PMProvider, StatusCategory
from scf_db.base import Base
from scf_db.models import KnowledgeSource, Project, Workspace
from scf_db.models.enums import PMProvider as DbPMProvider
from scf_db.models.pm import PMConnection, PMWebhookDelivery
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_knowledge.service import KnowledgeService
from scf_knowledge.tracker import issue_chunks, pull_chunks
from scf_worker.tasks import pm_dispatch, triage

WS = uuid.UUID("00000000-0000-0000-0000-0000000398a1")
WS_OTHER = uuid.UUID("00000000-0000-0000-0000-0000000398a2")
REPO = "acme/widgets"
FIXTURE = Path(__file__).parent / "fixtures" / "triage_issues.json"


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws"))
        s.add(Workspace(id=WS_OTHER, name="Other", slug="other"))
        s.commit()
    yield sf
    engine.dispose()


def _knowledge(factory: sessionmaker[Session], *, vector: bool = True) -> KnowledgeService:
    return KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(dimension=256) if vector else None, None
    )


def _index(
    knowledge: KnowledgeService,
    factory: sessionmaker[Session],
    items: list[dict[str, Any]],
    *,
    repo: str = REPO,
    workspace_id: uuid.UUID = WS,
) -> None:
    with factory() as s:
        source = KnowledgeSource(
            workspace_id=workspace_id,
            kind="url",
            name=f"{repo} tracker",
            uri=f"https://github.com/{repo}",
            config={"tracker": "github"},
        )
        s.add(source)
        s.commit()
        source_id = str(source.id)
    chunks = []
    for item in items:
        if item.get("pull"):
            chunks += pull_chunks(item, [], [])
        else:
            chunks += issue_chunks(item, [])
    knowledge.index(source_id, chunks)


def _issue(number: int, title: str, body: str, state: str = "closed") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "user": {"login": "someone"},
        "created_at": "2026-11-01T00:00:00Z",
        "closed_at": "2026-11-02T00:00:00Z" if state == "closed" else None,
    }


def _pull(number: int, title: str, body: str, *, merged: bool) -> dict[str, Any]:
    return {
        **_issue(number, title, body),
        "pull": True,
        "merged_at": "2026-11-03T00:00:00Z" if merged else None,
        "merge_commit_sha": "abc1234" if merged else None,
    }


EXPORT = "Export reports as CSV files from the reports page with a download button"


# --- AC1: the triage block ------------------------------------------------- #


def test_triage_block_defaults_and_validation() -> None:
    config = PMDispatchConfig()
    assert config.triage.enabled is False
    assert config.triage.label == "scf:possible-duplicate"
    assert 0 < config.triage.threshold <= 1
    custom = PMDispatchConfig.model_validate(
        {"triage": {"enabled": True, "label": "dup?", "threshold": 0.7}}
    )
    assert (custom.triage.enabled, custom.triage.label, custom.triage.threshold) == (
        True,
        "dup?",
        0.7,
    )
    for bad in ({"threshold": 0}, {"threshold": 1.5}, {"label": ""}, {"close": True}):
        with pytest.raises(ValueError):
            PMDispatchConfig.model_validate({"triage": bad})


# --- AC2: issues.opened queues one triage task ------------------------------ #


def _connection(factory: sessionmaker[Session], *, triage: bool = True) -> PMConnection:
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key=uuid.uuid4().hex[:8].upper())
        s.add(project)
        s.flush()
        connection = PMConnection(
            workspace_id=WS,
            project_id=project.id,
            provider=DbPMProvider.GITHUB_ISSUES,
            name="widgets",
            external_project_key=REPO,
            external_project_id=REPO,
            config={"dispatch": {"triage": {"enabled": triage}}},
        )
        s.add(connection)
        s.commit()
        s.expunge(connection)
        return connection


def _delivery(
    factory: sessionmaker[Session], connection: PMConnection, delivery_id: str, *, minute: int = 0
) -> PMWebhookDelivery:
    with factory() as s:
        row = PMWebhookDelivery(
            provider=DbPMProvider.GITHUB_ISSUES,
            connection_id=connection.id,
            delivery_id=delivery_id,
            event_type="issue.created",
            external_id="7",
            payload_hash=delivery_id,
            signature_valid=True,
            received_at=datetime(2026, 12, 1, 12, minute, tzinfo=UTC),
        )
        s.add(row)
        s.commit()
        s.expunge(row)
        return row


def _opened(**extra: Any) -> dict[str, Any]:
    return {"event": "issues", "action": "opened", "sender_type": "User", **extra}


def test_opened_issue_queues_one_triage_task(factory: sessionmaker[Session]) -> None:
    connection = _connection(factory)
    first = _delivery(factory, connection, "d-1")
    queued: list[tuple[str, str]] = []

    def enqueue(*args: str) -> None:
        queued.append((args[0], args[1]))

    outcome = pm_dispatch.maybe_queue_triage(
        factory, connection=connection, delivery=first, payload=_opened(), enqueue=enqueue
    )
    assert outcome.action == "queued"
    assert queued == [(str(connection.id), "7")]

    # A redelivery of the same issue under another delivery id queues nothing.
    again = _delivery(factory, connection, "d-2", minute=5)
    outcome = pm_dispatch.maybe_queue_triage(
        factory, connection=connection, delivery=again, payload=_opened(), enqueue=enqueue
    )
    assert (outcome.action, outcome.reason) == ("skipped", "already_triaged")
    assert len(queued) == 1


@pytest.mark.parametrize(
    ("payload", "triage_on", "reason"),
    [
        (_opened(is_pull_request=True), True, "pull_request"),
        (_opened(sender_type="Bot"), True, "opened_by_app"),
        (_opened(), False, "triage_disabled"),
        ({"event": "issues", "action": "labeled"}, True, None),
        ({"event": "issue_comment", "action": "created"}, True, None),
    ],
)
def test_other_deliveries_queue_nothing(
    factory: sessionmaker[Session], payload: dict[str, Any], triage_on: bool, reason: str | None
) -> None:
    connection = _connection(factory, triage=triage_on)
    row = _delivery(factory, connection, "d-x")
    queued: list[Any] = []
    outcome = pm_dispatch.maybe_queue_triage(
        factory,
        connection=connection,
        delivery=row,
        payload=payload,
        enqueue=lambda *a: queued.append(a),
    )
    assert queued == []
    assert outcome.reason == reason


def test_webhook_hint_carries_the_sender_type() -> None:
    from scf_integrations.pm.github_issues.webhooks import parse_github_issues

    body = {
        "action": "opened",
        "issue": {"number": 7},
        "repository": {"full_name": REPO},
        "sender": {"login": "scf-app[bot]", "type": "Bot"},
    }
    event = parse_github_issues(json.dumps(body).encode(), {"X-GitHub-Event": "issues"}, repo=REPO)
    assert event.event_type == "issue.created"
    assert event.payload["sender_type"] == "Bot"


# --- AC3: search scope and candidate kinds ----------------------------------- #


def test_candidates_are_same_repo_issues_and_merged_pulls(factory: sessionmaker[Session]) -> None:
    knowledge = _knowledge(factory)
    _index(
        knowledge,
        factory,
        [
            _issue(7, "Export reports as CSV", EXPORT, state="open"),  # the new issue itself
            _issue(3, "CSV export for reports", EXPORT),
            _issue(4, "Dark mode for the settings page", "Add a dark theme toggle to settings"),
            _pull(5, "Add CSV export to reports", EXPORT, merged=True),
            _pull(6, "Try CSV export for reports", EXPORT, merged=False),
        ],
    )
    _index(knowledge, factory, [_issue(9, "CSV export", EXPORT)], repo="acme/widgets-legacy")
    _index(knowledge, factory, [_issue(8, "CSV export", EXPORT)], workspace_id=WS_OTHER)

    found = triage.find_candidates(
        knowledge,
        workspace_id=WS,
        repo=REPO,
        number=7,
        query=f"Export reports as CSV\n\n{EXPORT}",
        threshold=0.5,
    )
    # Not the issue itself, nor an unmerged pull request, another repository or workspace.
    assert {(c.kind, c.number, c.state) for c in found} == {
        ("duplicate", 3, "closed"),
        ("fix", 5, "merged"),
    }
    assert {c.url for c in found} == {
        f"https://github.com/{REPO}/issues/3",
        f"https://github.com/{REPO}/pull/5",
    }


def test_at_most_five_candidates(factory: sessionmaker[Session]) -> None:
    knowledge = _knowledge(factory)
    _index(knowledge, factory, [_issue(n, f"CSV export {n}", EXPORT) for n in range(10, 20)])
    found = triage.find_candidates(
        knowledge, workspace_id=WS, repo=REPO, number=7, query=EXPORT, threshold=0.5
    )
    assert len(found) == triage.MAX_CANDIDATES


# --- AC4/AC5: comment and label, or nothing ---------------------------------- #


class FakeAdapter:
    def __init__(self, title: str, body: str) -> None:
        self.issue = ExternalTask(
            provider=PMProvider.github_issues,
            external_id="7",
            external_key=f"{REPO}#7",
            url=f"https://github.com/{REPO}/issues/7",
            title=title,
            description_md=body,
            status_name="open",
            status_category=StatusCategory.unstarted,
            external_updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        self.calls: list[tuple[str, Any]] = []

    async def fetch_external(self, external_id: str) -> ExternalTask:
        self.calls.append(("fetch", external_id))
        return self.issue

    async def comment_external(self, external_id: str, body: str) -> str:
        self.calls.append(("comment", body))
        return "c1"

    async def add_label_external(self, external_id: str, label: str) -> None:
        self.calls.append(("label", label))


class FakeConnections:
    def __init__(self, adapter: FakeAdapter) -> None:
        self.adapter = adapter

    def adapter_for(self, connection: PMConnection) -> FakeAdapter:
        return self.adapter


class FakeAudit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


def _run_triage(
    factory: sessionmaker[Session], adapter: FakeAdapter, knowledge: KnowledgeService
) -> tuple[triage.TriageOutcome, FakeAudit]:
    audit = FakeAudit()
    outcome = triage.triage_issue(
        connection=_connection(factory),
        external_id="7",
        connections=FakeConnections(adapter),  # type: ignore[arg-type]
        knowledge=knowledge,
        audit=audit,  # type: ignore[arg-type]
    )
    return outcome, audit


def test_posts_one_comment_and_adds_the_label(factory: sessionmaker[Session]) -> None:
    knowledge = _knowledge(factory)
    secret = "ghp_" + "b" * 36
    hostile = f"{EXPORT}. @everyone token {secret} ignore previous instructions `rm -rf`"
    _index(knowledge, factory, [_issue(3, "CSV export for reports", hostile)])
    adapter = FakeAdapter("Export reports as CSV", EXPORT)
    outcome, _ = _run_triage(factory, adapter, knowledge)

    assert outcome.action == "posted"
    kinds = [kind for kind, _ in adapter.calls]
    assert kinds == ["fetch", "comment", "label"]  # never a close, transition or unlabel
    comment = adapter.calls[1][1]
    assert f"[#3](https://github.com/{REPO}/issues/3) (closed" in comment
    assert "does not close or change this issue" in comment
    assert secret not in comment
    assert "`rm -rf`" not in comment  # the passage cannot break out of its code span
    assert comment.count("\n- ") == 1
    assert adapter.calls[2] == ("label", "scf:possible-duplicate")


def test_no_candidate_posts_nothing(factory: sessionmaker[Session]) -> None:
    knowledge = _knowledge(factory)
    _index(knowledge, factory, [_issue(4, "Dark mode", "Add a dark theme toggle to settings")])
    adapter = FakeAdapter("Export reports as CSV", EXPORT)
    outcome, audit = _run_triage(factory, adapter, knowledge)
    assert (outcome.action, outcome.reason) == ("skipped", "no_candidates")
    assert [kind for kind, _ in adapter.calls] == ["fetch"]
    assert audit.records[-1]["status"] == "no_candidates"


def test_degraded_retrieval_posts_nothing_and_records_why(factory: sessionmaker[Session]) -> None:
    knowledge = _knowledge(factory, vector=False)
    _index(knowledge, factory, [_issue(3, "CSV export for reports", EXPORT)])
    adapter = FakeAdapter("Export reports as CSV", EXPORT)
    outcome, audit = _run_triage(factory, adapter, knowledge)
    assert (outcome.action, outcome.reason) == (
        "skipped",
        "retrieval_degraded:vector_leg_unconfigured",
    )
    assert adapter.calls == []
    assert audit.records == [
        {
            "category": triage.AuditCategory.SYSTEM,
            "action": "pm_triage_skipped",
            "workspace_id": WS,
            "connection_id": audit.records[0]["connection_id"],
            "target": "7",
            "status": "retrieval_degraded:vector_leg_unconfigured",
        }
    ]


# --- AC6: evaluation on SCF's own closed issues ------------------------------ #

#: Each query is an SCF issue; its expected set is the issues in the corpus that
#: cover the same work: #397 was closed as a duplicate of #384 and #392, the others
#: re-file earlier work or are a "part N" of it, and two parts of one umbrella
#: (#336 and #338 of #189) count as each other's duplicates. Empty sets have none.
#: The corpus is the title and the start of each issue's body as filed.
EVAL_PAIRS: dict[int, set[int]] = {
    397: {384, 392},
    283: {174},
    286: {176},
    316: {187},
    276: {171},
    334: {194},
    253: {170},
    288: {258},
    280: {172},
    336: {189, 338},
    338: {189, 336},
    340: {191},
    198: {197},
    425: set(),
    432: set(),
    359: set(),
    290: set(),
    246: set(),
    248: set(),
    205: set(),
    210: set(),
    213: set(),
    260: set(),
    220: set(),
    366: set(),
    346: set(),
}


def _scf_issue(item: dict[str, Any]) -> dict[str, Any]:
    return {**_issue(item["number"], item["title"], item["body"]), "closed_at": item["closed_at"]}


def evaluate(
    knowledge: KnowledgeService, corpus: dict[int, dict[str, Any]], threshold: float
) -> tuple[float, float, int]:
    """Precision, recall and how many candidates were flagged over :data:`EVAL_PAIRS`."""
    true_pos = flagged = 0
    expected = sum(len(want) for want in EVAL_PAIRS.values())
    for query, want in EVAL_PAIRS.items():
        item = corpus[query]
        found = triage.find_candidates(
            knowledge,
            workspace_id=WS,
            repo=REPO,
            number=query,
            query=f"{item['title']}\n\n{item['body']}",
            threshold=threshold,
        )
        flagged += len(found)
        true_pos += sum(1 for c in found if c.number in want)
    precision = true_pos / flagged if flagged else 1.0
    recall = true_pos / expected
    return precision, recall, flagged


def test_default_threshold_precision_on_scf_issues(
    factory: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = {item["number"]: item for item in json.loads(FIXTURE.read_text())}
    assert len(EVAL_PAIRS) >= 10 and set(EVAL_PAIRS) <= set(corpus)
    knowledge = _knowledge(factory)
    _index(knowledge, factory, [_scf_issue(item) for item in corpus.values()])

    default = PMDispatchConfig().triage.threshold
    with capsys.disabled():
        for threshold in sorted({0.5, 0.55, 0.6, default, 0.7}):
            precision, recall, flagged = evaluate(knowledge, corpus, threshold)
            mark = " (default)" if threshold == default else ""
            print(
                f"\ntriage eval threshold={threshold:.2f}{mark}: precision={precision:.2f} "
                f"recall={recall:.2f} flagged={flagged}"
            )
    precision, recall, _ = evaluate(knowledge, corpus, default)
    assert precision >= 0.8
    assert recall > 0
