"""The incident service (F17), over the incident tables (#613).

Drives the incident FSM (``scf_workflow.incident``), stores the incident, its timeline,
remediation plans and postmortem, and enforces the structural safety properties:

* every remediation proposal is validated against the ``incident-response``
  blast-radius posture (``assert_runbook_within_policy``), and
* moving to ``executing_runbook`` re-checks the approved plan at execution time
  (defense in depth) — a stale approval can never execute an over-blast step.

A service serves one workspace: every row it reads or writes is that workspace's. A
change to an incident holds the incident's row lock, and a new incident the workspace's,
so replicas change one incident in turn and open one incident per alert.
"""

from __future__ import annotations

import builtins
import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from scf_api.services.repairs import attach_incident
from scf_board.incidents import (
    TemplatePostmortemComposer,
    assert_runbook_within_policy,
    content_hash,
    create_action_item_tasks,
    derive_dedup_key,
    render_postmortem_md,
    runbook_max_blast_radius,
)
from scf_board.incidents.actions import TaskCreator
from scf_board.incidents.errors import BlastRadiusExceeded, IncidentNotFound
from scf_board.sql_service import next_key
from scf_contracts import TaskDTO
from scf_contracts.enums import IncidentSeverity, IncidentState
from scf_contracts.incident import (
    IncidentAlert,
    IncidentEventDTO,
    IncidentSnapshot,
    Runbook,
    RunbookStep,
)
from scf_contracts.incident import Postmortem as PostmortemDocument
from scf_db.base import in_workspace
from scf_db.models import Incident, IncidentEvent, Postmortem, RemediationPlan, Task, Workspace
from scf_db.models import IncidentAlert as AlertRow
from scf_db.models import enums as dbe
from scf_db.models.incidents import PostmortemActionItem
from scf_obs.analytics.incidents import (
    IncidentReliabilityMetrics,
    compute_incident_reliability,
)
from scf_skill import SkillProfileRegistry, to_directives
from scf_workflow import allowed_incident_events, drive_incident
from scf_workflow.incident.fsm import PAUSED_FROM_KEY

#: States an incident no longer takes duplicate alerts in (the model's open-dedup index).
CLOSED_STATES = ("resolved", "postmortem_created", "closed", "cancelled", "failed")
_FORWARD_STATES = frozenset(s.value for s in IncidentState)
_MAX_RETRIES = 2
_TITLE_CHARS = 512
_KEY_CHARS = 256

_INCIDENT_DIRECTIVES = to_directives(SkillProfileRegistry().get("incident-response"))


def _now() -> datetime:
    return datetime.now(UTC)


def _naive_now() -> datetime:
    """UTC now, for the incident's own timestamps, which are stored without a zone."""
    return _now().replace(tzinfo=None)


def _fit(key: str) -> str:
    """``key``, or its digest when it is longer than its column."""
    return key if len(key) <= _KEY_CHARS else hashlib.sha256(key.encode()).hexdigest()


def utc(at: datetime | None) -> datetime | None:
    """A stored time as UTC; the incident's own are stored without a zone."""
    return at.replace(tzinfo=UTC) if at is not None and at.tzinfo is None else at


def lifecycle(incident: Incident) -> str:
    """The incident's FSM state; one made on the board has only its forward state."""
    return incident.lifecycle_state or incident.state.value


def plan_steps(plan: RemediationPlan) -> list[RunbookStep]:
    return [RunbookStep.model_validate(step) for step in plan.steps]


def action_item_task_keys(postmortem: Postmortem) -> list[str]:
    return list(postmortem.data.get("action_item_task_keys", []))


class IncidentService:
    """One workspace's incidents. Each change is committed before it returns."""

    def __init__(
        self,
        session: Session,
        workspace_id: uuid.UUID,
        *,
        board: TaskCreator,
        composer: TemplatePostmortemComposer | None = None,
    ) -> None:
        self._session = session
        self._ws = workspace_id
        self._board = board
        self._composer = composer or TemplatePostmortemComposer()

    # -- reads ------------------------------------------------------------ #

    def list(
        self,
        *,
        project_id: uuid.UUID | None = None,
        state: str | None = None,
        severity: IncidentSeverity | None = None,
    ) -> list[Incident]:
        stmt = select(Incident).where(Incident.workspace_id == self._ws)
        if project_id is not None:
            stmt = stmt.where(Incident.project_id == project_id)
        if severity is not None:
            stmt = stmt.where(Incident.severity == dbe.IncidentSeverity(severity.value))
        rows = self._session.scalars(stmt.order_by(Incident.created_at, Incident.id))
        return [row for row in rows if state is None or lifecycle(row) == state]

    def get(self, incident_id: uuid.UUID) -> Incident:
        row = in_workspace(self._session, Incident, incident_id, self._ws)
        if row is None:
            raise IncidentNotFound(incident_id)
        return row

    def timeline(self, incident_id: uuid.UUID) -> builtins.list[IncidentEvent]:
        self.get(incident_id)
        return builtins.list(
            self._session.scalars(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == incident_id)
                .order_by(IncidentEvent.sequence)
            )
        )

    def plans(self, incident_id: uuid.UUID) -> builtins.list[RemediationPlan]:
        self.get(incident_id)
        return builtins.list(
            self._session.scalars(
                select(RemediationPlan)
                .where(RemediationPlan.incident_id == incident_id)
                .order_by(RemediationPlan.created_at, RemediationPlan.attempt)
            )
        )

    def latest_plan(self, incident_id: uuid.UUID) -> RemediationPlan | None:
        return next(reversed(self.plans(incident_id)), None)

    def postmortem(self, incident_id: uuid.UUID) -> Postmortem | None:
        self.get(incident_id)
        return self._session.scalar(select(Postmortem).where(Postmortem.incident_id == incident_id))

    def allowed_events(self, incident: Incident) -> builtins.list[str]:
        return allowed_incident_events(
            lifecycle(incident),
            context=dict(incident.context),
            retry_count=incident.retry_count,
            max_retries=_MAX_RETRIES,
        )

    def reliability_metrics(
        self, *, project_id: uuid.UUID | None = None
    ) -> IncidentReliabilityMetrics:
        """MTTA/MTTR/remediation-accept-rate over this workspace's incidents (F40)."""
        incidents = self.list(project_id=project_id)
        plans = self._session.scalars(
            select(RemediationPlan).where(
                RemediationPlan.workspace_id == self._ws,
                RemediationPlan.incident_id.in_([i.id for i in incidents]),
            )
        )
        return compute_incident_reliability(incidents, plans)

    # -- creation --------------------------------------------------------- #

    def declare(
        self,
        *,
        project_id: uuid.UUID,
        title: str,
        severity: IncidentSeverity = IncidentSeverity.MEDIUM,
        description: str | None = None,
        repo_id: str | None = None,
        commander_id: uuid.UUID | None = None,
        actor: str = "system",
    ) -> Incident:
        """Declare a manual incident; the FSM starts at ``incident_created``."""
        self._lock_workspace()
        incident = self._new(
            project_id=project_id,
            title=title,
            severity=severity,
            description=description,
            repo_id=repo_id,
            commander_id=commander_id,
            source="manual",
            state=IncidentState.INCIDENT_CREATED,
        )
        incident.acknowledged_at = incident.detected_at
        self._append_event(incident, "state_change", actor, "incident declared (manual)")
        self._session.commit()
        return incident

    def ingest_alert(
        self,
        *,
        alert: IncidentAlert,
        project_id: uuid.UUID,
        actor: str = "system",
        payload_hash: str = "",
    ) -> tuple[Incident | None, str]:
        """Create or attach an incident for a normalized alert (dedup by key).

        ``(None, "skipped")`` for a delivery already taken, by any replica. A resolved
        alert is ``"resolved"``: with its open incident, or ``None`` when it has none.
        """
        self._lock_workspace()
        delivery_id = _fit(alert.delivery_id) if alert.delivery_id else None
        if delivery_id and self._delivered(alert.provider.value, delivery_id):
            self._session.rollback()  # gives the lock up
            return None, "skipped"
        dedup_key = _fit(derive_dedup_key(alert))
        incident = self._session.scalar(
            select(Incident)
            .where(
                Incident.workspace_id == self._ws,
                Incident.dedup_key == dedup_key,
                Incident.lifecycle_state.not_in(CLOSED_STATES),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        status = "attached" if incident is not None else "created_incident"
        if alert.resolved:  # opens nothing; an open incident notes it (#901)
            status = "resolved"
            if incident is not None:
                self._append_event(
                    incident, "note", actor, f"alert resolved ({alert.provider.value})"
                )
        elif incident is None:
            incident = self._new(
                project_id=project_id,
                title=alert.title,
                severity=alert.severity or IncidentSeverity.MEDIUM,
                description=alert.description,
                repo_id=alert.repo_id,
                source=alert.provider.value,
                state=IncidentState.ALERT_RECEIVED,
                dedup_key=dedup_key,
            )
            self._append_event(incident, "state_change", "system", "alert received")
            # Auto-advance alert_received -> incident_created.
            self._apply(incident, "alert_ingested", actor="system")
        else:
            self._append_event(
                incident, "note", actor, f"duplicate alert attached ({alert.provider.value})"
            )
        self._session.add(
            AlertRow(
                workspace_id=self._ws,
                incident_id=incident.id if incident is not None else None,
                provider=alert.provider.value,
                external_id=_fit(alert.external_id) if alert.external_id else None,
                delivery_id=delivery_id,
                dedup_key=dedup_key,
                severity=(alert.severity or IncidentSeverity.MEDIUM).value,
                title=alert.title,
                payload_hash=payload_hash,
                status=status,
                received_at=_naive_now(),
            )
        )
        self._session.commit()
        return incident, status

    def _delivered(self, provider: str, delivery_id: str) -> bool:
        found = self._session.scalar(
            select(AlertRow.id).where(
                AlertRow.workspace_id == self._ws,
                AlertRow.provider == provider,
                AlertRow.delivery_id == delivery_id,
            )
        )
        return found is not None

    def link_deployment(
        self,
        incident_id: uuid.UUID,
        deployment_id: uuid.UUID | None,
        *,
        inferred: bool = False,
        actor: str = "system",
    ) -> Incident:
        """Attribute the incident to ``deployment_id``; ``None`` removes the link (#483).

        The outcome sweep reads the link from the incident's row.
        """
        incident = self._locked(incident_id)
        incident.deployment_id = deployment_id
        incident.deployment_inferred = inferred and deployment_id is not None
        attach_incident(self._session, incident)
        if deployment_id is None:
            summary = "deployment link removed"
        else:
            summary = f"linked to deployment {deployment_id}" + (" (inferred)" if inferred else "")
        self._append_event(
            incident,
            "deployment_link",
            actor,
            summary,
            data={
                "deployment_id": str(deployment_id) if deployment_id else None,
                "inferred": incident.deployment_inferred,
            },
        )
        self._session.commit()
        return incident

    # -- remediation ------------------------------------------------------ #

    def propose_remediation(
        self, incident_id: uuid.UUID, *, steps: builtins.list[RunbookStep], actor: str = "agent"
    ) -> RemediationPlan:
        """Store a proposed runbook and set the blast-radius guard context flags."""
        incident = self._locked(incident_id)
        runbook = Runbook(incident_id=incident_id, attempt=incident.retry_count + 1, steps=steps)
        offending = assert_runbook_within_policy(runbook, _INCIDENT_DIRECTIVES)
        plan = RemediationPlan(
            workspace_id=self._ws,
            incident_id=incident_id,
            attempt=runbook.attempt,
            max_blast_radius=runbook_max_blast_radius(runbook),
            status="proposed",
            steps=[step.model_dump(mode="json") for step in steps],
            offending_step_ids=offending,
            created_at=_now(),
        )
        self._session.add(plan)
        incident.context = {
            **incident.context,
            "remediation_within_blast_radius": not offending,
            "remediation_exceeds_blast_radius": bool(offending),
        }
        self._append_event(
            incident,
            "remediation_proposed",
            actor,
            f"remediation proposed ({len(steps)} steps)",
            data={"offending_step_ids": offending},
        )
        self._session.commit()
        return plan

    # -- FSM driving ------------------------------------------------------ #

    def send_event(
        self,
        incident_id: uuid.UUID,
        event: str,
        *,
        actor: str = "system",
        context: dict[str, bool] | None = None,
        note: str | None = None,
    ) -> Incident:
        """Apply an FSM event to the incident (raising on invalid transitions)."""
        incident = self._locked(incident_id)
        try:
            self._apply(incident, event, actor=actor, context=context, note=note)
        except Exception:
            self._session.rollback()
            raise
        self._session.commit()
        return incident

    def _apply(
        self,
        incident: Incident,
        event: str,
        *,
        actor: str,
        context: dict[str, bool] | None = None,
        note: str | None = None,
    ) -> None:
        known: dict[str, Any] = {**incident.context, **(context or {})}

        # Defense in depth: approving remediation re-validates the latest plan.
        if event == "remediation_approved":
            plan = self.latest_plan(incident.id)
            if plan is not None:
                runbook = Runbook(
                    incident_id=incident.id, attempt=plan.attempt, steps=plan_steps(plan)
                )
                offending = assert_runbook_within_policy(runbook, _INCIDENT_DIRECTIVES)
                if offending:
                    raise BlastRadiusExceeded(offending)
            known["approval_granted"] = True

        prev_state = lifecycle(incident)
        outcome = drive_incident(
            prev_state,
            event,
            context=dict(known),
            retry_count=incident.retry_count,
            max_retries=_MAX_RETRIES,
        )
        if outcome.to_state == "needs_human_input":
            known[PAUSED_FROM_KEY] = prev_state
        document = None
        tasks: builtins.list[TaskDTO] = []
        if outcome.to_state == "postmortem_created" and self.postmortem(incident.id) is None:
            # shortcut: the board commits its tasks before the incident does, so a crash
            # between the two leaves tasks a retry makes again; share one transaction if
            # that is ever seen. Nothing of this session is written before the board's.
            document = self._compose(incident)
            tasks = create_action_item_tasks(
                self._board,
                project_id=incident.project_id,
                action_items=document.action_items,
                incident_key=incident.key,
            )
            known["postmortem_persisted"] = True

        incident.context = known
        incident.retry_count = outcome.retry_count
        incident.lifecycle_state = outcome.to_state
        if outcome.to_state in _FORWARD_STATES:
            incident.state = dbe.IncidentState(outcome.to_state)
        if outcome.to_state == "incident_created" and incident.acknowledged_at is None:
            incident.acknowledged_at = _naive_now()
        elif outcome.to_state == "resolved":
            incident.resolved_at = _naive_now()
        if document is not None:
            self._store_postmortem(incident, document, tasks)
        self._append_event(
            incident,
            "state_change",
            actor,
            note or f"{prev_state} -> {outcome.to_state} ({event})",
        )

    # -- postmortem ------------------------------------------------------- #

    def _compose(self, incident: Incident) -> PostmortemDocument:
        snapshot = IncidentSnapshot(
            id=incident.id,
            key=incident.key,
            project_id=incident.project_id,
            title=incident.title,
            description=incident.description,
            severity=IncidentSeverity(incident.severity.value),
            state=IncidentState.POSTMORTEM_CREATED,
            blast_radius=incident.blast_radius,
            impact_summary=incident.impact_summary,
            detected_at=utc(incident.detected_at),
            resolved_at=utc(incident.resolved_at),
        )
        events = [
            IncidentEventDTO(
                id=ev.id,
                incident_id=incident.id,
                sequence=ev.sequence,
                kind=ev.kind,
                actor=ev.actor,
                summary=ev.summary,
                data=ev.data,
                created_at=utc(ev.created_at),
            )
            for ev in self.timeline(incident.id)
        ]
        plans = [
            Runbook(incident_id=incident.id, attempt=p.attempt, steps=plan_steps(p))
            for p in self.plans(incident.id)
        ]
        return self._composer.compose(incident=snapshot, events=events, plans=plans)

    def _store_postmortem(
        self, incident: Incident, document: PostmortemDocument, tasks: builtins.list[TaskDTO]
    ) -> None:
        content_md = render_postmortem_md(document)
        postmortem = Postmortem(
            id=uuid.uuid4(),
            workspace_id=self._ws,
            incident_id=incident.id,
            status="draft",
            content_md=content_md,
            content_hash=content_hash(content_md),
            root_cause=document.root_cause,
            data={
                "document": document.model_dump(mode="json"),
                "action_item_task_keys": [t.key for t in tasks if t.key],
            },
        )
        self._session.add(postmortem)
        self._session.flush()
        incident.postmortem_id = postmortem.id
        for item, task in zip(document.action_items, tasks, strict=True):
            stored = task.id is not None and in_workspace(self._session, Task, task.id, self._ws)
            self._session.add(
                PostmortemActionItem(
                    workspace_id=self._ws,
                    postmortem_id=postmortem.id,
                    task_id=task.id if stored else None,  # the memory board stores no row
                    title=item.title,
                    description=item.description,
                    kind=item.kind,
                    priority=item.priority,
                    owner_hint=item.owner_hint,
                )
            )
        self._append_event(
            incident, "note", "system", f"postmortem generated ({len(tasks)} follow-up tasks)"
        )

    def publish_postmortem(self, incident_id: uuid.UUID) -> Postmortem:
        postmortem = self.postmortem(incident_id)
        if postmortem is None:
            raise IncidentNotFound(f"postmortem for {incident_id}")
        postmortem.status = "published"
        self._session.commit()
        return postmortem

    # -- helpers ---------------------------------------------------------- #

    def _lock_workspace(self) -> None:
        """Make the workspace's new incidents in turn: each takes the next key, and an
        alert two replicas received at once opens one incident."""
        self._session.execute(
            select(Workspace.id).where(Workspace.id == self._ws).with_for_update(key_share=True)
        )

    def _locked(self, incident_id: uuid.UUID) -> Incident:
        """The incident as stored now, held until this change commits."""
        row = self._session.scalar(
            select(Incident)
            .where(Incident.id == incident_id, Incident.workspace_id == self._ws)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise IncidentNotFound(incident_id)
        return row

    def _new(
        self,
        *,
        project_id: uuid.UUID,
        title: str,
        severity: IncidentSeverity,
        description: str | None,
        repo_id: str | None,
        source: str,
        state: IncidentState,
        dedup_key: str | None = None,
        commander_id: uuid.UUID | None = None,
    ) -> Incident:
        incident = Incident(
            id=uuid.uuid4(),
            workspace_id=self._ws,
            project_id=project_id,
            key=next_key(self._session, self._ws, Incident, "INC"),
            title=title[:_TITLE_CHARS],
            description=description,
            severity=dbe.IncidentSeverity(severity.value),
            state=dbe.IncidentState(state.value),
            lifecycle_state=state.value,
            source=source,
            dedup_key=dedup_key,
            repo_id=repo_id,
            commander_id=commander_id,
            context={},
            retry_count=0,
            detected_at=_naive_now(),
            created_at=_now(),
        )
        self._session.add(incident)
        self._session.flush()
        return incident

    def _append_event(
        self,
        incident: Incident,
        kind: str,
        actor: str,
        summary: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> None:
        last = self._session.scalar(
            select(func.max(IncidentEvent.sequence)).where(IncidentEvent.incident_id == incident.id)
        )
        self._session.add(
            IncidentEvent(
                workspace_id=self._ws,
                incident_id=incident.id,
                sequence=(last or 0) + 1,
                kind=kind,
                actor=actor,
                summary=summary,
                data=data or {},
                created_at=_now(),
            )
        )


__all__ = [
    "IncidentService",
    "action_item_task_keys",
    "lifecycle",
    "plan_steps",
    "utc",
]
