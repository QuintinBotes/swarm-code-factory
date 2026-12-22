"""Exceptions per 100 runs, by reason and repository (#625).

An exception is one time a run stopped for a person, as
:func:`scf_contracts.exception_reasons.run_reasons` reads it: the gates a run always
passes through, such as its spec's approval, are not exceptions. The formula is the
eighth in ``docs/metrics/factory-metrics.md``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from scf_contracts.exception_reasons import ExceptionReason, agent_run_reason, run_reasons

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = ["RepositoryExceptions", "repository_exceptions"]


class RepositoryExceptions(BaseModel):
    #: ``None`` for the runs that name no repository.
    repository: str | None
    runs: int
    exceptions: int
    per_100_runs: float
    #: The same rate for each reason that occurred.
    by_reason: dict[ExceptionReason, float]


def _repository(targets: Any) -> str | None:
    """The primary of a task's ``repo_targets``, else its first."""
    targets = [t for t in targets or [] if isinstance(t, dict)]
    named: dict[str, Any] = next(
        (t for t in targets if t.get("role") == "primary"), targets[0] if targets else {}
    )
    return named.get("repo")


def repository_exceptions(
    session: Session,
    workspace_id: UUID,
    *,
    since: datetime,
    until: datetime,
    repository: str | None = None,
    source: str | None = None,
) -> list[RepositoryExceptions]:
    """The workspace's runs started in ``[since, until)``, by repository name."""
    from sqlalchemy import select

    from scf_db.models import AgentRun, RunStatus, SubAgentRun, Task, WorkflowRun

    found: list[tuple[str | None, str, list[ExceptionReason]]] = []
    for run, targets in session.execute(
        select(WorkflowRun, Task.repo_targets)
        .join(Task, Task.id == WorkflowRun.task_id)
        .where(
            WorkflowRun.workspace_id == workspace_id,
            WorkflowRun.created_at >= since,
            WorkflowRun.created_at < until,
        )
    ):
        tracked = (run.context.get("trigger") or {}).get("tracker")
        found.append(
            (
                _repository(targets),
                "tracker" if tracked else "api",
                run_reasons(run.context, status=run.status.value),
            )
        )
    children = select(SubAgentRun.agent_run_id).where(
        SubAgentRun.workspace_id == workspace_id, SubAgentRun.agent_run_id.is_not(None)
    )
    for agent_run in session.scalars(
        select(AgentRun).where(
            AgentRun.workspace_id == workspace_id,
            # One inside a workflow run is that run's, counted above.
            AgentRun.workflow_run_id.is_(None),
            AgentRun.role == "primary",
            AgentRun.id.not_in(children),
            AgentRun.created_at >= since,
            AgentRun.created_at < until,
        )
    ):
        inputs = agent_run.inputs or {}
        context = inputs.get("context") or {}
        stopped = agent_run.status in (RunStatus.FAILED, RunStatus.ESCALATED)
        found.append(
            (
                context.get("repo_full_name") or _repository(inputs.get("repo_targets")),
                "tracker" if context.get("source") else "api",
                [agent_run_reason(agent_run.output)] if stopped else [],
            )
        )

    runs: Counter[str | None] = Counter()
    reasons: dict[str | None, Counter[ExceptionReason]] = defaultdict(Counter)
    for name, started, stops in found:
        if source not in (None, started):
            continue
        if repository is not None and (name or "").casefold() != repository.casefold():
            continue
        runs[name] += 1
        reasons[name].update(stops)
    return [
        RepositoryExceptions(
            repository=name,
            runs=n,
            exceptions=reasons[name].total(),
            per_100_runs=100 * reasons[name].total() / n,
            by_reason={reason: 100 * k / n for reason, k in sorted(reasons[name].items())},
        )
        for name, n in sorted(runs.items(), key=lambda item: item[0] or "")
    ]
