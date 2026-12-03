"""Repository lessons proposed from runs that learned them the hard way (#400)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.run_lessons as rl
from scf_api.services.world_service import make_world_service
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, TokenUsage
from scf_contracts.run_context import CHECKS_KEY, HELD_OUT_CHECK, REVIEWS_KEY
from scf_db.base import Base
from scf_db.models import AgentRun, CostEvent, Project, RunIntervention, Task, Workspace
from scf_db.models.enums import RunStatus
from scf_db.models.runs import WorkflowRun
from scf_world import Layer, ProposalStatus, SourceKind, StatementInput

WS = uuid.UUID("00000000-0000-0000-0000-0000000040a1")
REPO = "acme/api"
SECRET = "ghp_" + "a" * 36
LESSON = "Run `uv run pytest -q apps/worker` from the repository root; the tests need its conftest."


class ScriptedClient:
    """A canned model (ADR-0007 allows it only in tests)."""

    def __init__(self, *replies: str | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else '{"lessons": []}'
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(content=reply, usage=TokenUsage(input_tokens=120, output_tokens=30))

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        yield ModelStreamEvent(type="text", text=self.complete(request).content)


def _reply(*lessons: str, evidence: str = "check pytest exited 4") -> str:
    return json.dumps({"lessons": [{"text": t, "evidence": evidence} for t in lessons]})


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws", settings={"run_lessons": {"enabled": True}}))
        s.commit()
    yield sf
    engine.dispose()


def _failed_attempt(output: str = "ModuleNotFoundError: conftest") -> dict[str, Any]:
    return {
        "attempt": 1,
        "checks": [
            {"id": "pytest", "exit_code": 4, "passed": False, "output_tail": output},
            {"id": "lint", "exit_code": 0, "passed": True, "output_tail": "ok"},
            {"id": HELD_OUT_CHECK, "exit_code": 1, "passed": False, "output_tail": "SECRET-S"},
        ],
    }


def _run(
    factory: sessionmaker[Session],
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    state: str = "closed",
    context: dict[str, Any] | None = None,
    changes_requested: int = 0,
) -> uuid.UUID:
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key=uuid.uuid4().hex[:8].upper())
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key=f"T-{uuid.uuid4().hex[:6]}",
            title="Add CSV export",
            description="Export reports as CSV.",
            repo_targets=[{"repo": REPO}],
        )
        s.add(task)
        s.flush()
        row = WorkflowRun(
            workspace_id=WS,
            task_id=task.id,
            engine_backend="temporal",
            current_state=state,
            status=status,
            context=context or {},
        )
        s.add(row)
        s.flush()
        agent = AgentRun(workspace_id=WS, workflow_run_id=row.id, task_id=task.id)
        s.add(agent)
        s.flush()
        for n in range(changes_requested):
            s.add(
                RunIntervention(
                    workspace_id=WS,
                    agent_run_id=agent.id,
                    kind="review_changes_requested",
                    source_key=f"review:{n}",
                    occurred_at=datetime.now(UTC),
                )
            )
        s.commit()
        return row.id


def _client(client: ScriptedClient) -> tuple[ScriptedClient, str, str]:
    return client, "claude-haiku-5-5", "anthropic"


def _proposals(factory: sessionmaker[Session]) -> list[Any]:
    with factory() as s:
        return make_world_service(s).list_proposals(WS)


def _lessons_record(factory: sessionmaker[Session], run_id: uuid.UUID) -> dict[str, Any]:
    with factory() as s:
        row = s.get(WorkflowRun, run_id)
        assert row is not None
        return row.context.get(rl.LESSONS_KEY) or {}


# --- AC1/AC2: opt-in, and only qualifying runs call the model ---------------- #


def test_disabled_by_default_makes_no_call(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        ws = s.get(Workspace, WS)
        assert ws is not None
        ws.settings = {}
        s.commit()
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    client = ScriptedClient(_reply(LESSON))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "disabled"
    assert client.requests == [] and _proposals(factory) == []
    assert rl.lessons_enabled({}) is False
    assert rl.lessons_enabled({"run_lessons": {"enabled": "maybe"}}) is False


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"context": {CHECKS_KEY: [_failed_attempt()]}}, "failed check attempt"),
        ({"changes_requested": 1}, "review_changes_requested"),
        ({"status": RunStatus.ESCALATED, "state": "needs_human_input"}, "parked"),
        ({"status": RunStatus.FAILED, "state": "failed"}, "failed"),
    ],
)
def test_qualifying_runs_make_one_call(
    factory: sessionmaker[Session], kwargs: dict[str, Any], reason: str
) -> None:
    run_id = _run(factory, **kwargs)
    client = ScriptedClient(_reply(LESSON))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed", reason
    assert len(client.requests) == 1


def test_clean_or_unfinished_runs_make_no_call(factory: sessionmaker[Session]) -> None:
    clean = _run(factory)  # closed, every check passed, no review sent it back
    running = _run(
        factory,
        status=RunStatus.RUNNING,
        state="verifying",
        context={CHECKS_KEY: [_failed_attempt()]},
    )
    client = ScriptedClient(_reply(LESSON))
    assert rl.capture_run_lessons(factory, clean, client=_client(client)) == "not_qualifying"
    assert rl.capture_run_lessons(factory, running, client=_client(client)) == "not_applicable"
    assert client.requests == []


# --- AC3: one structured call, proposals filed as memory -------------------- #


def test_lessons_become_memory_proposals(factory: sessionmaker[Session]) -> None:
    long_tail = "E" * 5_000
    run_id = _run(
        factory,
        status=RunStatus.FAILED,
        state="failed",
        context={
            CHECKS_KEY: [_failed_attempt(long_tail)],
            REVIEWS_KEY: [
                {
                    "attempt": 1,
                    "verdict": "request_changes",
                    "findings": [
                        {"file": "a.py", "line": 3, "severity": "blocking", "statement": "No test"}
                    ],
                }
            ],
        },
    )
    client = ScriptedClient(_reply(LESSON, "The run failed because the checks failed."))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed"

    (request,) = client.requests
    prompt = request.messages[0].content
    assert "untrusted" in (request.system or "")
    assert "# Run record" in prompt and "Add CSV export" in prompt
    assert "check pytest exited 4" in prompt and "a.py:3 [blocking] No test" in prompt
    assert "SECRET-S" not in prompt  # never the held-out scenarios (#286)
    assert long_tail not in prompt and "[truncated]" in prompt

    (proposal,) = _proposals(factory)  # the lesson about the run was dropped
    statement = proposal.payload["statement"]
    assert statement["layer"] == Layer.MEMORY.value
    assert statement["value"] == LESSON
    assert statement["confidence"] < 1
    assert proposal.proposer_kind is SourceKind.AGENT
    assert str(run_id) in proposal.rationale and "check pytest exited 4" in proposal.rationale
    assert proposal.payload["evidence_refs"] == [f"workflow_run:{run_id}"]
    assert _lessons_record(factory, run_id)["proposals"] == [str(proposal.id)]


def test_zero_lessons_files_nothing(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    client = ScriptedClient('```json\n{"lessons": []}\n```')
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed"
    assert _proposals(factory) == []


def test_at_most_three_lessons(factory: sessionmaker[Session]) -> None:
    lessons = [f"Lesson number {n}: run make lint before committing anything." for n in range(5)]
    assert len(rl.parse_lessons(_reply(*lessons))) == rl.MAX_LESSONS
    with pytest.raises(ValueError, match="unparseable"):
        rl.parse_lessons("I think you should run the tests.")


# --- AC4: a known lesson is not filed again --------------------------------- #


def test_known_lessons_are_not_filed_again(factory: sessionmaker[Session]) -> None:
    fact_text = "Migrations live under packages/db/migrations/versions."
    with factory() as s:
        world = make_world_service(s)
        world.assert_input(
            WS,
            StatementInput(phrase="lesson", subject_name=REPO, value=fact_text, layer=Layer.MEMORY),
            source_kind=SourceKind.PERSON,
            actor="person",
        )
        existing = world.create_proposal(
            WS,
            StatementInput(phrase="lesson", subject_name=REPO, value=LESSON, layer=Layer.MEMORY),
            proposer_kind=SourceKind.AGENT,
            proposer="earlier",
        )
        s.commit()
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    shouted = "  " + LESSON.upper().replace(" ", "   ") + " "
    client = ScriptedClient(_reply(shouted, fact_text.lower()))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed"

    proposals = _proposals(factory)
    assert [p.id for p in proposals] == [existing.id]
    assert proposals[0].payload["evidence_refs"] == [f"workflow_run:{run_id}"]
    assert proposals[0].status is ProposalStatus.PROPOSED
    assert _lessons_record(factory, run_id)["repeated"] == [str(existing.id)]


# --- AC5: repository scope, redaction, cost on the run ---------------------- #


def test_lessons_are_scoped_redacted_and_costed(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    client = ScriptedClient(_reply(f"Export GITHUB_TOKEN={SECRET} before running the e2e suite."))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed"

    (proposal,) = _proposals(factory)
    statement = proposal.payload["statement"]
    assert statement["subject_name"] == REPO
    assert statement["qualifiers"] == {"repository": REPO}
    assert SECRET not in json.dumps(proposal.payload) and SECRET not in proposal.rationale
    with factory() as s:
        (event,) = s.scalars(select(CostEvent)).all()
    assert event.workflow_run_id == run_id
    assert (event.prompt_tokens, event.completion_tokens) == (120, 30)
    assert event.phase == "run_lessons"


# --- AC6: once per run, after the write-back, never changes the outcome ----- #


def test_runs_at_most_once(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    client = ScriptedClient(_reply(LESSON), _reply("A different lesson about running make check."))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "proposed"
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "already_recorded"
    assert len(client.requests) == 1 and len(_proposals(factory)) == 1


def test_failure_never_changes_the_run(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory, status=RunStatus.FAILED, state="failed")
    client = ScriptedClient(RuntimeError("provider down"))
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "failed"
    with factory() as s:
        row = s.get(WorkflowRun, run_id)
        assert row is not None
        assert (row.status, row.current_state) == (RunStatus.FAILED, "failed")
        assert row.context[rl.LESSONS_KEY]["status"] == "failed"
    # Claimed: a redelivered task does not try again.
    assert rl.capture_run_lessons(factory, run_id, client=_client(client)) == "already_recorded"


def test_queue_only_for_runs_that_ended_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(rl.celery_app, "send_task", lambda name, args: sent.append((name, args)))
    run_id = uuid.uuid4()
    rl.queue_run_lessons("running", "verifying", run_id)
    rl.queue_run_lessons("escalated", "needs_human_input", run_id)
    rl.queue_run_lessons("succeeded", "closed", run_id)
    assert sent == [(rl.RUN_LESSONS_TASK, [str(run_id)])] * 2

    def _broken(*_a: object, **_k: object) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(rl.celery_app, "send_task", _broken)
    rl.queue_run_lessons("failed", "failed", run_id)  # logged, not raised


def test_store_queues_lessons_after_the_writeback(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    import scf_worker.temporal_main as tm

    calls: list[str] = []
    monkeypatch.setattr(tm, "post_workflow_writeback", lambda *_a, **_k: calls.append("writeback"))
    monkeypatch.setattr(tm, "queue_run_lessons", lambda *a: calls.append(f"lessons:{a[0]}:{a[1]}"))
    run_id = _run(factory, status=RunStatus.RUNNING, state="verifying")
    store = tm.SessionPerCallStore(factory)
    run = store.get(run_id)
    run.current_state = "failed"
    store.update(run)
    assert calls == ["writeback", "lessons:running:failed"]
    assert rl.RUN_LESSONS_TASK in rl.celery_app.tasks
