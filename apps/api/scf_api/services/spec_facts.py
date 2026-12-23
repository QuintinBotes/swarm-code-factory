"""The world-model facts a spec approval rests on, and what became of them (#775).

Every way to approve a spec goes through :class:`SpecApproval`: ``POST /spec/specs/{id}/approve``,
a run's ``spec`` gate, and a policy that answers that gate. The approval comes first and stands
whatever happens to the record: a ``world_decision_due`` row is written before it and deleted once
the ``world_decision`` is there, so a record that failed is tried again by :func:`settle`. Where a
gate asks for several approvals, that row keeps what each person approved on until the last one.

What a fact says comes from documents, private ones too. It is shown inside SCF as plain text and
never leaves it: a pull request gets the number of facts that changed and a link (ADR-0014).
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
from urllib.parse import quote

from pydantic import BaseModel, Field
from sqlalchemy import Row, delete, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.schemas.inbox import InboxItem
from scf_api.services.context_service import facts_about
from scf_api.services.spec_version_service import latest_version
from scf_api.services.world_service import make_world_service
from scf_api.settings import get_settings
from scf_contracts.audit import AuditEvent
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import (
    ApprovalDecision,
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
    #: Whether everyone who approved had their facts on the screen.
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
    block, and set :attr:`approved`, or :attr:`voted` when the gate waits for more approvals.
    Leaving the block records the decision, keeps the vote, or forgets it when nobody approved
    anything. Only :class:`UnknownFactsError` keeps an approval from going ahead.
    """

    def __init__(self, session: Session, workspace_id: uuid.UUID) -> None:
        self.approved = False
        self.voted = False
        #: Who approved: a member's id, or the policy that did.
        self.actor = ""
        self._session = session
        self._workspace_id = workspace_id
        self._spec_id: uuid.UUID | None = None
        self._key = ""
        self._head: dict[str, Any] = {}
        #: This approval's part of the row; none when the spec was approved before.
        self._vote: dict[str, Any] | None = None

    def begin(
        self,
        spec_id: uuid.UUID,
        *,
        actor: str = "",
        fact_ids: Sequence[uuid.UUID] | None = None,
        workflow_run_id: uuid.UUID | None = None,
        approved_before: bool = False,
    ) -> None:
        """Note that this spec is about to be approved.

        ``fact_ids`` are those the person had on the screen. Without them, what SCF would
        have shown at this moment is recorded, as not shown. A spec that was
        ``approved_before`` rests on the facts of that approval, so these are not recorded.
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
        if _is_recorded(session, workspace_id, key):
            return
        self.actor = actor
        self._spec_id, self._key = spec_id, key
        self._head = {
            "spec": version.spec_key if version is not None else str(spec_id),
            "version": number,
        }
        waiting = _due_row(session, workspace_id, key)
        if approved_before or (waiting is not None and waiting.payload.get("approved")):
            return
        shown = fact_ids is not None
        if fact_ids is None:
            try:
                fact_ids = _pick(session, version, moment)
            except Exception:
                logger.exception("could not look up the facts of spec %s", spec_id)
        self._vote = {
            "id": uuid.uuid4().hex,
            "actor": actor,
            "at": moment.isoformat(),
            "shown": shown,
            "fact_ids": None if fact_ids is None else [str(fact_id) for fact_id in fact_ids],
            "workflow_run_id": str(workflow_run_id) if workflow_run_id else None,
        }
        try:
            self._keep_vote(self._vote)
        except Exception:  # the approval goes ahead; it is recorded, or tried again, after it
            session.rollback()
            logger.exception("could not note the approval of spec %s", spec_id)

    def _keep_vote(self, vote: dict[str, Any] | None) -> dict[str, Any]:
        """Put this approval's part in the row, or take it out; the row's payload after that."""
        session, workspace_id = self._session, self._workspace_id
        assert self._spec_id is not None
        own = self._vote["id"] if self._vote is not None else None
        fresh = {**self._head, "votes": [vote] if vote is not None else []}
        row = _due_row(session, workspace_id, self._key, lock=True)
        if row is None and vote is not None:
            if _write_due(session, workspace_id, self._spec_id, self._key, fresh):
                return fresh
            row = _due_row(session, workspace_id, self._key, lock=True)
        if row is None:  # another approval recorded it, or the sweep dropped it
            return fresh
        votes = [kept for kept in row.payload["votes"] if kept["id"] != own]
        if vote is not None:
            votes.append(vote)
        payload = row.payload = {**row.payload, "votes": votes}
        if not votes:
            session.delete(row)
        session.commit()
        return payload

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
        vote = self._vote
        if vote is not None:
            cast = self.approved or self.voted
            vote = {**vote, "actor": self.actor, "cast": True} if cast else None
        try:
            if kind is not None:
                session.rollback()
            if self._vote is not None:
                payload = self._keep_vote(vote)
            else:
                waiting = _due_row(session, self._workspace_id, self._key)
                payload = dict(waiting.payload) if waiting is not None else {"votes": []}
        except Exception:  # an approval is recorded all the same, and the sweep drops the rest
            session.rollback()
            logger.exception("could not keep the approval of spec %s", self._spec_id)
            payload = {**self._head, "votes": [vote] if vote is not None else []}
        if self.approved and payload["votes"]:
            _record(session, self._workspace_id, self._spec_id, self._key, payload)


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


def _is_recorded(session: Session, workspace_id: uuid.UUID, key: str) -> bool:
    decisions = make_world_service(session).repository.decisions_about(workspace_id, key)
    return any(decision.key == key for decision in decisions)


def _due_row(
    session: Session, workspace_id: uuid.UUID, key: str, *, lock: bool = False
) -> WorldDecisionDue | None:
    row = select(WorldDecisionDue).where(
        WorldDecisionDue.workspace_id == workspace_id, WorldDecisionDue.key == key
    )
    if lock:
        row = row.with_for_update().execution_options(populate_existing=True)
    return session.scalar(row)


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
    *,
    look_up: bool = False,
) -> bool:
    """Record the decision and delete its row; a failure leaves the row for the next sweep.

    ``look_up`` the facts that could not be looked up when a person was waiting.
    """
    try:
        if _is_recorded(session, workspace_id, key):
            session.execute(_due(workspace_id, key))
            session.commit()
            return True
        votes = [vote for vote in payload["votes"] if vote.get("cast")] or payload["votes"]
        # The last one decided. Those given at another run's gate are no part of this approval.
        votes = [v for v in votes if v["workflow_run_id"] == votes[-1]["workflow_run_id"]]
        approvals = []
        for vote in votes:
            fact_ids = vote["fact_ids"]
            if fact_ids is None:
                if not look_up:
                    raise FactsTooSlowError("the facts could not be looked up")
                version = session.scalar(
                    select(SpecVersion).where(
                        SpecVersion.workspace_id == workspace_id,
                        SpecVersion.spec_id == spec_id,
                        SpecVersion.version_number == payload["version"],
                    )
                )
                picked = _pick(session, version, datetime.fromisoformat(vote["at"]))
                fact_ids = [str(fact_id) for fact_id in picked]
            approvals.append(
                {"actor": vote["actor"], "at": vote["at"], "shown": vote["shown"]}
                | {"fact_ids": fact_ids}
            )
        last = approvals[-1]
        moment = datetime.fromisoformat(last["at"])
        every_fact = dict.fromkeys(fact_id for each in approvals for fact_id in each["fact_ids"])
        decision = make_world_service(session).record_decision(
            workspace_id,
            title=f"{payload['spec']} version {payload['version']} approved",
            outcome="approved",
            actor=last["actor"],
            fact_ids=[uuid.UUID(fact_id) for fact_id in every_fact],
            links={
                "spec": payload["spec"],
                "spec_id": str(spec_id),
                "version": payload["version"],
                "shown": all(each["shown"] for each in approvals),
                #: Who approved on which of these facts, in the order they did.
                "approvals": approvals,
            },
            as_of=moment,
            at=moment,
            key=key,
        )
        person = _user_id(last["actor"])
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                action="world.decision_recorded",
                actor_id=person,
                actor_type="user" if person else "policy",
                actor_label=None if person else last["actor"],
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
    payload = {**payload, "approved": True}
    _write_due(session, workspace_id, spec_id, key, payload)
    row = _due_row(session, workspace_id, key, lock=True)
    if row is None:  # recorded by another approval meanwhile
        return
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
                recorded += _record(session, workspace_id, spec_id, key, payload, look_up=True)
            elif created_at <= now - DROP_AFTER and not _gate_waits(session, workspace_id, payload):
                session.execute(_due(workspace_id, key))
                session.commit()
    return recorded


def _gates(session: Session, workspace_id: uuid.UUID, payload: Mapping[str, Any]) -> list[Any]:
    """The ``spec`` gates of the runs these approvals were given in."""
    runs = {uuid.UUID(v["workflow_run_id"]) for v in payload["votes"] if v["workflow_run_id"]}
    return list(
        session.scalars(
            select(ApprovalRequest).where(
                ApprovalRequest.workspace_id == workspace_id,
                ApprovalRequest.workflow_run_id.in_(runs),
                ApprovalRequest.gate == ApprovalGate.SPEC,
            )
        )
    )


def _gate_waits(session: Session, workspace_id: uuid.UUID, payload: Mapping[str, Any]) -> bool:
    """Whether someone approved at a gate that still waits for another approval."""
    return any(vote.get("cast") for vote in payload["votes"]) and any(
        gate.status == ApprovalStatus.PENDING for gate in _gates(session, workspace_id, payload)
    )


def _was_approved(
    session: Session,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    payload: dict[str, Any],
    spec_root: Path,
) -> bool:
    """Whether the approval that a process did not live to confirm took place.

    Leaves the votes that are part of it, and marks those that were cast.
    """
    for gate in _gates(session, workspace_id, payload):
        if gate.status != ApprovalStatus.APPROVED:
            continue
        voters = {
            str(voter)
            for voter in session.scalars(
                select(ApprovalDecision.approver_user_id).where(
                    ApprovalDecision.workspace_id == workspace_id,
                    ApprovalDecision.approval_request_id == gate.id,
                    ApprovalDecision.decision == "approve",
                )
            )
        }
        run = str(gate.workflow_run_id)
        votes = [vote for vote in payload["votes"] if vote["workflow_run_id"] == run]
        for vote in votes:
            if not vote["actor"] and gate.resolver_user_id is None:
                # A policy's vote is written before it is known which policy decides.
                vote["actor"], vote["cast"] = gate.decision_reason or "policy", True
            elif vote["actor"] in voters:
                vote["cast"] = True
        if any(vote.get("cast") for vote in votes):
            payload["votes"] = votes
            return True
    direct = [vote for vote in payload["votes"] if not vote["workflow_run_id"]]
    version = latest_version(session, workspace_id=workspace_id, spec_id=spec_id)
    if not direct or (version is not None and version.version_number != payload["version"]):
        return False
    try:
        manifest = FileSpecEngine(root=spec_root / str(workspace_id)).read_manifest(spec_id)
    except Exception:  # gone or unreadable: nothing says it was approved
        return False
    if manifest.status in REVIEWABLE_STATUSES:
        return False
    for vote in direct:
        vote["cast"] = True
    payload["votes"] = direct
    return True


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
    # By its words: a fact that only got a relation of the vocabulary is no further change.
    parts = sorted(
        f"{c.was.id}:{says(c.now, by_phrase=True) if c.now is not None else ''}" for c in changes
    )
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
    many = f"{len(changes)} facts" if len(changes) > 1 else "A fact"
    # A removal could blank the links of an approval once (#1040); its version has the key too.
    version = latest_version(session, workspace_id=workspace_id, spec_id=_spec_of(decision))
    spec = decision.links.get("spec") or (version.spec_key if version else _spec_of(decision))
    link = f"{get_settings().public_url.rstrip('/')}{_page(str(spec))}"
    note = f"{many} behind this change's spec changed since the spec was approved: {link}"
    return note, _digest(changes)


def _page(spec_key: str) -> str:
    return f"/specs/{quote(spec_key, safe='')}"


def _approvers(approvals: Sequence[Mapping[str, Any]]) -> set[str]:
    return {str(each["actor"]) for each in approvals}


def _not_recorded(
    session: Session, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Iterator[InboxItem]:
    """The specs this person approved whose facts could not be recorded yet."""
    for row in session.scalars(
        select(WorldDecisionDue).where(
            WorldDecisionDue.workspace_id == workspace_id, WorldDecisionDue.attempts > 0
        )
    ):
        if row.payload.get("approved") and str(user_id) in _approvers(row.payload["votes"]):
            yield InboxItem(
                id=f"spec_unrecorded:{row.spec_id}:{row.payload['version']}",
                kind="spec_facts_unrecorded",
                exception=ExceptionReason.SPEC_FACTS_UNRECORDED,
                title=f"{row.payload['spec']}, version {row.payload['version']}",
                reason="You approved this spec. The facts behind the approval could not be "
                "recorded yet. The approval stands, and SCF keeps trying.",
                urgency="normal",
                waiting_since=row.created_at,
                link=_page(row.payload["spec"]),
            )


def newest_approvals(
    session: Session, workspace_id: uuid.UUID
) -> list[tuple[DecisionData, Row[Any]]]:
    """The last approval of each spec, with the version it approved: its ``spec_id``,
    ``version_number``, ``spec_key``, ``name`` and ``created_by``."""
    newest: dict[uuid.UUID, DecisionData] = {}
    repository = make_world_service(session).repository
    for decision in repository.decisions_about(workspace_id, "spec:"):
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
    return [
        (decision, version)
        for spec_id, decision in newest.items()
        if (version := versions.get((spec_id, _version_of(decision)))) is not None
    ]


def inbox_items(session: Session, workspace_id: uuid.UUID, user_id: uuid.UUID) -> list[InboxItem]:
    """What this person is told of the specs they approved or last wrote.

    That a fact changed since the approval, or that the facts could not be recorded.
    """
    items = list(_not_recorded(session, workspace_id, user_id))
    world = make_world_service(session)
    mine = {}
    for decision, version in newest_approvals(session, workspace_id):
        if str(user_id) in (
            str(version.created_by),
            *_approvers(decision.links.get("approvals") or [{"actor": decision.actor}]),
        ):
            mine[decision.id] = (decision, version)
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
                link=_page(version.spec_key),
            )
        )
    return items
