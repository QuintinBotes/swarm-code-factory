"""The clarifier answers a builder's question from the spec or the repository (#625)."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.temporal_services as temporal_services_module
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_contracts import AgentObjective, AgentRunResult
from scf_db.base import Base
from scf_db.models import AgentRun, Project, RepositoryConnection, Task, WorkflowRun, Workspace
from scf_db.models.enums import RunStatus
from scf_worker.clarifier import CLARIFICATIONS_KEY, clarify_service, parse_answer
from scf_worker.temporal_services import agent_run_service
from scf_workflow.temporal.payloads import ClarifyInput, RunAgentInput

WS = uuid.UUID("00000000-0000-0000-0000-000000000625")
REPO = "acme/app"
QUESTION = "Which currency does a refund settle in?"


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The commit of a local mirror of the repository."""
    root = tmp_path / "mirrors"
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(root))
    for name in ("SCF_MODEL_PROVIDER", "SCF_GITHUB_APP_ID", "SCF_GITHUB_INSTALLATION_ID"):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"
    (work / "docs").mkdir(parents=True)
    (work / "docs/money.md").write_text("Refunds settle in EUR.\n")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    path = root / str(WS) / "acme" / "app"
    path.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(path))
    return _git(work, "rev-parse", "HEAD")


def _seed(
    factory: sessionmaker[Session], head: str, *, status: RunStatus = RunStatus.ESCALATED
) -> ClarifyInput:
    """A run whose first attempt stopped with ``QUESTION``."""
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        s.add(RepositoryConnection(workspace_id=WS, repo_id=REPO, name=REPO))
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-625",
            title="Refunds",
            acceptance_criteria=[{"id": "AC-1", "text": "A refund settles at once"}],
            repo_targets=[{"repo": REPO, "base_branch": "main", "branch_prefix": "scf"}],
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.flush()
        builder = AgentRun(
            workspace_id=WS,
            workflow_run_id=run.id,
            task_id=task.id,
            status=status,
            inputs=AgentObjective(
                objective="Refunds",
                task_id=task.id,
                acceptance_criteria=task.acceptance_criteria,
                context={"repo_full_name": REPO, "workspace_id": str(WS)},
            ).model_dump(mode="json"),
            output={"status": status.value, "output": QUESTION, "artifacts": {"head_commit": head}},
        )
        s.add(builder)
        s.commit()
        return ClarifyInput(
            workflow_run_id=run.id,
            workspace_id=WS,
            agent_run_id=builder.id,
            attempt=0,
            idempotency_key="c-0",
        )


class Clarifier:
    """A model that finishes with ``reply``, and keeps what it was sent."""

    def __init__(self, reply: Any) -> None:
        self.reply, self.clients = reply, list[ScriptedModelClient]()

    def __call__(self) -> ScriptedModelClient:
        reply = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        self.clients.append(ScriptedModelClient([finish_response(reply, confidence=0.9)]))
        return self.clients[-1]


def _entries(factory: sessionmaker[Session], inp: ClarifyInput) -> list[dict[str, Any]]:
    with factory() as s:
        return list(s.get_one(WorkflowRun, inp.workflow_run_id).context.get(CLARIFICATIONS_KEY, []))


@pytest.mark.parametrize("source", ["spec", "docs/money.md"])
def test_an_answer_the_spec_or_the_repository_gives_is_kept(
    factory: sessionmaker[Session], head: str, source: str
) -> None:
    inp = _seed(factory, head)
    model = Clarifier({"answer": "EUR", "source": source})
    clarify = clarify_service(factory, client=model)

    assert clarify(inp).answered is True
    assert clarify(inp).answered is True, "a repeated step reports what the first recorded"

    assert len(model.clients) == 1
    [request] = model.clients[0].requests
    assert request.system is not None
    assert QUESTION in request.system and "AC-1: A refund settles at once" in request.system
    tools = {t["name"] for t in request.tools}
    assert "finish" in tools and not tools & {"write_file", "edit_file", "run_command", "commit"}
    [entry] = _entries(factory, inp)
    assert (entry["question"], entry["answer"], entry["source"]) == (QUESTION, "EUR", source)


@pytest.mark.parametrize(
    "reply",
    [
        {"answer": None, "source": "spec"},
        {"answer": "EUR", "source": "docs/no-such-file.md"},
        "Probably EUR.",
    ],
)
def test_without_an_answer_and_a_source_a_person_is_asked(
    factory: sessionmaker[Session], head: str, reply: Any
) -> None:
    inp = _seed(factory, head)

    assert clarify_service(factory, client=Clarifier(reply))(inp).answered is False

    [entry] = _entries(factory, inp)
    assert (entry["answer"], entry["source"]) == (None, None)


def test_a_clarifier_that_fails_leaves_the_question_to_a_person(
    factory: sessionmaker[Session], head: str
) -> None:
    def no_model() -> ScriptedModelClient:
        raise RuntimeError("no model")

    inp = _seed(factory, head)
    assert clarify_service(factory, client=no_model)(inp).answered is False


def test_a_run_that_did_not_ask_calls_no_model(factory: sessionmaker[Session], head: str) -> None:
    inp = _seed(factory, head, status=RunStatus.FAILED)
    model = Clarifier({"answer": "EUR", "source": "spec"})

    assert clarify_service(factory, client=model)(inp).answered is False
    assert model.clients == [] and _entries(factory, inp) == []


def test_another_workspaces_run_is_refused(factory: sessionmaker[Session], head: str) -> None:
    inp = _seed(factory, head)
    inp.workspace_id = uuid.uuid4()
    with pytest.raises(LookupError):
        clarify_service(factory, client=Clarifier("{}"))(inp)


def test_the_next_attempt_gets_the_answer(
    factory: sessionmaker[Session], head: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    inp = _seed(factory, head)
    clarify_service(factory, client=Clarifier({"answer": "EUR", "source": "spec"}))(inp)
    seen: list[AgentObjective] = []

    def run(objective: AgentObjective, **_: Any) -> tuple[AgentRunResult, None]:
        seen.append(objective)
        return AgentRunResult(status=RunStatus.SUCCEEDED.value), None

    monkeypatch.setattr(temporal_services_module, "run_agent_objective", run)
    with factory() as s:
        task_id = s.get_one(WorkflowRun, inp.workflow_run_id).task_id
    agent_run_service(factory)(
        RunAgentInput(
            workflow_run_id=inp.workflow_run_id,
            task_id=task_id,
            workspace_id=WS,
            attempt=1,
            idempotency_key="k-1",
        )
    )

    [objective] = seen
    assert objective.context[CLARIFICATIONS_KEY] == [
        {"question": QUESTION, "answer": "EUR", "source": "spec"}
    ]


def test_a_source_outside_the_checkout_is_no_source(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tmp_path / "outside.md").write_text("x")
    for source in ("../outside.md", str(tmp_path / "outside.md"), "", "."):
        assert parse_answer(json.dumps({"answer": "x", "source": source}), tree) is None
