"""Writes to an agent run's record, shared by the worker and the run-record API (#238, #256).

The worker's in-process run record (``scf_worker.run_record``) and the routes a run
process reaches its record through (``scf_api.routers.run_record``) store events and the
handoff with the same code, so numbering, redaction and the handoff's format are one.
A run's model calls reach the cost ledger the same way (#472).

Events (ADR-0013, spec L seam 3): each is redacted, truncated, numbered and committed on
its own, so a client following ``GET /agent/runs/{id}/events`` sees it immediately.
Writing an event never fails the run: an error is logged and the run carries on. A time
limit that fires meanwhile still stops it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.observability_analytics_service import build_analytics_service
from scf_contracts import AgentRunResult, RunEvent, RunEventDraft, Step, events_for_step
from scf_contracts.run_events import GATED_BY, OBSERVED_BY_SCF
from scf_db.models import AgentRun, AgentRunEvent, Task
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger

__all__ = [
    "HANDOFF_KEY",
    "MAX_TEXT",
    "RunEventSink",
    "record_handoff",
    "record_step",
    "record_usage",
    "spend_cap_reason",
]

logger = logging.getLogger("scf_api.run_record")

#: Longest text kept in an event payload; the full step stays on the run.
MAX_TEXT = 2_000
#: The reserved ``agent_run.output`` key a handoff waits under until close-out
#: records the outcome, which replaces ``output`` and so removes it.
HANDOFF_KEY = "handoff"


def _clean(value: Any, redact: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        text = redact(value)
        return text if len(text) <= MAX_TEXT else f"{text[: MAX_TEXT - 1]}…"
    if isinstance(value, dict):
        return {redact(str(key)): _clean(item, redact) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(item, redact) for item in value]
    return value


class RunEventSink:
    """Numbers, redacts and stores one run's events.

    ``observed_by`` names an external runner whose report these are (ADR-0022); such an
    event is never stored as gated by SCF, whatever its type.
    """

    def __init__(
        self,
        run_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        session_factory: Callable[[], Session],
        redact: Callable[[str], str],
        observed_by: str = OBSERVED_BY_SCF,
    ) -> None:
        self._observed_by = observed_by
        self._run_id = run_id
        self._workspace_id = workspace_id
        self._factory = session_factory
        self._redact = redact
        self._next: int | None = None

    def on_step(self, step: Step) -> None:
        for draft in events_for_step(step):
            self.emit(draft)

    def emit(
        self, draft: RunEventDraft, *, idempotency_key: str | None = None, gated: bool = False
    ) -> bool:
        """Store one event; ``False`` (logged, never raised) when it was not stored.

        Events carrying the same ``idempotency_key`` are stored once: the key names the
        row's id, so a repeat finds it however long after the first it comes. ``gated``
        is an external runner's word that its own rules decided or did this.
        """
        event_id = uuid.uuid5(self._run_id, idempotency_key) if idempotency_key else None
        try:
            return self._write(draft, event_id, gated)
        except SoftTimeLimitExceeded:
            raise  # the run is out of time, so it must stop and escalate
        except Exception:
            logger.exception("could not record %s for run %s", draft.type.value, self._run_id)
            return False

    def _write(self, draft: RunEventDraft, event_id: uuid.UUID | None, gated: bool) -> bool:
        payload = _clean(draft.payload, self._redact)
        if self._observed_by != OBSERVED_BY_SCF:
            payload = {**payload, GATED_BY: self._observed_by if gated else "none"}
        for _attempt in range(2):
            with self._factory() as session:
                if self._next is None:
                    last = session.scalar(
                        select(func.max(AgentRunEvent.seq)).where(
                            AgentRunEvent.run_id == self._run_id
                        )
                    )
                    self._next = (last or 0) + 1
                event = RunEvent.from_draft(
                    RunEventDraft(
                        type=draft.type,
                        summary=_clean(draft.summary, self._redact),
                        payload=payload,
                    ),
                    run_id=self._run_id,
                    seq=self._next,
                    ts=datetime.now(UTC),
                    observed_by=self._observed_by,
                )
                session.add(
                    AgentRunEvent(
                        **({"id": event_id} if event_id else {}),
                        workspace_id=self._workspace_id,
                        run_id=event.run_id,
                        seq=event.seq,
                        type=event.type.value,
                        enforcement=event.enforcement,
                        observed_by=event.observed_by,
                        summary=event.summary,
                        payload=event.payload,
                        ts=event.ts,
                    )
                )
                try:
                    session.commit()
                except IntegrityError:  # another writer took this seq, or this event is stored
                    session.rollback()
                    self._next = None
                    if event_id is not None and session.get(AgentRunEvent, event_id) is not None:
                        return True
                    continue
                self._next += 1
                return True
        return False


def record_handoff(
    session: Session, run_id: uuid.UUID, workspace_id: uuid.UUID, result: AgentRunResult
) -> bool:
    """Put ``result`` on the locked run row for close-out; the caller commits.

    ``False`` when the run is not this workspace's, is already closed out, or already
    holds a handoff, which is kept. Never sets a terminal status or ``completed_at``:
    close-out does.
    """
    row = session.get(AgentRun, run_id, with_for_update=True)
    if row is None or row.workspace_id != workspace_id or row.completed_at is not None:
        return False
    output = row.output or {}
    if HANDOFF_KEY in output:
        return False
    row.output = {**output, HANDOFF_KEY: result.model_dump(mode="json")}
    return True


def record_step(
    session: Session,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    step: Step,
    redact: Callable[[str], str],
) -> None:
    """Save one step on the open run's row, for a client following it (#636); the caller commits.

    Redacted and truncated like its events; close-out replaces it with the full step. It
    is saved at its index, so a run that starts over replaces the earlier attempt's steps.

    shortcut: rewrites the run's whole step list each time; give steps a table if runs
    grow to thousands of them.
    """
    row = session.get(AgentRun, run_id, with_for_update=True)
    if row is None or row.workspace_id != workspace_id or row.completed_at is not None:
        return
    saved = list(row.steps or [])
    index = len(saved) if step.index is None else max(step.index, 0)
    row.steps = [*saved[:index], _clean(step.model_dump(mode="json"), redact)]


def record_usage(
    session_factory: Callable[[], Session],
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    usage: ModelUsage,
) -> bool:
    """One model call of the run in the cost ledger, priced, once per ``request_id`` (#472).

    The ledger keys are the run's own: its workspace, its id, its task and the task's
    project, whatever ``usage`` says. ``False`` when the run is not this workspace's; a
    ledger or price-book failure raises, so the caller can retry with the same id.
    """
    with session_factory() as session:
        row = session.get(AgentRun, run_id)
        if row is None or row.workspace_id != workspace_id:
            return False
        task = session.get(Task, row.task_id) if row.task_id is not None else None
        keys = (task.id, task.project_id) if task is not None else (None, None)
    usage = usage.model_copy(
        update={
            "workspace_id": workspace_id,
            "agent_run_id": run_id,
            "task_id": keys[0],
            "project_id": keys[1],
            "workflow_run_id": None,
            "step_id": None,
        }
    )
    factory = cast("sessionmaker[Session]", session_factory)
    meter = UsageMeter(ledger=SqlCostLedger(factory), price_book=DbPriceBook(factory), strict=True)
    meter.record(usage)
    return True


def spend_cap_reason(
    session_factory: Callable[[], Session], run_id: uuid.UUID, workspace_id: uuid.UUID
) -> str | None:
    """Why a hard spend cap over the run's workspace or project stops it, or ``None`` (#472).

    The check an in-process run makes before each model call (#230), for a run in its
    own unit: the run is already admitted, so a budget store that cannot be read shows
    no cap, and a hard cap whose ledger cannot be read stops the run.
    """
    with session_factory() as session:
        row = session.get(AgentRun, run_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        task = session.get(Task, row.task_id) if row.task_id is not None else None
        project_id = task.project_id if task is not None else None
        task_id, context = row.task_id, (row.inputs or {}).get("context") or {}
    factory = cast("sessionmaker[Session]", session_factory)
    refusal = build_analytics_service(factory).hard_cap_refusal(
        workspace_id=workspace_id,
        project_id=project_id,
        repository=context.get("repo_full_name"),
        task_id=task_id,
        refuse_unreadable_store=False,
    )
    return refusal.reason if refusal is not None else None
