"""Accept easy suggestions without a person, for the kinds an admin switched on (#767).

Off by default, and only for facts and links. A kind can be switched on only while people
agree with SCF often enough (ADR-0021), and it switches itself off when they stop agreeing or
take back two of its decisions within a week (ADR-0005). SCF only ever accepts: whatever it
is not sure of, and one easy suggestion in ten, waits for a person as before.

Everything here works in the caller's transaction and under the workspace's name lock, so
that a decision, a reversal and the switch go one after the other, whichever worker they are in.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from scf_contracts.audit import AuditEvent
from scf_contracts.redaction import REDACTED
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models.world import REMOVED_TEXT, WorldAutoAccept, WorldFact, WorldProposal
from scf_reader.marks import UNSURE
from scf_world.governance import MIN_BOUND, MIN_DECISIONS, POLICY
from scf_world.ledger import (
    ConflictError,
    Layer,
    ProposalData,
    ProposalStatus,
    WorldValidationError,
)
from scf_world.opinions import Agreement, Question, agreement, as_suggested, opinions_on
from scf_world.table_links import TABLE_KINDS

if TYPE_CHECKING:
    from scf_world.service import WorldModelService

logger = logging.getLogger(__name__)

#: The kinds an admin can switch on. A merge, a vocabulary change and a withdrawal always
#: need a person.
AUTO_KINDS = ("fact", "link")
#: One easy suggestion in this many is left for a person, to keep measuring.
ONE_IN = 10
#: This many reversals within the window switch a kind off.
REVERSALS = 2
WINDOW = timedelta(days=7)

#: Raise the first number when what is accepted changes: it is what the decider's name tells.
_RULES = (1, AUTO_KINDS, ONE_IN, REVERSALS, WINDOW.days, MIN_DECISIONS, MIN_BOUND)
#: Who decided, in the form of ADR-0021.
DECIDER = f"{POLICY}world-auto@{hashlib.sha256(json.dumps(_RULES).encode()).hexdigest()[:12]}"

_MASKS = (REDACTED, REMOVED_TEXT, UNSURE)
_NAMES = {"fact": "facts", "link": "links"}


class _ForAPerson(Exception):
    """Accepting it would do more than add something."""


class _Sampled(Exception):
    """It could be accepted, and is one of those that a person checks."""


# --- the switch ------------------------------------------------------------- #


@dataclass(frozen=True)
class AutoAccept:
    """Whether SCF accepts one kind of suggestion by itself, and what that rests on."""

    measured: Agreement
    enabled: bool = False
    #: How many of its decisions people took back in the last week.
    reversed: int = 0
    #: When and why it switched itself off, until an admin sets it again.
    stopped_at: datetime | None = None
    stopped_why: str | None = None


def auto_accept(world: WorldModelService, workspace_id: uuid.UUID) -> list[AutoAccept]:
    """How things stand for each kind that can be switched on."""
    out = []
    for measured in agreement(world, workspace_id, kinds=AUTO_KINDS):
        row = _row(world, workspace_id, measured.kind)
        out.append(
            AutoAccept(measured)
            if row is None
            else AutoAccept(
                measured,
                enabled=row.enabled,
                reversed=_reversals(world, row),
                stopped_at=row.stopped_at,
                stopped_why=row.stopped_why,
            )
        )
    return out


def set_auto_accept(
    world: WorldModelService, workspace_id: uuid.UUID, kind: str, enabled: bool, *, actor: str
) -> None:
    """Switch one kind on, which needs the bar to be met, or off."""
    if kind not in AUTO_KINDS:
        raise WorldValidationError(f"a person always decides on a {kind}")
    world.repository.lock_names(workspace_id)
    [measured] = agreement(world, workspace_id, kinds=[kind])
    if enabled and not measured.meets_bar:
        raise ConflictError(
            f"SCF may accept {_NAMES[kind]} by itself once people agree with it at least "
            f"{MIN_BOUND:.0%} of the time, with 95% certainty, over at least {MIN_DECISIONS} "
            f"decisions; {_numbers(measured)}"
        )
    row = _row(world, workspace_id, kind)
    if row is None:
        row = WorldAutoAccept(workspace_id=workspace_id, kind=kind, enabled=False)
        world.session.add(row)
    elif row.enabled and enabled:  # the reversals so far keep counting
        return
    row.enabled, row.set_by, row.set_at = enabled, actor, world._now()
    row.stopped_at = row.stopped_why = None
    world.session.flush()


def _row(world: WorldModelService, workspace_id: uuid.UUID, kind: str) -> WorldAutoAccept | None:
    return world.session.scalar(
        select(WorldAutoAccept)
        .where(WorldAutoAccept.workspace_id == workspace_id, WorldAutoAccept.kind == kind)
        .execution_options(populate_existing=True)
    )


def _numbers(measured: Agreement) -> str:
    if measured.bound is None:
        return "so far no such decision was measured"
    return (
        f"so far they agreed on {measured.accepts_agreed} of {measured.accepts}, "
        f"which is at least {int(measured.bound * 1000) / 10:.1f}%"
    )


# --- the fuse ----------------------------------------------------------------- #


def _reversals(world: WorldModelService, row: WorldAutoAccept) -> int:
    """Those of the last week, since an admin switched the kind on."""
    since = world._now() - WINDOW
    return (
        world.session.scalar(
            select(func.count()).where(
                WorldProposal.workspace_id == row.workspace_id,
                WorldProposal.kind == row.kind,
                WorldProposal.reversed_at >= since,
                WorldProposal.reversed_at >= row.set_at,
            )
        )
        or 0
    )


def _still_on(world: WorldModelService, workspace_id: uuid.UUID, kind: str) -> Agreement | None:
    """The numbers a kind that is on rests on; switches it off when they no longer hold."""
    row = _row(world, workspace_id, kind)
    if row is None or not row.enabled:
        return None
    [measured] = agreement(world, workspace_id, kinds=[kind])
    taken_back = _reversals(world, row)
    if taken_back >= REVERSALS:
        why = f"people reversed {taken_back} of its decisions within {WINDOW.days} days"
    elif not measured.meets_bar:
        why = f"people don't agree with it often enough any more; {_numbers(measured)}"
    else:
        return measured
    row.enabled, row.stopped_at, row.stopped_why = False, world._now(), why
    world.session.flush()
    _audit(
        world,
        workspace_id,
        "auto_accept_stopped",
        target_type="workspace",
        target_id=workspace_id,
        details={"kind": kind, "reversed": taken_back, **_shown(measured)},
    )
    return None


def reversed_by_person(
    world: WorldModelService, workspace_id: uuid.UUID, proposal_ids: Iterable[uuid.UUID | None]
) -> None:
    """A person took back what came of these suggestions: count those SCF accepted itself."""
    rows = world.session.scalars(
        select(WorldProposal).where(
            WorldProposal.workspace_id == workspace_id,
            WorldProposal.id.in_({found for found in proposal_ids if found is not None}),
            WorldProposal.decided_by.startswith(POLICY),
            WorldProposal.reversed_at.is_(None),
        )
    ).all()
    for row in rows:
        row.reversed_at = world._now()
    world.session.flush()
    for kind in sorted({row.kind for row in rows}):
        _still_on(world, workspace_id, kind)


def decided_by_person(
    world: WorldModelService, workspace_id: uuid.UUID, proposal: ProposalData
) -> None:
    """A person decided: SCF was wrong about one it left as a check unless they accepted it,
    and the share they agree on may have fallen."""
    if proposal.kind not in AUTO_KINDS:
        return
    if proposal.gate.get("sampled") and not as_suggested(proposal):
        world.session.get_one(WorldProposal, proposal.id).reversed_at = world._now()
        world.session.flush()
    _still_on(world, workspace_id, proposal.kind)


# --- accepting ---------------------------------------------------------------- #


def needs_person(proposal: ProposalData, quotes: Sequence[str] = ()) -> str | None:
    """Why a person always decides on this suggestion, whatever is switched on."""
    said = proposal.payload
    if proposal.kind not in AUTO_KINDS:
        return f"a person always decides on a {proposal.kind}"
    if said.get("kind") in TABLE_KINDS:
        return "it says how a database is read"
    if said.get("linked"):
        return "these words were linked before, and what they were linked to changed"
    shown = [json.dumps(said, ensure_ascii=False, default=str), proposal.rationale, *quotes]
    if any(mask in text for text in shown for mask in _MASKS):
        return "part of it is masked or was hard to read"
    return None


def is_sampled(proposal_id: uuid.UUID) -> bool:
    """Whether a person checks this one: by its id, so that nothing in it has a say."""
    return int.from_bytes(hashlib.sha256(proposal_id.bytes).digest()[:8]) % ONE_IN == 0


def accept_if_easy(world: WorldModelService, workspace_id: uuid.UUID, question: Question) -> bool:
    """Accept the suggestion an opinion was just recorded on, if that is SCF's to do.

    Anything unexpected leaves it for a person.
    """
    world.repository.lock_names(workspace_id)
    proposal = world.get_proposal(workspace_id, question.proposal_id)
    opinion = opinions_on(world, workspace_id, [proposal.id]).get(proposal.id)
    if (
        proposal.status is not ProposalStatus.PROPOSED
        or proposal.gate.get("decision") != "auto"
        or opinion is None
        or opinion.verdict != "accept"
        or needs_person(proposal, question.quotes) is not None
    ):
        return False
    measured = _still_on(world, workspace_id, proposal.kind)
    if measured is None:
        return False
    try:
        with world.session.begin_nested():
            _accept(world, workspace_id, proposal, measured)
    except _Sampled:
        _note(world, proposal.id, sampled=True)
        return False
    except _ForAPerson:
        return False
    except Exception:
        logger.exception("could not accept suggestion %s, left for a person", proposal.id)
        return False
    return True


def _accept(
    world: WorldModelService, workspace_id: uuid.UUID, proposal: ProposalData, measured: Agreement
) -> None:
    # shortcut: compares all facts and contradictions before and after, under the lock; look at
    # those near the suggestion only once a workspace has hundreds of thousands of facts.
    held, contradicted = _stated(world, workspace_id), _contradictions(world, workspace_id)
    outcome = world.decide_proposal(workspace_id, proposal.id, decider=DECIDER, accept=True)
    if outcome.result is not None and not outcome.result.created:
        raise _ForAPerson("it is known already")  # so taking it back would not be about SCF
    if held - _stated(world, workspace_id):
        raise _ForAPerson("it ends or replaces a fact")
    if _contradictions(world, workspace_id) - contradicted:
        raise _ForAPerson("it contradicts a fact")
    if is_sampled(proposal.id):
        raise _Sampled
    _note(world, proposal.id, automatic=_shown(measured))
    _audit(
        world,
        workspace_id,
        "proposal_decided",
        target_type="world_proposal",
        target_id=proposal.id,
        details={
            "accepted": True,
            "decider_kind": "policy",
            "proposer_kind": proposal.proposer_kind.value,
            "proposer": proposal.proposer,
            "fact_id": str(outcome.fact.id) if outcome.fact is not None else None,
            "link_id": str(outcome.link.id) if outcome.link is not None else None,
            **_shown(measured),
        },
    )


def _stated(world: WorldModelService, workspace_id: uuid.UUID) -> set[uuid.UUID]:
    """The live facts that weren't worked out by a rule."""
    return set(
        world.session.scalars(
            select(WorldFact.id).where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.invalidated_at.is_(None),
                WorldFact.layer != Layer.DERIVED.value,
            )
        )
    )


def _contradictions(world: WorldModelService, workspace_id: uuid.UUID) -> set[str]:
    return {conflict.key for conflict in world.conflicts(workspace_id)}


def _shown(measured: Agreement) -> dict[str, object]:
    return {"n": measured.accepts, "agreed": measured.accepts_agreed, "bound": measured.bound}


def _note(world: WorldModelService, proposal_id: uuid.UUID, **said: object) -> None:
    row = world.session.get_one(WorldProposal, proposal_id, populate_existing=True)
    row.gate = {**row.gate, **said}
    world.session.flush()


def _audit(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    action: str,
    *,
    target_type: str,
    target_id: uuid.UUID,
    details: dict[str, object],
) -> None:
    SqlAuditWriter(world.session).emit(
        AuditEvent(
            workspace_id=workspace_id,
            action=f"world.{action}",
            actor_type="policy",
            actor_label=DECIDER,
            target_type=target_type,
            target_id=target_id,
            result="success",
            details=details,
        )
    )


__all__ = [
    "AUTO_KINDS",
    "DECIDER",
    "AutoAccept",
    "accept_if_easy",
    "auto_accept",
    "decided_by_person",
    "is_sampled",
    "needs_person",
    "reversed_by_person",
    "set_auto_accept",
]
