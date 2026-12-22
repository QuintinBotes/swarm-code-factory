"""The world-model facts a spec approval rests on, and what became of them (#775).

Every way to approve a spec goes through :class:`SpecApproval`: ``POST /spec/specs/{id}/approve``,
a run's ``spec`` gate, and a policy that answers that gate. The approval comes first and stands
whatever happens to the record: a ``world_decision_due`` row is written before it and deleted once
the ``world_decision`` is there, so a record that failed is tried again by :func:`settle`.

What a fact says comes from documents and is untrusted: it is shown as plain text, and on a pull
request only as code (ADR-0014).
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from types import TracebackType
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.schemas.inbox import InboxItem
from scf_api.services.context_service import facts_about
from scf_api.services.spec_version_service import latest_version
from scf_api.services.world_service import make_world_service
from scf_contracts.audit import AuditEvent
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import (
    ApprovalRequest,
    ApprovalStatus,
    SpecVersion,
    Task,
    WorkflowRun,
    WorldDecisionDue,
)
from scf_db.models.enums import ApprovalGate
from scf_spec import REVIEWABLE_STATUSES, FileSpecEngine
from scf_world import DecisionData, EntityData, FactChange, FactData, Precision, says
from scf_world.time import ensure_utc

__all__ = [
    "MAX_FACTS",
    "SpecApproval",
    "SpecFacts",
    "UnknownFactsError",
    "changed_since_approval",
    "facts_behind",
    "facts_to_show",
    "inbox_items",
    "settle",
    "spec_of_run",
]

logger = logging.getLogger(__name__)

#: The most facts shown for one spec, and recorded for one approval.
MAX_FACTS = 30
#: The longest that choosing them may take.
PICK_SECONDS = 5.0
#: When a record that failed is tried again, doubling up to an hour.
RETRY_AFTER = timedelta(minutes=1)
#: How long a row waits for an approval that never came.
DROP_AFTER = timedelta(hours=1)
#: How much of one fact a pull request says.
_PR_CHARS = 200
_PR_FACTS = 10


class UnknownFactsError(ValueError):
    """An approval named facts that this workspace does not have."""


class FactsTooSlowError(RuntimeError):
    """Choosing the facts took longer than an approval may wait."""


class SpecFact(BaseModel):
    """One fact a spec rests on; when it changed, what it is now and since when."""

    id: uuid.UUID
    text: str
    source: str | None = None
    changed: bool = False
    #: What it says now; none when nothing stands in its place.
    now: str | None = None
    since: datetime | None = None


class SpecFacts(BaseModel):
    """The facts behind a spec's approval, or those that would be behind it now."""

    version: int
    #: Whether an approval of this version is recorded with these facts.
    recorded: bool = False
    #: The spec is approved and its facts are not recorded yet; SCF tries again.
    waiting: bool = False
    #: Whether the person who approved had these facts on the screen.
    shown: bool | None = None
    approved_at: datetime | None = None
    #: The facts could not be looked up in time.
    unavailable: bool = False
    facts: list[SpecFact] = Field(default_factory=list)


# --- choosing the facts ---------------------------------------------------- #


@contextmanager
def _within(session: Session, seconds: float) -> Iterator[None]:
    """Stop the reads in this block once ``seconds`` have passed."""
    connection = session.connection()
    postgres = connection.dialect.name == "postgresql"
    end = monotonic() + seconds

    def limit(_connection: Any, cursor: Any, *_: Any) -> None:
        left = int((end - monotonic()) * 1000)
        if left <= 0:
            # Not a TimeoutError: SQLAlchemy throws the connection away on one.
            raise FactsTooSlowError(f"looking up a spec's facts took more than {seconds:g} seconds")
        if postgres:
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", (str(left),))

    event.listen(connection, "before_cursor_execute", limit)
    try:
        yield
    finally:
        event.remove(connection, "before_cursor_execute", limit)
    if postgres:
        session.execute(text("SET LOCAL statement_timeout TO DEFAULT"))


def _pick(session: Session, version: SpecVersion | None, moment: datetime) -> list[uuid.UUID]:
    """The facts known and holding at ``moment`` that a brief for this spec would hold."""
    if version is None:
        return []
    with session.begin_nested(), _within(session, PICK_SECONDS):
        world = make_world_service(session, clock=lambda: moment)
        return facts_about(world, version.workspace_id, version.spec_md)[:MAX_FACTS]


def facts_to_show(
    session: Session, *, workspace_id: uuid.UUID, spec_id: uuid.UUID
) -> list[SpecFact] | None:
    """What a person about to approve this spec is shown; None when it can't be read."""
    version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
    try:
        return _described(session, workspace_id, _pick(session, version, datetime.now(UTC)))
    except Exception:
        logger.exception("could not look up the facts of spec %s", spec_id)
        return None


# --- recording them -------------------------------------------------------- #


def _key(spec_id: uuid.UUID, version: int | None = None) -> str:
    return f"spec:{spec_id}:v{'' if version is None else version}"


class SpecApproval:
    """Approve a spec and record the facts behind it.

    Call :meth:`begin` once it is certain who approves which spec, approve inside the ``with``
    block, and set :attr:`approved`. Leaving the block records the decision, or forgets it when
    nothing was approved. Only :class:`UnknownFactsError` keeps an approval from going ahead.
    """

    def __init__(self, session: Session, workspace_id: uuid.UUID) -> None:
        self.approved = False
        #: Who approved: a member's id, or the policy that did.
        self.actor = ""
        self._session = session
        self._workspace_id = workspace_id
        self._spec_id: uuid.UUID | None = None
        self._key = ""
        self._payload: dict[str, Any] = {}
        self._wrote_row = False

    def begin(
        self,
        spec_id: uuid.UUID,
        *,
        actor: str = "",
        fact_ids: Sequence[uuid.UUID] | None = None,
        workflow_run_id: uuid.UUID | None = None,
    ) -> None:
        """Note that this spec is about to be approved.

        ``fact_ids`` are those the person had on the screen. Without them, what SCF would
        have shown at this moment is recorded, as not shown.
        """
        session, workspace_id = self._session, self._workspace_id
        world = make_world_service(session)
        if fact_ids is not None:
            fact_ids = list(dict.fromkeys(fact_ids))
            missing = set(fact_ids) - world.repository.facts_by_ids(workspace_id, fact_ids).keys()
            if missing:
                raise UnknownFactsError(f"no fact(s) {', '.join(sorted(map(str, missing)))}")
        moment = datetime.now(UTC)
        version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
        number = version.version_number if version is not None else 0
        key = _key(spec_id, number)
        if any(d.key == key for d in world.repository.decisions_about(workspace_id, key)):
            return
        shown = fact_ids is not None
        if fact_ids is None:
            try:
                fact_ids = _pick(session, version, moment)
            except Exception:
                logger.exception("could not look up the facts of spec %s", spec_id)
        self.actor = actor
        self._spec_id, self._key = spec_id, key
        self._payload = {
            "spec": version.spec_key if version is not None else str(spec_id),
            "version": number,
            "at": moment.isoformat(),
            "shown": shown,
            "fact_ids": None if fact_ids is None else [str(fact_id) for fact_id in fact_ids],
            "workflow_run_id": str(workflow_run_id) if workflow_run_id else None,
        }
        try:
            self._wrote_row = _write_due(
                session, workspace_id, spec_id, key, {**self._payload, "actor": actor}
            )
        except Exception:  # the approval goes ahead; it is recorded, or tried again, after it
            session.rollback()
            logger.exception("could not note the approval of spec %s", spec_id)

    def __enter__(self) -> SpecApproval:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if self._spec_id is None:
            return
        session = self._session
        if self.approved:
            payload = {**self._payload, "actor": self.actor, "approved": True}
            _record(session, self._workspace_id, self._spec_id, self._key, payload)
        elif self._wrote_row:
            try:
                session.rollback()
                session.execute(_due(self._workspace_id, self._key))
                session.commit()
            except Exception:  # the sweep drops it within the hour
                session.rollback()
                logger.exception("could not forget the approval of spec %s", self._spec_id)


def spec_of_run(
    session: Session, workspace_id: uuid.UUID, workflow_run_id: uuid.UUID
) -> uuid.UUID | None:
    """The spec a run's ``spec`` gate approves: its task's."""
    return session.scalar(
        select(Task.spec_id)
        .join(WorkflowRun, WorkflowRun.task_id == Task.id)
        .where(
            WorkflowRun.id == workflow_run_id,
            WorkflowRun.workspace_id == workspace_id,
            Task.workspace_id == workspace_id,
        )
    )


def _due(workspace_id: uuid.UUID, key: str) -> Any:
    return delete(WorldDecisionDue).where(
        WorldDecisionDue.workspace_id == workspace_id, WorldDecisionDue.key == key
    )


def _write_due(
    session: Session,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    key: str,
    payload: dict[str, Any],
) -> bool:
    """Write the row; False when another approval of the same version has one."""
    try:
        with session.begin_nested():
            session.add(
                WorldDecisionDue(
                    workspace_id=workspace_id,
                    key=key,
                    spec_id=spec_id,
                    payload=payload,
                    next_attempt_at=datetime.now(UTC) + RETRY_AFTER,
                )
            )
    except IntegrityError:
        return False
    session.commit()
    return True


def _record(
    session: Session,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    key: str,
    payload: dict[str, Any],
) -> bool:
    """Record the decision and delete its row; a failure leaves the row for the next sweep."""
    try:
        moment = datetime.fromisoformat(payload["at"])
        fact_ids = payload["fact_ids"]
        if fact_ids is None:
            if not payload.get("retried"):  # it just took too long: the sweep tries again
                raise TimeoutError("the facts could not be looked up")
            version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
            if version is not None and version.version_number != payload["version"]:
                version = session.scalar(
                    select(SpecVersion).where(
                        SpecVersion.workspace_id == workspace_id,
                        SpecVersion.spec_id == spec_id,
                        SpecVersion.version_number == payload["version"],
                    )
                )
            fact_ids = _pick(session, version, moment)
        decision = make_world_service(session).record_decision(
            workspace_id,
            title=f"{payload['spec']} version {payload['version']} approved",
            outcome="approved",
            actor=payload["actor"],
            fact_ids=[uuid.UUID(str(fact_id)) for fact_id in fact_ids],
            links={
                "spec": payload["spec"],
                "spec_id": str(spec_id),
                "version": payload["version"],
                "shown": payload["shown"],
            },
            as_of=moment,
            at=moment,
            key=key,
        )
        person = _user_id(payload["actor"])
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                action="world.decision_recorded",
                actor_id=person,
                actor_type="user" if person else "policy",
                actor_label=None if person else payload["actor"],
                target_type="world_decision",
                target_id=decision.id,
                details={"key": key, "fact_count": len(decision.fact_ids)},
            )
        )
        session.execute(_due(workspace_id, key))
        session.commit()
        return True
    except Exception as exc:
        session.rollback()
        logger.exception("could not record the facts behind the approval %s", key)
        try:
            _try_later(session, workspace_id, spec_id, key, payload, type(exc).__name__)
        except Exception:
            session.rollback()
            logger.exception("could not keep the approval %s for later", key)
        return False


def _try_later(
    session: Session,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    key: str,
    payload: dict[str, Any],
    error: str,
) -> None:
    payload = {**payload, "approved": True, "retried": True}
    _write_due(session, workspace_id, spec_id, key, payload)
    row = session.scalars(
        select(WorldDecisionDue).where(
            WorldDecisionDue.workspace_id == workspace_id, WorldDecisionDue.key == key
        )
    ).one()
    row.payload = payload
    row.next_attempt_at = datetime.now(UTC) + min(
        RETRY_AFTER * 2 ** min(row.attempts, 6), timedelta(hours=1)
    )
    row.attempts += 1
    row.error = error
    session.commit()


def _user_id(actor: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(actor)
    except ValueError:
        return None


def settle(factory: sessionmaker[Session], spec_root: str | Path, *, now: datetime) -> int:
    """Record the approvals still due, and drop those that never came; how many it recorded."""
    with factory() as session:
        due = [
            (row.workspace_id, row.spec_id, row.key, dict(row.payload), ensure_utc(row.created_at))
            for row in session.scalars(
                select(WorldDecisionDue).where(WorldDecisionDue.next_attempt_at <= now)
            )
        ]
    recorded = 0
    for workspace_id, spec_id, key, payload, created_at in due:
        with factory() as session:
            if payload.get("approved") or _was_approved(
                session, workspace_id, spec_id, payload, Path(spec_root)
            ):
                recorded += _record(
                    session, workspace_id, spec_id, key, {**payload, "retried": True}
                )
            elif created_at <= now - DROP_AFTER:
                session.execute(_due(workspace_id, key))
                session.commit()
    return recorded


def _was_approved(
    session: Session,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    payload: Mapping[str, Any],
    spec_root: Path,
) -> bool:
    """Whether the approval that a process did not live to confirm took place."""
    if run_id := payload.get("workflow_run_id"):
        gate = session.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.workspace_id == workspace_id,
                ApprovalRequest.workflow_run_id == uuid.UUID(run_id),
                ApprovalRequest.gate == ApprovalGate.SPEC,
                ApprovalRequest.status == ApprovalStatus.APPROVED,
            )
            .limit(1)
        )
        if gate is not None and not payload.get("actor"):
            # A policy's row is written before it is known which policy decides.
            payload["actor"] = gate.decision_reason or "policy"  # type: ignore[index]
        return gate is not None
    version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
    if version is not None and version.version_number != payload["version"]:
        return False
    try:
        manifest = FileSpecEngine(root=spec_root / str(workspace_id)).read_manifest(spec_id)
    except Exception:  # gone or unreadable: nothing says it was approved
        return False
    return manifest.status not in REVIEWABLE_STATUSES


# --- reading them back ----------------------------------------------------- #


def _day(moment: datetime, precision: Precision) -> str:
    form = {Precision.YEAR: "%Y", Precision.MONTH: "%Y-%m", Precision.DAY: "%Y-%m-%d"}
    return ensure_utc(moment).strftime(form.get(precision, "%Y-%m-%d %H:%M UTC"))


def _say(fact: FactData, things: Mapping[uuid.UUID, EntityData]) -> str:
    """A fact in plain words, with the dates it gives."""
    if fact.removed_at is not None:
        return "Removed for good"

    def name(thing: uuid.UUID) -> str:
        return things[thing].label if thing in things else str(thing)

    target = fact.value if fact.object_id is None else name(fact.object_id)
    # A plan, a requirement or a condition must never read as something that is so.
    mood = f"{fact.mood.value.capitalize()}: " if fact.mood is not None else ""
    dates = []
    if fact.valid_from is not None:
        dates.append(f"from {_day(fact.valid_from, fact.valid_from_precision)}")
    if fact.valid_to is not None:
        # "Until the end of 2020" is kept as the instant 2020 is over.
        last = fact.valid_to - timedelta(microseconds=1) if fact.end_after_period else fact.valid_to
        dates.append(
            f"{'to the end of' if fact.end_after_period else 'until'} "
            f"{_day(last, fact.valid_to_precision)}"
        )
    return f"{mood}{name(fact.subject_id)} {fact.phrase} {target or ''}".rstrip() + (
        f" ({' '.join(dates)})" if dates else ""
    )


def _described(
    session: Session,
    workspace_id: uuid.UUID,
    fact_ids: Sequence[uuid.UUID],
    changes: Sequence[FactChange] = (),
) -> list[SpecFact]:
    world = make_world_service(session)
    rows = world.repository.facts_by_ids(workspace_id, list(fact_ids))
    facts = [rows[fact_id] for fact_id in fact_ids if fact_id in rows]
    changed = {change.was.id: change for change in changes}
    current = [change.now for change in changes if change.now is not None]
    things = world.things_in(workspace_id, [*facts, *current])
    evidence = world.evidence_for(workspace_id, [fact.id for fact in facts])
    out = []
    for fact in facts:
        change = changed.get(fact.id)
        out.append(
            SpecFact(
                id=fact.id,
                text=_say(fact, things),
                source=next((e.source_ref for e in evidence.get(fact.id, [])), None),
                changed=change is not None,
                now=_say(change.now, things) if change is not None and change.now else None,
                since=change.since if change is not None else None,
            )
        )
    return out


def facts_behind(
    session: Session, *, workspace_id: uuid.UUID, spec_id: uuid.UUID, approved: bool
) -> SpecFacts:
    """The facts behind the approval of the spec as last saved, or that would be behind it."""
    version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
    number = version.version_number if version is not None else 0
    out = SpecFacts(version=number)
    decision = _decision(session, workspace_id, spec_id)
    if decision is not None and decision.key == _key(spec_id, number):
        changes = make_world_service(session).changes_behind(workspace_id, [decision])
        out.recorded = True
        out.shown = decision.links.get("shown")
        out.approved_at = decision.at
        out.facts = _described(
            session, workspace_id, decision.fact_ids, changes.get(decision.id, [])
        )
        return out
    if approved:
        out.waiting = (
            session.scalar(
                select(WorldDecisionDue.id).where(
                    WorldDecisionDue.workspace_id == workspace_id,
                    WorldDecisionDue.key == _key(spec_id, number),
                )
            )
            is not None
        )
        return out
    facts = facts_to_show(session, workspace_id=workspace_id, spec_id=spec_id)
    out.unavailable = facts is None
    out.facts = facts or []
    return out


def _version_of(decision: DecisionData) -> int:
    return int((decision.key or "").rpartition(":v")[2])


def _spec_of(decision: DecisionData) -> uuid.UUID:
    return uuid.UUID((decision.key or "").split(":")[1])


def _decision(session: Session, workspace_id: uuid.UUID, spec_id: uuid.UUID) -> DecisionData | None:
    """The recorded approval of the spec's newest approved version."""
    repository = make_world_service(session).repository
    decisions = repository.decisions_about(workspace_id, _key(spec_id))
    return max(decisions, key=_version_of, default=None)


def _digest(changes: Sequence[FactChange]) -> str:
    """Names these changes: another one, or a further change of the same fact, is a new name."""
    parts = sorted(f"{c.was.id}:{says(c.now) if c.now is not None else ''}" for c in changes)
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


# --- telling people -------------------------------------------------------- #


def changed_since_approval(
    session: Session, *, workspace_id: uuid.UUID, spec_id: uuid.UUID | None
) -> tuple[str, str] | None:
    """What a pull request says of the facts that changed since its spec was approved.

    With a name for exactly these changes, so that they are told once.
    """
    decision = _decision(session, workspace_id, spec_id) if spec_id is not None else None
    if decision is None:
        return None
    changes = make_world_service(session).changes_behind(workspace_id, [decision]).get(decision.id)
    if not changes:
        return None
    facts = _described(session, workspace_id, [c.was.id for c in changes], changes)
    lines = [
        f"- {_code(fact.text)} is now {_code(fact.now)}"
        if fact.now
        else f"- {_code(fact.text)} no longer stands"
        for fact in facts[:_PR_FACTS]
    ]
    if len(facts) > _PR_FACTS:
        lines.append(f"- and {len(facts) - _PR_FACTS} more, on the spec's page")
    note = "Facts behind this change's spec changed since the spec was approved:\n\n"
    return note + "\n".join(lines), _digest(changes)


def _code(words: str) -> str:
    """Untrusted words as code: no link, mention or markup of theirs takes effect."""
    line = " ".join(words.replace("`", "'").split())
    return f"`{line if len(line) <= _PR_CHARS else line[:_PR_CHARS] + '…'}`"


def inbox_items(session: Session, workspace_id: uuid.UUID, user_id: uuid.UUID) -> list[InboxItem]:
    """The specs this person approved or last wrote whose facts changed since the approval."""
    world = make_world_service(session)
    newest: dict[uuid.UUID, DecisionData] = {}
    for decision in world.repository.decisions_about(workspace_id, "spec:"):
        spec_id = _spec_of(decision)
        if spec_id not in newest or _version_of(newest[spec_id]) < _version_of(decision):
            newest[spec_id] = decision
    if not newest:
        return []
    versions = {
        (row.spec_id, row.version_number): row
        for row in session.execute(
            select(
                SpecVersion.spec_id,
                SpecVersion.version_number,
                SpecVersion.spec_key,
                SpecVersion.name,
                SpecVersion.created_by,
            ).where(SpecVersion.workspace_id == workspace_id, SpecVersion.spec_id.in_(newest))
        )
    }
    mine = {}
    for spec_id, decision in newest.items():
        version = versions.get((spec_id, _version_of(decision)))
        if version is not None and str(user_id) in (decision.actor, str(version.created_by)):
            mine[decision.id] = (decision, version)
    items = []
    for decision_id, changes in world.changes_behind(
        workspace_id, [decision for decision, _ in mine.values()]
    ).items():
        _, version = mine[decision_id]
        facts = _described(session, workspace_id, [changes[0].was.id], changes[:1])
        said = f"{facts[0].text} is now: {facts[0].now or 'nothing, it no longer stands'}"
        more = f", and {len(changes) - 1} more" if len(changes) > 1 else ""
        items.append(
            InboxItem(
                id=f"spec_fact:{version.spec_id}:{version.version_number}:{_digest(changes)}",
                kind="spec_fact_changed",
                exception=ExceptionReason.SPEC_FACT_CHANGED,
                title=f"{version.spec_key}: {version.name}",
                reason=f"A fact behind this approved spec changed. {said}{more}",
                urgency="normal",
                waiting_since=max(change.since for change in changes),
                link=f"/specs/{version.spec_key}",
            )
        )
    return items
