"""A2A requests and tasks over SCF's workflow runs (A2A v1.0.1 §3.1 and §4.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, ValidationError
from pydantic.alias_generators import to_camel

from scf_api.a2a.errors import a2a_error, invalid, invalid_params
from scf_db.models import WorkflowRun
from scf_db.models.enums import RunStatus

#: Where a run keeps what its A2A message named: ``trigger.a2a`` in its context.
CONTEXT_ID_PATH = ("trigger", "a2a", "context_id")

#: Every run status, and the task state it reads as. Only a run whose row says it
#: succeeded is completed. A run waiting at an approval gate is still working: the
#: approval is a person's to give in SCF, never the client's.
_STATES: dict[RunStatus, str] = {
    RunStatus.PENDING: "TASK_STATE_SUBMITTED",
    RunStatus.RUNNING: "TASK_STATE_WORKING",
    RunStatus.ESCALATED: "TASK_STATE_INPUT_REQUIRED",
    RunStatus.SUCCEEDED: "TASK_STATE_COMPLETED",
    RunStatus.FAILED: "TASK_STATE_FAILED",
    RunStatus.CANCELLED: "TASK_STATE_CANCELED",
}
TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def task_state(status: RunStatus) -> str:
    """The A2A task state of a workflow run with ``status``."""
    return _STATES[status]


def statuses_of(state: str) -> list[RunStatus]:
    """The run statuses that read as ``state``; empty for a state SCF never reports."""
    return [status for status, named in _STATES.items() if named == state]


def to_task(run: WorkflowRun) -> dict[str, Any]:
    """The A2A task of ``run``. ``metadata.state`` is the workflow state it is in."""
    a2a = (run.context.get("trigger") or {}).get("a2a") or {}
    updated = run.updated_at
    if updated.tzinfo is None:  # SQLite
        updated = updated.replace(tzinfo=UTC)
    stamp = updated.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return {
        "id": str(run.id),
        "contextId": a2a.get("context_id") or str(run.task_id),
        "status": {"state": task_state(run.status), "timestamp": stamp},
        "metadata": {"state": run.current_state},
    }


def _no_nul(value: str) -> str:
    if "\x00" in value:  # Postgres stores none
        raise ValueError("must not contain a NUL character")
    return value


_Text = Annotated[str, AfterValidator(_no_nul)]
_ContextId = Annotated[str, Field(max_length=128, pattern=r"^[^\x00-\x1f\x7f]*$")]


class _Params(BaseModel):
    """Unrecognised fields are ignored, as the specification asks (§5.7)."""

    model_config = ConfigDict(extra="ignore", alias_generator=to_camel)


class Part(_Params):
    text: _Text | None = None
    raw: Any = None
    url: Any = None
    data: Any = None
    media_type: str | None = None


class A2AMessage(_Params):
    message_id: _Text = Field(min_length=1, max_length=256)
    role: Literal["ROLE_USER"]
    parts: list[Part] = Field(min_length=1)
    context_id: _ContextId | None = None
    task_id: str | None = None


class SendConfiguration(_Params):
    return_immediately: StrictBool = False
    history_length: int | None = Field(default=None, ge=0)
    task_push_notification_config: Any = None


class SendParams(_Params):
    message: A2AMessage
    configuration: SendConfiguration = Field(default_factory=SendConfiguration)


class TaskParams(_Params):
    id: str
    history_length: int | None = Field(default=None, ge=0)


class ListParams(_Params):
    context_id: _ContextId | None = None
    status: str | None = Field(default=None, pattern=r"^TASK_STATE_[A-Z_]+$")
    page_size: int = Field(default=50, ge=1, le=100)
    page_token: str | None = None
    history_length: int | None = Field(default=None, ge=0)
    status_timestamp_after: datetime | None = None


def parse[P: _Params](model: type[P], params: dict[str, Any]) -> P:
    try:
        return model.model_validate(params)
    except ValidationError as exc:
        raise invalid_params(exc) from None


def read_parts(parts: list[Part], *, max_chars: int) -> tuple[str, str | None]:
    """The message's text, and the repository its data part names, if any."""
    texts: list[str] = []
    repository: str | None = None
    for index, part in enumerate(parts):
        where = f"message.parts.{index}"
        content = part.model_fields_set & {"text", "raw", "url", "data"}
        if len(content) != 1:
            raise invalid(where, "must hold exactly one of text, raw, url and data")
        if part.text is not None and (part.media_type or "text/plain").startswith("text/"):
            texts.append(part.text)
        elif content == {"data"}:
            named = part.data.get("repository") if isinstance(part.data, dict) else None
            if not isinstance(named, str) or len(part.data) != 1 or repository is not None:
                raise invalid(where, 'one data part, {"repository": "owner/name"}, is accepted')
            repository = named
        else:
            raise a2a_error("CONTENT_TYPE_NOT_SUPPORTED", "SCF reads text and data parts only")
    text = "\n\n".join(texts).strip()
    if not text:
        raise invalid("message.parts", "a text part must describe the change")
    if len(text) > max_chars:
        raise invalid("message.parts", f"the text must be at most {max_chars} characters")
    return text, repository


__all__ = [
    "CONTEXT_ID_PATH",
    "TERMINAL",
    "ListParams",
    "SendParams",
    "TaskParams",
    "parse",
    "read_parts",
    "statuses_of",
    "task_state",
    "to_task",
]
