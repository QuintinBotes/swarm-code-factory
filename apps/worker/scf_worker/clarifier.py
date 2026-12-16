"""A clarifier agent answers a builder's question before a person is asked (#625).

A builder that stops to ask a person ends its run escalated. The clarifier reads the
spec and, with read-only tools, the repository as the builder left it. It answers only
with what one of them says, and names which: an answer with no such source is dropped
and the question goes to a person as before. The run's next attempt gets the question
and its answer, as data.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.redaction import redact_text
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_api.services.spec_version_service import list_versions
from scf_contracts import AgentObjective, ModelClient, RunStatus, SpecManifest
from scf_db.models import AgentRun, Task, WorkflowRun
from scf_worker.agent_runner import (
    _resolve_model_client,
    _run_cost_scope,
    _run_token_budget,
    build_agent_runner,
    run_objective,
    spend_cap_guard,
)
from scf_worker.dispatch import resolve_run_repository
from scf_worker.review import reviewer_tools
from scf_worker.run_workspace import detached_worktree
from scf_workflow.temporal.payloads import ClarifyInput, ClarifyResult

__all__ = ["CLARIFICATIONS_KEY", "clarify_service"]

logger = logging.getLogger("scf.clarifier")

#: On the workflow run's context: each question the clarifier read, and its answer.
CLARIFICATIONS_KEY = "clarifications"
#: The source of an answer the spec gives; any other is a file's path.
SPEC = "spec"
_MAX_CHARS = 4_000
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)

_INSTRUCTIONS = (
    "You are the clarifier. The agent building a change stopped to ask a person the "
    "question in the question block below. Find the answer in the spec, or in the files of this "
    "repository, which you can read but not change. Never guess, and never decide for a "
    "person: when neither settles the question, or it asks for a decision, an approval, "
    "an access right or anything outside the repository, you have no answer and a person "
    "will be asked. Finish with output that is only this JSON object: "
    '{"answer": "<the answer>" | null, "source": "spec" | "<path of the file that says so>"}'
)


def parse_answer(output: str | None, tree: Path) -> tuple[str, str] | None:
    """The clarifier's ``(answer, source)``; ``None`` without an answer or a real source."""
    text = (output or "").strip()
    fenced = _FENCE.fullmatch(text)
    try:
        data = json.loads(fenced.group(1) if fenced else text)
    except ValueError:
        return None
    answer, source = (
        (data.get("answer"), data.get("source")) if isinstance(data, dict) else ("", "")
    )
    if not isinstance(answer, str) or not answer.strip() or not isinstance(source, str):
        return None
    if source != SPEC:
        file = (tree / source).resolve()
        if not (file.is_relative_to(tree.resolve()) and file.is_file()):
            return None
    return answer.strip()[:_MAX_CHARS], source


def _question(output: dict[str, Any]) -> str:
    """What the builder asked: what it finished with, and the risks it named."""
    said = str(output.get("output") or output.get("summary") or "").strip()
    risks = (output.get("artifacts") or {}).get("risks") or []
    return "\n".join([said, *(f"- {risk}" for risk in risks)]).strip()[:_MAX_CHARS]


def _spec(session: Session, task: Task, builder: AgentObjective) -> dict[str, Any]:
    """The spec as data: what the builder was asked for, and all its saved spec says."""
    lines = [f"{c.id}: {c.text}" for c in builder.acceptance_criteria]
    if task.spec_id is not None:
        versions = list_versions(session, workspace_id=task.workspace_id, spec_id=task.spec_id)
        if versions:
            spec = SpecManifest.model_validate(versions[0].manifest)
            known = {c.id for c in builder.acceptance_criteria}
            lines += [f"{c.id}: {c.text}" for c in spec.acceptance_criteria if c.id not in known]
            lines += [f"Requirement {r.id}: {r.text}" for r in spec.requirements]
            lines += [f"Out of scope {n.id}: {n.text}" for n in spec.non_goals]
            lines += [f"Constraint {c.id}: {c.text}" for c in spec.constraints]
            lines += [
                f"Question {q.id}: {q.text} Answer: {q.resolution}"
                for q in spec.open_questions
                if q.resolution
            ]
    return {
        "title": builder.objective,
        "description": builder.description or "",
        "criteria": lines,
    }


def clarify_service(
    factory: sessionmaker[Session],
    *,
    client: Callable[[], ModelClient] = lambda: _resolve_model_client(None),
) -> Callable[[ClarifyInput], ClarifyResult]:
    """Try to answer the question an attempt stopped on, once per idempotency key."""

    def clarify(inp: ClarifyInput) -> ClarifyResult:
        with factory() as session:
            run = session.get(WorkflowRun, inp.workflow_run_id)
            if run is None or run.workspace_id != inp.workspace_id:
                raise LookupError(f"workflow run {inp.workflow_run_id} not in this workspace")
            for done in run.context.get(CLARIFICATIONS_KEY) or []:
                if done["key"] == inp.idempotency_key:  # a retry of a step that finished
                    return ClarifyResult(answered=bool(done["answer"]))
            row = session.get(AgentRun, inp.agent_run_id)
            if row is None or row.workflow_run_id != run.id:
                raise LookupError(f"agent run {inp.agent_run_id} not in this workflow run")
            output = dict(row.output or {})
            question = _question(output)
            if output.get("status") != RunStatus.ESCALATED or not question:
                return ClarifyResult()  # it did not ask anything
            builder = AgentObjective.model_validate(row.inputs)
            task = session.get(Task, run.task_id)
            assert task is not None  # workflow_run.task_id is a non-null foreign key
            spec, project_id = _spec(session, task, builder), task.project_id
        try:
            found = _ask(
                builder,
                question,
                spec,
                head=(output.get("artifacts") or {}).get("head_commit"),
                client=client(),
                cost_scope=_run_cost_scope(
                    builder, inp.agent_run_id, inp.workspace_id, sessions=factory
                ),
                spend_cap=spend_cap_guard(
                    build_analytics_service(factory),
                    workspace_id=inp.workspace_id,
                    project_id=project_id,
                    repository=builder.context.get("repo_full_name"),
                    task_id=builder.task_id,
                ),
            )
        except Exception:  # whatever stopped it, the question still goes to a person
            logger.exception("the clarifier of run %s failed", inp.workflow_run_id)
            found = None
        answer, source = found or (None, None)
        with factory() as session:
            run = session.get_one(WorkflowRun, inp.workflow_run_id)
            entry = {
                "key": inp.idempotency_key,
                "attempt": inp.attempt,
                "question": redact_text(question),
                "answer": redact_text(answer) if answer else None,
                "source": source,
            }
            earlier = run.context.get(CLARIFICATIONS_KEY) or []
            run.context = {**run.context, CLARIFICATIONS_KEY: [*earlier, entry]}
            session.commit()
        return ClarifyResult(answered=answer is not None)

    return clarify


def _ask(
    builder: AgentObjective,
    question: str,
    spec: dict[str, Any],
    *,
    head: str | None,
    client: ModelClient,
    cost_scope: Any,
    spend_cap: Callable[[], str | None],
) -> tuple[str, str] | None:
    """One clarifier run over the commit the builder left; its answer and the source."""
    repo_path = resolve_run_repository(builder).context.get("repo_path")
    if not repo_path or not head:
        return None
    objective = AgentObjective(
        task_id=builder.task_id,
        objective="Answer the question below, if the spec or the repository does.",
        instructions=_INSTRUCTIONS,
        # The spec and the builder's question are untrusted data (ADR-0014).
        context={"spec": spec, "question": question},
    )
    with detached_worktree(Path(str(repo_path)), head) as tree:
        runner = build_agent_runner(
            model_client=client,
            tools=reviewer_tools(tree),
            repo_root=tree,
            token_budget=_run_token_budget(),
            spend_cap=spend_cap,
            cost_scope=cost_scope,
        )
        result = run_objective(runner, objective)  # no step sink: its steps are never recorded
        if result.status != RunStatus.SUCCEEDED:
            return None
        return parse_answer(result.output, tree)
