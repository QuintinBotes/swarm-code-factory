"""The inbox: everything in a workspace that waits on the caller (#389).

Items are read from where each waiting state is already recorded, never copied:

* ``approval``: the approval requests the caller can decide, exactly
  ``GET /approvals?mine=true&status=pending``;
* ``run_parked``: a workflow run whose station parked (``context["parked"]``);
* ``run_needs_input``: a workflow run at ``needs_human_input``, or held before its
  first agent run because no agent can run (#793), and an agent run outside any
  workflow that stopped for a person;
* ``run_failed``: a failed workflow run its task has not started again since, and a
  failed agent run outside any workflow;
* ``changes_requested``: a review that requested changes on a run's pull request,
  until a new commit is pushed, a new attempt starts or the pull request closes;
* ``factory_paused``: a pause in force over the workspace, and for a day after it ends
  ``factory_resumed`` (#610);
* ``deploy_gate``, ``spec_question``, ``spec_fact_changed``,
  ``spec_facts_unrecorded``, ``incident``, ``budget_over_cap`` and ``page``: see
  :mod:`scf_api.services.inbox_sources` (#617).

Each names its :class:`ExceptionReason`, which the inbox groups by (#625).

A caller gets only what they may act on: a run or a review takes the write permission,
which moves runs. An item with work waiting on it is ``blocking``; here that is all of
them but a failed run and a pause that has ended.

An item leaves on its own when its source resolves. A member's ``done`` or
``dismissed`` mark hides an item from that member only; a mark whose item is gone
is never read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission, can
from scf_api.deps import Principal
from scf_api.schemas.inbox import InboxItem, InboxKind
from scf_api.services.factory_pause import recent
from scf_api.services.run_hold import held_because
from scf_approval.models import ApprovalSummary, GateType
from scf_contracts.exception_reasons import (
    ExceptionReason,
    agent_run_reason,
    held_reason,
    reason_for,
    run_reasons,
)
from scf_db.models import AgentRun, ChangeOutcome, RunIntervention, Task, WorkflowRun
from scf_db.models.enums import RunStatus, WorkflowState
from scf_db.models.inbox import InboxItemState
from scf_obs.analytics.factory import FOREIGN_COMMIT, REVIEW_CHANGES_REQUESTED
from scf_workflow.temporal.ids import agent_run_id

__all__ = ["factory_items", "inbox_items", "run_items", "set_item_state", "sort_key"]

_EPOCH = datetime.min.replace(tzinfo=UTC)
_NOT_BUILDERS = ("reviewer", "verifier")
#: The gates that are more than an ordinary approval.
_GATE_REASONS = {
    GateType.AUTOMATION_ACTION: ExceptionReason.HELD_ACTION,
    GateType.DEPLOY: ExceptionReason.DEPLOY_APPROVAL,
}
#: How long a lifted factory pause stays in the inbox as news.
RESUMED_SHOWN_FOR = timedelta(days=1)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _run_reason(run: WorkflowRun) -> str:
    """Why the run stopped: the last transition's reason, else its event."""
    transitions = run.context.get("transitions") or []
    payload = (transitions[-1].get("payload") or {}) if transitions else {}
    return str(payload.get("reason") or run.context.get("last_event") or run.current_state)


def _exception(run: WorkflowRun) -> ExceptionReason:
    """The typed reason the run waits now."""
    if isinstance(parked := run.context.get("parked"), dict):
        return reason_for(parked.get("reason"))
    reasons = run_reasons(run.context, status=run.status.value)
    return reasons[-1] if reasons else ExceptionReason.NEEDS_HUMAN_INPUT


def run_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """Every run and review of a workspace that waits on someone."""
    return _run_items(session, workspace_id) + _review_items(session, workspace_id)


def _run_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    latest = dict(
        session.execute(
            select(WorkflowRun.task_id, func.max(WorkflowRun.created_at))
            .where(WorkflowRun.workspace_id == workspace_id)
            .group_by(WorkflowRun.task_id)
        ).all()
    )
    rows = session.execute(
        select(WorkflowRun, Task.title)
        .join(Task, Task.id == WorkflowRun.task_id)
        .where(
            WorkflowRun.workspace_id == workspace_id,
            WorkflowRun.status.notin_((RunStatus.SUCCEEDED, RunStatus.CANCELLED)),
        )
    ).all()
    # Where to act on a workflow run: its latest attempt's trace.
    traces: dict[uuid.UUID | None, uuid.UUID] = {}
    for workflow_run_id, trace_id in session.execute(
        select(AgentRun.workflow_run_id, AgentRun.id)
        .where(
            AgentRun.workflow_run_id.in_([run.id for run, _ in rows]),
            AgentRun.role.notin_(_NOT_BUILDERS),
        )
        .order_by(AgentRun.created_at)
    ):
        traces[workflow_run_id] = trace_id
    items: list[InboxItem] = []
    for run, title in rows:
        kind: InboxKind
        # Each new wait is a new item, so a mark on an earlier one does not hide it.
        step = len(run.context.get("transitions") or [])
        parked = run.context.get("parked")
        link = f"/runs/{traces[run.id]}" if run.id in traces else "/runs"
        exception = _exception(run)
        if run.status == RunStatus.FAILED:
            if run.created_at < latest[run.task_id]:
                continue  # its task started again
            kind, item_id, reason = "run_failed", f"run:{run.id}:{step}", _run_reason(run)
        elif isinstance(parked, dict):
            kind = "run_parked"
            item_id = f"run:{run.id}:{parked.get('state')}.{parked.get('visit')}"
            reason = str(parked.get("reason") or parked.get("state"))
        elif run.current_state == WorkflowState.NEEDS_HUMAN_INPUT.value:
            kind, item_id, reason = "run_needs_input", f"run:{run.id}:{step}", _run_reason(run)
        elif run.current_state == WorkflowState.TASK_READY.value and (
            held := held_because(run.context)
        ):
            kind, item_id, reason = "run_needs_input", f"run:{run.id}:{step}", held
            exception = held_reason(run.context)
            link = f"/runs/{traces.get(run.id, agent_run_id(run.id))}"
        else:
            continue
        since = run.completed_at if kind == "run_failed" else run.updated_at
        items.append(
            InboxItem(
                id=item_id,
                kind=kind,
                exception=exception,
                title=title,
                reason=reason,
                urgency="normal" if kind == "run_failed" else "blocking",
                waiting_since=_utc(since or run.updated_at),
                link=link,
            )
        )
    alone = session.execute(
        select(AgentRun, Task.title)
        .join(Task, Task.id == AgentRun.task_id)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.workflow_run_id.is_(None),
            AgentRun.status.in_((RunStatus.FAILED, RunStatus.ESCALATED)),
        )
    ).all()
    items += [
        InboxItem(
            id=f"agent_run:{run.id}",
            kind="run_failed" if run.status == RunStatus.FAILED else "run_needs_input",
            exception=agent_run_reason(run.output),
            title=title,
            reason=str((run.output or {}).get("error") or run.status.value),
            urgency="normal" if run.status == RunStatus.FAILED else "blocking",
            waiting_since=_utc(run.completed_at or run.updated_at),
            link=f"/runs/{run.id}",
        )
        for run, title in alone
    ]
    return items


def _review_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    rows = session.execute(
        select(RunIntervention, AgentRun, Task.title)
        .join(AgentRun, AgentRun.id == RunIntervention.agent_run_id)
        .join(Task, Task.id == AgentRun.task_id)
        .where(
            RunIntervention.workspace_id == workspace_id,
            RunIntervention.kind == REVIEW_CHANGES_REQUESTED,
        )
    ).all()
    if not rows:
        return []
    run_ids = {run.id for _, run, _ in rows}
    closed = set(
        session.scalars(
            select(ChangeOutcome.agent_run_id).where(ChangeOutcome.agent_run_id.in_(run_ids))
        )
    )
    pushes: dict[uuid.UUID, list[datetime]] = {}
    for run_id, at in session.execute(
        select(RunIntervention.agent_run_id, RunIntervention.occurred_at).where(
            RunIntervention.agent_run_id.in_(run_ids), RunIntervention.kind == FOREIGN_COMMIT
        )
    ):
        pushes.setdefault(run_id, []).append(_utc(at))
    attempts: dict[uuid.UUID | None, list[datetime]] = {}
    workflow_ids = {run.workflow_run_id for _, run, _ in rows if run.workflow_run_id}
    for workflow_run_id, at in session.execute(
        select(AgentRun.workflow_run_id, AgentRun.created_at).where(
            AgentRun.workflow_run_id.in_(workflow_ids), AgentRun.role.notin_(_NOT_BUILDERS)
        )
    ):
        attempts.setdefault(workflow_run_id, []).append(_utc(at))
    items: list[InboxItem] = []
    for review, run, title in rows:
        at = _utc(review.occurred_at)
        later = [*pushes.get(run.id, []), *attempts.get(run.workflow_run_id, [])]
        if run.id in closed or any(t > at for t in later):
            continue  # a new commit or attempt answered it, or the pull request closed
        items.append(
            InboxItem(
                id=f"review:{review.id}",
                kind="changes_requested",
                exception=ExceptionReason.CHANGES_REQUESTED,
                title=title,
                reason=f"changes requested ({review.source_key})",
                urgency="blocking",
                waiting_since=at,
                link=f"/runs/{run.id}",
            )
        )
    return items


def factory_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """A pause over the workspace, and one lifted in the last day; neither pages."""
    items: list[InboxItem] = []
    for row, covers in recent(session, workspace_id, since=datetime.now(UTC) - RESUMED_SHOWN_FOR):
        resumed = row.resumed_at is not None
        items.append(
            InboxItem(
                id=f"factory:{row.id}:{'resumed' if resumed else 'paused'}",
                kind="factory_resumed" if resumed else "factory_paused",
                exception=ExceptionReason.FACTORY_PAUSED,
                title=f"The factory is {'running again' if resumed else 'paused'} for {covers}",
                reason=(row.resume_reason or f"resumed by {row.resumed_by}")
                if resumed
                else row.reason,
                urgency="normal" if resumed else "blocking",
                waiting_since=_utc(row.resumed_at or row.paused_at),
                link="/runs",
            )
        )
    return items


def sort_key(item: InboxItem) -> tuple[bool, datetime, str]:
    return item.urgency != "blocking", item.waiting_since, item.id


def inbox_items(
    session: Session,
    *,
    principal: Principal,
    approvals: Iterable[ApprovalSummary],
    sources: Iterable[InboxItem],
) -> list[InboxItem]:
    """Every item waiting on the caller, with their mark: the blocking, then the oldest."""
    workspace_id, user_id = principal.workspace_id, principal.user_id
    items = [
        InboxItem(
            id=f"approval:{a.id}",
            kind="approval",
            exception=_GATE_REASONS.get(a.gate_type, ExceptionReason.APPROVAL),
            title=a.title,
            reason=f"{a.gate_type.value} approval",
            urgency="blocking",
            waiting_since=_utc(a.requested_at),
            link=f"/approvals?id={a.id}",
        )
        for a in approvals
    ]
    items += sources
    if can(principal.role, Permission.WRITE):
        items += run_items(session, workspace_id)
    items += factory_items(session, workspace_id)
    states: dict[str, Any] = dict(
        session.execute(
            select(InboxItemState.item_id, InboxItemState.state).where(
                InboxItemState.workspace_id == workspace_id, InboxItemState.user_id == user_id
            )
        ).all()
    )
    return sorted(
        (item.model_copy(update={"state": states.get(item.id, "open")}) for item in items),
        key=sort_key,
    )


def set_item_state(
    session: Session, *, workspace_id: uuid.UUID, user_id: uuid.UUID, item_id: str, state: str
) -> None:
    """Mark ``item_id`` for ``user_id`` only; ``open`` takes a mark back. Commits."""
    row = session.scalar(
        select(InboxItemState).where(
            InboxItemState.workspace_id == workspace_id,
            InboxItemState.user_id == user_id,
            InboxItemState.item_id == item_id,
        )
    )
    if row is None:
        session.add(
            InboxItemState(workspace_id=workspace_id, user_id=user_id, item_id=item_id, state=state)
        )
    else:
        row.state = state
    session.commit()
