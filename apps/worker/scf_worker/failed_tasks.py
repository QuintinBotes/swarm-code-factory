"""Keep every task that failed for good, for an admin to retry or discard (#950).

Celery sends ``task_failure`` once a task has no retry left, and also when its worker was
killed or its hard time limit passed, so every task is covered whatever its base class.
A task sent with an expiry is not kept: its caller waits for the answer and is told.

The arguments and the error are redacted here, before they reach the database or, when
the database is what failed, the broker.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import celery
from celery.signals import task_failure
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.redaction import redact_value
from scf_contracts.exception_reasons import ExceptionReason
from scf_contracts.redaction import redact_secrets
from scf_db.models import (
    AgentRun,
    BenchmarkSubmission,
    FailedTask,
    Incident,
    KnowledgeSource,
    MarketplaceRegistry,
    PMConnection,
    PMWebhookDelivery,
    Sprint,
    SsoConfiguration,
    WorkflowRun,
    Workspace,
    WorldDocument,
    WorldJob,
)
from scf_db.paging import raise_page
from scf_db.session import create_session_factory
from scf_worker.celery_app import celery_app, legacy_task_names

__all__ = ["OWNERS", "RECORD_TASK", "describe_failure", "owner_of", "record_failure"]

logger = logging.getLogger("scf.failed_tasks")

RECORD_TASK = "scf.failed_tasks.record"
#: Arguments above this (inline file contents) are not kept, so such a task has no retry.
MAX_ARGUMENTS_BYTES = 64 * 1024
MAX_ERROR_CHARS = 2000

#: The row whose workspace a task works in, by the name of the argument with its id.
OWNERS: dict[str, Any] = {
    "agent_run_id": AgentRun,
    "check_id": BenchmarkSubmission,
    "connection_id": PMConnection,
    "delivery_row_id": PMWebhookDelivery,
    "document_id": WorldDocument,
    "incident_id": Incident,
    "job_id": WorldJob,
    "registry_id": MarketplaceRegistry,
    "run_id": WorkflowRun,
    "source_id": KnowledgeSource,
    "sprint_id": Sprint,
    "sso_configuration_id": SsoConfiguration,
}


def _redact(value: Any) -> Any:
    """Both shared passes: by key and by shape, then the wider list of secret shapes."""

    def scrub(item: Any) -> Any:
        if isinstance(item, str):
            return redact_secrets(item)
        if isinstance(item, dict):
            return {key: scrub(val) for key, val in item.items()}
        return [scrub(val) for val in item] if isinstance(item, list) else item

    return scrub(redact_value(value))


def owner_of(task: celery.Task, args: Any, kwargs: Any) -> tuple[str, str] | None:
    """``("workspace_id", id)``, or the argument in :data:`OWNERS` that leads to it."""
    try:
        named = inspect.signature(task.run).bind(*(args or ()), **(kwargs or {})).arguments
    except TypeError:  # the call itself was wrong
        return None
    # An agent objective carries it in its context, an event or audit entry at its top.
    nested = [v for v in named.values() if isinstance(v, dict)]
    nested += [v["context"] for v in nested if isinstance(v.get("context"), dict)]
    for holder in (named, *nested):
        if holder.get("workspace_id"):
            return "workspace_id", str(holder["workspace_id"])
    return next(((name, str(named[name])) for name in OWNERS if named.get(name)), None)


def describe_failure(
    task: celery.Task, task_id: str, args: Any, kwargs: Any, exc: BaseException
) -> dict[str, Any]:
    """The failure as :func:`record_failure` takes it: redacted, and safe to put in a message."""
    # Through JSON, as Celery sent them, so that only a redaction makes a difference.
    raw = json.loads(
        json.dumps({"args": list(args or ()), "kwargs": dict(kwargs or {})}, default=str)
    )
    kept = _redact(raw)
    text = json.dumps(kept, sort_keys=True)
    owner = owner_of(task, args, kwargs)
    name = legacy_task_names().get(task.name, task.name)
    return {
        "task_name": name,
        "task_id": task_id,
        "owner": list(owner) if owner else None,
        "fingerprint": hashlib.sha256(json.dumps([name, owner, text]).encode()).hexdigest(),
        "arguments": kept if len(text.encode()) <= MAX_ARGUMENTS_BYTES else None,
        "redacted": kept != raw,
        "error": _redact(f"{type(exc).__name__}: {exc}")[:MAX_ERROR_CHARS],
        "failed_at": datetime.now(UTC).isoformat(),
    }


def _workspace_id(session: Session, owner: list[str] | None) -> uuid.UUID | None:
    """The workspace the task worked in; ``LookupError`` when that one is deleted."""
    if owner is None:
        return None
    name, value = owner
    try:
        row_id = uuid.UUID(value)
    except ValueError:
        return None
    if name == "workspace_id":
        if session.get(Workspace, row_id) is None:
            raise LookupError(value)
        return row_id
    row = session.get(OWNERS[name], row_id)
    if isinstance(row, PMWebhookDelivery):
        row = session.get(PMConnection, row.connection_id) if row.connection_id else None
    return row.workspace_id if row is not None else None


def record_failure(factory: sessionmaker[Session], failure: dict[str, Any]) -> None:
    """Add the failure, or count it on the open row for the same task and arguments."""
    at = datetime.fromisoformat(failure["failed_at"])
    with factory() as session:
        try:
            workspace_id = _workspace_id(session, failure["owner"])
        except LookupError:
            return  # nobody is left to show it to
        if not _count_again(session, failure, at):
            row = FailedTask(
                workspace_id=workspace_id,
                first_failed_at=at,
                last_failed_at=at,
                **{k: v for k, v in failure.items() if k not in ("owner", "failed_at")},
            )
            try:
                with session.begin_nested():
                    session.add(row)
            except IntegrityError:  # another process just added it
                _count_again(session, failure, at)
        _page(session, workspace_id, failure["task_name"], at)
        session.commit()


def _count_again(session: Session, failure: dict[str, Any], at: datetime) -> bool:
    row = session.scalar(
        select(FailedTask)
        .where(FailedTask.fingerprint == failure["fingerprint"], FailedTask.state == "open")
        .with_for_update()
    )
    if row is None:
        return False
    if row.task_id != failure["task_id"]:  # else the same failure, reported twice
        row.failures += 1
        row.task_id, row.error, row.last_failed_at = failure["task_id"], failure["error"], at
    return True


def _page(session: Session, workspace_id: uuid.UUID | None, task: str, at: datetime) -> None:
    """Page once a day for each kind of task: an outage fails many of them at once."""
    if workspace_id is None:
        # Only the admin of a deployment with one workspace may see it (the API's rule).
        if session.scalar(select(func.count()).select_from(Workspace)) != 1:
            return
        workspace_id = session.scalars(select(Workspace.id)).one()
    raise_page(
        session,
        workspace_id,
        ExceptionReason.TASK_FAILED,
        key=f"failed-task:{task}:{at.date()}",
        link="/settings/failed-tasks",
    )


@task_failure.connect(weak=False)
def _keep(
    sender: celery.Task,
    task_id: str,
    exception: BaseException,
    args: Any,
    kwargs: Any,
    **_: Any,
) -> None:
    request = sender.request
    if sender.name == RECORD_TASK or request.is_eager or request.expires:
        return
    try:
        failure = describe_failure(sender, task_id, args, kwargs, exception)
        logger.error("task %s[%s] failed for good", sender.name, task_id)  # Celery logs why
        try:
            record_failure(create_session_factory(), failure)
        except Exception:
            logger.exception("task %s could not be recorded yet; trying again later", task_id)
            record_failed_task.apply_async(args=[failure], countdown=60)
    except Exception:  # never hide the task's own failure
        logger.exception("failed task %s[%s] was not kept", sender.name, task_id)


# A day of tries: the database being away is a common reason that tasks fail.
@celery_app.task(name=RECORD_TASK, bind=True, max_retries=288, default_retry_delay=300)
def record_failed_task(self: celery.Task, failure: dict[str, Any]) -> None:
    """Record a failure that the database could not take when it happened."""
    try:
        record_failure(create_session_factory(), failure)
    except Exception as exc:
        raise self.retry(exc=exc) from exc
