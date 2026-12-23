"""What if: changes a person tries on the facts, and what would follow (#783).

A scenario keeps what was changed, never what follows. That is worked out in memory each
time, with the functions the ledger itself uses, and none of it is written. So nothing in a
scenario is a fact, and no search, agent, brief or chat can find it.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched, chain
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.exc import InvalidRequestError

from scf_db.models.world import WorldFactLink, WorldScenario, WorldScenarioChange
from scf_world import linking, rules
from scf_world.conflicts import (
    Conflict,
    functional_conflicts,
    predicate_identity,
    structural_conflicts,
    value_identity,
)
from scf_world.decisions import says
from scf_world.identity import normalise_name
from scf_world.ledger import (
    ConflictError,
    DecisionData,
    EntityData,
    FactData,
    Layer,
    NotFoundError,
    ProposalData,
    ProposalStatus,
    RelationDef,
    RelationKind,
    RemovedError,
    SourceKind,
    Statement,
    WorldValidationError,
    known_by,
    normalise_phrase,
)
from scf_world.reasoning import DerivedFact, derive
from scf_world.repository import _masked
from scf_world.service import (
    StatementInput,
    WorldModelService,
    as_held,
    contradictions,
    named_among,
)
from scf_world.temporal import compute_ends
from scf_world.time import WorldBound, ensure_utc

MAX_CHANGES = 200
MAX_FACTS = 50_000
MAX_SECONDS = 30.0
#: Things looked up in one query, which takes so many ids at most.
_BATCH = 10_000

Action = Literal["add", "change", "withdraw"]


@dataclass(frozen=True)
class Change:
    """One change: a fact that is added, says something else, or is withdrawn."""

    action: Action
    fact_id: uuid.UUID | None = None
    statement: StatementInput | None = None


class _TooMuchError(Exception):
    """A scenario goes over a limit; the message says which."""


# --- keeping one ----------------------------------------------------------- #


def list_scenarios(world: WorldModelService, workspace_id: uuid.UUID) -> list[WorldScenario]:
    """The workspace's scenarios, the last changed first."""
    # shortcut: all of them at once; page them once a workspace keeps hundreds.
    return list(
        world.session.scalars(
            select(WorldScenario)
            .where(WorldScenario.workspace_id == workspace_id)
            .order_by(WorldScenario.updated_at.desc(), WorldScenario.id)
        )
    )


def get_scenario(
    world: WorldModelService, workspace_id: uuid.UUID, scenario_id: uuid.UUID
) -> WorldScenario:
    row = world.session.get(WorldScenario, scenario_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError("no such scenario")
    return row


def _locked(world: WorldModelService, scenario: WorldScenario) -> None:
    """Let a removal for good (#759) end first, then read the scenario as it left it."""
    world.repository.lock_names(scenario.workspace_id)
    try:
        world.session.refresh(scenario, with_for_update=True)
    except InvalidRequestError as exc:  # thrown away meanwhile
        raise NotFoundError("no such scenario") from exc


def changes_of(world: WorldModelService, scenario: WorldScenario) -> list[WorldScenarioChange]:
    return list(
        world.session.scalars(
            select(WorldScenarioChange)
            .where(WorldScenarioChange.scenario_id == scenario.id)
            .order_by(WorldScenarioChange.position)
            .execution_options(populate_existing=True)
        )
    )


def _name(world: WorldModelService, workspace_id: uuid.UUID, name: str) -> str:
    name = _masked(" ".join(name.split()))
    if not name:
        raise WorldValidationError("a scenario needs a name")
    if world.repository.removals(workspace_id).found_in(name):
        raise RemovedError("these words were removed for good")
    return str(name)


def _moment(as_of: datetime, now: datetime) -> datetime:
    if ensure_utc(as_of) > now:
        raise WorldValidationError("SCF can't know now what it will know later")
    return ensure_utc(as_of)


def create_scenario(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    name: str,
    at: datetime | None = None,
    as_of: datetime | None = None,
) -> WorldScenario:
    """Start from now, or from a past moment; the facts it starts from stay the same."""
    world.repository.lock_names(workspace_id)  # a removal for good (#759) ends first
    now = world._now()
    row = WorldScenario(
        workspace_id=workspace_id,
        user_id=user_id,
        name=_name(world, workspace_id, name),
        at=ensure_utc(at or now),
        as_of=_moment(as_of or now, now),
        started_at=now,
    )
    world.session.add(row)
    world.session.flush()
    return row


def edit_scenario(
    world: WorldModelService,
    scenario: WorldScenario,
    *,
    name: str | None = None,
    at: datetime | None = None,
    as_of: datetime | None = None,
) -> None:
    _locked(world, scenario)
    if name is not None:
        scenario.name = _name(world, scenario.workspace_id, name)
    scenario.at = ensure_utc(at or scenario.at)
    scenario.as_of = _moment(as_of or scenario.as_of, world._now())
    world.session.flush()


def delete_scenario(world: WorldModelService, scenario: WorldScenario) -> None:
    """Throw it away, for real: nothing of it is kept."""
    _locked(world, scenario)
    of = WorldScenarioChange
    world.session.execute(delete(of).where(of.scenario_id == scenario.id))
    world.session.delete(scenario)
    world.session.flush()


def set_changes(
    world: WorldModelService, scenario: WorldScenario, changes: Sequence[Change]
) -> list[WorldScenarioChange]:
    """Replace the changes. What could never be a fact is refused here."""
    workspace_id = scenario.workspace_id
    _locked(world, scenario)
    if len(changes) > MAX_CHANGES:
        raise WorldValidationError(f"a scenario has at most {MAX_CHANGES} changes")
    named = [change.fact_id for change in changes if change.fact_id is not None]
    if len(set(named)) < len(named):
        raise WorldValidationError("a scenario changes or withdraws a fact once")
    facts = world.repository.facts_by_ids(workspace_id, named)
    for change in changes:
        if (change.fact_id is None) != (change.action == "add") or (
            (change.statement is None) != (change.action == "withdraw")
        ):
            raise WorldValidationError(
                "adding takes a statement, withdrawing a fact, and changing both"
            )
        if change.fact_id is not None:
            fact = facts.get(change.fact_id)
            if fact is None:
                raise NotFoundError(f"no fact {change.fact_id}")
            if fact.removed_at is not None:
                raise RemovedError("this fact was removed for good")
            if fact.layer is Layer.DERIVED:
                raise WorldValidationError(
                    "this fact was worked out; change the facts it follows from"
                )
        if change.statement is not None:
            world.refuse_removed(workspace_id, change.statement)
            _said(world, workspace_id, change.statement, lambda name, kind: uuid.uuid4())
    of = WorldScenarioChange
    world.session.execute(delete(of).where(of.scenario_id == scenario.id))
    world.session.add_all(
        of(
            workspace_id=workspace_id,
            scenario_id=scenario.id,
            position=position,
            action=change.action,
            fact_id=change.fact_id,
            payload=_masked(change.statement.to_payload()) if change.statement else {},
        )
        for position, change in enumerate(changes)
    )
    scenario.updated_at = world._now()
    world.session.flush()
    return changes_of(world, scenario)


def _said(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    inp: StatementInput,
    named: Callable[[str, str | None], uuid.UUID],
) -> Statement:
    """What a change says, checked as a fact is, and as its relation has it."""
    if inp.layer is Layer.DERIVED:
        raise WorldValidationError("a worked-out fact can't be stated")
    return world._fitted(workspace_id, world._statement_of(workspace_id, inp, named))[0]


# --- working it out -------------------------------------------------------- #


@dataclass(frozen=True)
class Consequence:
    """A fact that would be there, or would go."""

    fact: FactData
    #: The rule that gives it, and the facts it follows from; none when it was stated.
    rule: str | None = None
    because: tuple[FactData, ...] = ()


@dataclass(frozen=True)
class Outcome:
    """What differs from the facts as they are. Empty when ``refused`` says why."""

    added: tuple[Consequence, ...] = ()
    gone: tuple[Consequence, ...] = ()
    #: Contradictions that are not there without the scenario, each with its facts.
    conflicts: tuple[tuple[Conflict, tuple[FactData, ...]], ...] = ()
    #: The things the changes are about.
    about: tuple[uuid.UUID, ...] = ()
    #: The decisions that rest on a fact it changes or takes away.
    decisions: tuple[DecisionData, ...] = ()
    #: What could not be worked out; the rest is shown.
    problems: tuple[str, ...] = ()
    #: The limit it goes over.
    refused: str | None = None
    things: Mapping[uuid.UUID, EntityData] = field(default_factory=dict)


@dataclass
class _Run:
    """The facts of one side, about merged things as one, and all that follows from them."""

    facts: list[FactData]
    derived: list[DerivedFact]
    conflicts: list[Conflict]
    #: What the rules could not give, by the name of the rule or the relation.
    problems: dict[str, str]


@dataclass
class _Laid:
    """The facts with the changes laid over them."""

    facts: dict[uuid.UUID, FactData]
    things: dict[uuid.UUID, EntityData]
    #: The facts the changes themselves state, and those they take away.
    stated: set[uuid.UUID] = field(default_factory=set)
    named: set[uuid.UUID] = field(default_factory=set)
    dropped: dict[uuid.UUID, FactData] = field(default_factory=dict)
    about: set[uuid.UUID] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)


def work_out(
    world: WorldModelService,
    scenario: WorldScenario,
    *,
    decisions: Sequence[DecisionData] = (),
    clock: Callable[[], float] = time.monotonic,
) -> Outcome:
    """What the scenario adds, takes away and contradicts, from its moment on.

    It writes nothing. Over a limit it says which, and gives no half result.
    """
    end = clock() + MAX_SECONDS

    def tick() -> float:
        if (now := clock()) > end:
            raise _TooMuchError(f"This took longer than {MAX_SECONDS:.0f} seconds to work out.")
        return now

    try:
        return _work_out(world, scenario, decisions, tick)
    except _TooMuchError as exc:
        return Outcome(refused=str(exc))


def _work_out(
    world: WorldModelService,
    scenario: WorldScenario,
    decisions: Sequence[DecisionData],
    tick: Callable[[], float],
) -> Outcome:
    workspace_id, repo = scenario.workspace_id, world.repository
    at, as_of = ensure_utc(scenario.at), ensure_utc(scenario.as_of)
    if repo.count_stated(workspace_id, as_of=as_of) > MAX_FACTS:
        raise _TooMuchError(f"The world model has more than {MAX_FACTS:,} facts at that moment.")
    stated = {
        fact.id: known_by(fact, as_of)
        for fact in repo.group_facts(workspace_id, as_of=as_of)
        if fact.layer is not Layer.DERIVED and fact.removed_at is None
    }
    laid = _lay_over(world, scenario, stated, tick)
    every = world._merged_view(
        workspace_id, [*chain(stated.values(), laid.facts.values())], as_of=as_of
    )
    ends = {end for fact in every for end in _ends(fact)}
    things: dict[uuid.UUID, EntityData] = {}
    for ids in batched(ends, _BATCH, strict=False):
        things |= repo.entities_by_ids(workspace_id, ids, as_of=as_of)
    before = _follow(world, workspace_id, stated.values(), things, {}, as_of, tick)
    after = _follow(
        world, workspace_id, laid.facts.values(), things | laid.things, laid.things, as_of, tick
    )
    things |= laid.things

    unsure = before.problems | after.problems
    rule_of = {item.id: item.rule for item in (*before.derived, *after.derived)}

    def sure(fact: FactData) -> bool:
        """Not when its rule gave nothing on one side: then nobody knows what differs."""
        rule = rule_of.get(fact.id)
        return rule is None or not {rule, fact.predicate_key} & set(unsure)

    was = {says(fact): fact for fact in before.facts}
    now = {says(fact): fact for fact in after.facts}
    dropped = world._merged_view(workspace_id, [*laid.dropped.values()], as_of=as_of)
    gone = [f for key, f in was.items() if key not in now and f.id not in laid.dropped and sure(f)]
    # What only a link gave goes with the words it was from: that is a consequence too.
    gone += [f for f in dropped if f.id not in laid.named and says(f) not in now]
    added = [f for key, f in now.items() if key not in was and f.id not in laid.stated and sure(f)]

    known = {
        side: {fact.id: fact for fact in run.facts} for side, run in enumerate((before, after))
    }
    # A fact that only got other dates stands for the one it was: the same contradiction isn't new.
    left = {_claim(fact): fact.id for fact in before.facts if fact.id not in known[1]}

    def was_there(conflict: Conflict) -> bool:
        tick()
        ids = tuple(
            i if i in known[0] else left.get(_claim(known[1][i]), i) for i in conflict.fact_ids
        )
        return replace(conflict, fact_ids=ids).key in already

    already = set()
    for conflict in before.conflicts:
        tick()
        already.add(conflict.key)
    conflicts = [
        (conflict, tuple(known[1][fact_id] for fact_id in conflict.fact_ids))
        for conflict in after.conflicts
        if not was_there(conflict)
    ]
    return Outcome(
        added=_consequences(added, after, known[1], at),
        gone=_consequences(gone, before, known[0], at),
        conflicts=tuple(item for item in conflicts if all(_counts(f, at) for f in item[1])),
        about=tuple(sorted(laid.about, key=str)),
        decisions=_resting(world, workspace_id, decisions, [*gone, *dropped], as_of),
        problems=(
            *laid.problems,
            *(
                f"The rule {key.removeprefix(rules.PREFIX)!r} is left out: {why}."
                if key.startswith(rules.PREFIX)
                else f"What follows for {key!r} is left out: {why}."
                for key, why in sorted(unsure.items())
            ),
        ),
        things=things,
    )


def _ends(said: FactData | Statement) -> set[uuid.UUID]:
    """The things that ``said`` is about."""
    return {end for end in (said.subject_id, said.object_id) if end is not None}


def _claim(fact: FactData) -> tuple[object, ...]:
    """What ``fact`` says, but for its dates."""
    return fact.subject_id, predicate_identity(fact), value_identity(fact), fact.mood


def _counts(fact: FactData, at: datetime) -> bool:
    """Whether it can still be so at the scenario's moment, or later."""
    return fact.valid_to is None or ensure_utc(fact.valid_to) > at


def _consequences(
    facts: Iterable[FactData], run: _Run, known: Mapping[uuid.UUID, FactData], at: datetime
) -> tuple[Consequence, ...]:
    proofs = {item.id: item for item in run.derived}
    found = []
    for fact in facts:
        if not _counts(fact, at):
            continue
        proof = proofs.get(fact.id)
        because = tuple(known[i] for i in proof.premise_ids if i in known) if proof else ()
        found.append(Consequence(fact, proof.rule if proof else None, because))
    return tuple(found)


def _follow(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    facts: Iterable[FactData],
    things: Mapping[uuid.UUID, EntityData],
    new: Mapping[uuid.UUID, EntityData],
    as_of: datetime,
    tick: Callable[[], float],
) -> _Run:
    """All that follows from ``facts``: ends, the vocabulary, people's rules, contradictions."""
    relations = world._relations_map(workspace_id)
    merged = world._merged_view(workspace_id, [*facts], as_of=as_of)
    held = _ended(merged, relations, tick)
    typed = [fact for fact in held if fact.layer is Layer.TYPED]
    derived, violations, capped = derive(typed, relations, tick=tick)
    given = rules.apply_rules(
        world,
        workspace_id,
        derived,
        now=as_of,
        facts=typed,
        kinds={i: thing.type_key for i, thing in new.items() if thing.type_key is not None},
        clock=tick,
    )
    derived = [*derived, *given.derived]
    every = [*held, *(rules._as_fact(item, as_of) for item in derived)]
    tick()
    ruled_out = [
        *functional_conflicts(every, relations, tick=tick),
        *structural_conflicts(
            every,
            relations,
            world._classes_map(workspace_id),
            kinds={i: thing.type_key for i, thing in things.items()},
            said=linking.kinds_said(world, workspace_id, every),
            tick=tick,
        ),
    ]
    tick()
    return _Run(
        facts=every,
        derived=derived,
        conflicts=contradictions(
            held, relations, ruled_out=ruled_out, violations=violations, tick=tick
        ),
        problems={f"{rules.PREFIX}{key}": why for key, why in given.problems.items()}
        | dict.fromkeys(capped, "too much follows for it"),
    )


def _ended(
    facts: Sequence[FactData], relations: Mapping[str, RelationDef], tick: Callable[[], float]
) -> list[FactData]:
    """``facts``, each ended where its one-value relation has a later one, as the ledger does."""
    by_relation: dict[str, list[FactData]] = {}
    for fact in facts:
        by_relation.setdefault(fact.predicate_key or "", []).append(fact)
    ends: dict[uuid.UUID, WorldBound] = {}
    for key, group in by_relation.items():
        relation = relations.get(key)
        if relation is None or relation.kind is not RelationKind.STATE:
            continue
        sides: list[Literal["subject", "object"]] = []
        if relation.functional:
            sides.append("subject")
        if relation.inverse_functional:
            sides.append("object")
        tick()
        ends |= {c.fact_id: c.new_valid_to for c in compute_ends(group, sides=sides, tick=tick)[0]}
    return [
        replace(
            fact,
            valid_to=end.instant,
            valid_to_precision=end.precision,
            end_derived=not end.is_unknown,
            end_after_period=end.end_after_period,
        )
        if (end := ends.get(fact.id)) is not None
        else fact
        for fact in facts
    ]


def _lay_over(
    world: WorldModelService,
    scenario: WorldScenario,
    stated: Mapping[uuid.UUID, FactData],
    tick: Callable[[], float],
) -> _Laid:
    """The facts with the changes made to them, in memory."""
    workspace_id, as_of = scenario.workspace_id, ensure_utc(scenario.as_of)
    laid = _Laid(dict(stated), {})
    changes = changes_of(world, scenario)
    if not changes:
        return laid
    named = _named(world, scenario, laid.things)
    meanings = linking.meanings(world, workspace_id)
    relations = world._relations_map(workspace_id)
    of = WorldFactLink
    links = (
        world.session.execute(
            select(of.open_fact_id, of.typed_fact_id).where(of.workspace_id == workspace_id)
        )
        .tuples()
        .all()
    )
    from_words, words_of = _pairs(links), _pairs((given, said) for said, given in links)

    for number, change in enumerate(changes, 1):
        tick()
        if change.action != "withdraw" and not change.payload:
            laid.problems.append(f"Change {number} is left out: its words were removed for good.")
            continue
        if change.fact_id is not None and change.fact_id not in stated:
            laid.problems.append(
                f"Change {number} is left out: SCF didn't know this fact at the moment the "
                "scenario starts from."
            )
            continue
        fact = None
        if change.action != "withdraw":
            try:
                statement = _said(
                    world, workspace_id, StatementInput.from_payload(change.payload), named
                )
            except (WorldValidationError, NotFoundError) as exc:  # the vocabulary changed since
                laid.problems.append(f"Change {number} is left out: {exc}.")
                continue
            laid.about |= _ends(statement)
            fact = as_held(statement, uuid.uuid5(change.id, "fact"), now=as_of)
        if change.fact_id is not None:
            # As when it is withdrawn for real: the words that a link gave it from go too.
            words = {change.fact_id, *words_of.get(change.fact_id, ())}
            laid.named |= words
            laid.about |= _ends(stated[change.fact_id])
            _drop(world, workspace_id, laid, words, from_words, words_of)
        if fact is not None:
            laid.facts[fact.id] = fact
            laid.stated.add(fact.id)
            meant = meanings.get(normalise_phrase(fact.phrase))
            if fact.predicate_key is None and meant is not None and meant[0] in relations:
                twin = linking._in_vocabulary(fact, relations[meant[0]], inverse=meant[1])
                if twin is not None:
                    try:
                        twin, _ = world._fitted(workspace_id, twin)
                    except WorldValidationError:
                        continue  # a target the relation doesn't take
                    given = as_held(twin, uuid.uuid5(change.id, "given"), now=as_of)
                    laid.facts[given.id] = given
    return laid


def _pairs(links: Iterable[tuple[uuid.UUID, uuid.UUID]]) -> dict[uuid.UUID, set[uuid.UUID]]:
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for one, other in links:
        out.setdefault(one, set()).add(other)
    return out


def _drop(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    laid: _Laid,
    fact_ids: set[uuid.UUID],
    from_words: Mapping[uuid.UUID, set[uuid.UUID]],
    words_of: Mapping[uuid.UUID, set[uuid.UUID]],
) -> None:
    """Take facts away, and what a link gave from them and nothing else states."""
    given = {typed for fact_id in fact_ids for typed in from_words.get(fact_id, ())}
    for fact_id in fact_ids & set(laid.facts):
        laid.dropped[fact_id] = laid.facts.pop(fact_id)
    left = [
        fact_id
        for fact_id in given & set(laid.facts)
        if laid.facts[fact_id].source_kind is SourceKind.RULE
        and not words_of[fact_id] & set(laid.facts)
    ]
    stated = world.repository.evidence_for(workspace_id, left)
    for fact_id in left:
        if fact_id not in stated:
            laid.dropped[fact_id] = laid.facts.pop(fact_id)


def _named(
    world: WorldModelService, scenario: WorldScenario, things: dict[uuid.UUID, EntityData]
) -> Callable[[str, str | None], uuid.UUID]:
    """Finds the thing of a name as the ledger does, and else makes it up in ``things``."""
    workspace_id = scenario.workspace_id
    classes = world._classes_map(workspace_id)
    there: list[tuple[EntityData, list[str]]] | None = None

    def named(name: str, kind: str | None) -> uuid.UUID:
        nonlocal there
        if there is None:
            there = world._nameable(workspace_id, now=world._now())
        thing = named_among(there, name, type_key=kind, classes=classes)
        if thing is None:
            thing = EntityData(
                id=uuid.uuid5(scenario.id, normalise_name(name) or name),
                label=name,
                type_key=kind,
                type_source=None,
                described=False,
                described_in=None,
                created_at=scenario.started_at,
            )
            things[thing.id] = thing
            there.append((thing, [name]))
        elif kind is not None and thing.type_key is None:
            # Stating its kind would give it that one.
            typed = things[thing.id] = replace(thing, type_key=kind)
            there = [(typed if t.id == typed.id else t, names) for t, names in there]
        return thing.id

    return named


# --- what it touches ------------------------------------------------------- #


def _resting(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    decisions: Sequence[DecisionData],
    moved: Sequence[FactData],
    as_of: datetime,
) -> tuple[DecisionData, ...]:
    """The ``decisions`` that rest on one of ``moved``, or on another version of it."""
    held = {fact_id for decision in decisions for fact_id in decision.fact_ids}
    rows = world.repository.facts_by_ids(workspace_id, list(held))
    merged = world._merged_view(workspace_id, list(rows.values()), as_of=as_of)
    first = _first_versions(world, workspace_id, held | {fact.id for fact in moved})
    versions = {first[fact.id] for fact in moved}
    said = {says(fact) for fact in moved}
    touched = {f.id for f in merged if first[f.id] in versions or says(f) in said}
    return tuple(d for d in decisions if not touched.isdisjoint(d.fact_ids))


def _first_versions(
    world: WorldModelService, workspace_id: uuid.UUID, fact_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The first version of each fact."""
    first = {fact_id: fact_id for fact_id in fact_ids}
    while True:
        rows = world.repository.facts_by_ids(workspace_id, list(set(first.values())))
        before = {
            fact_id: row.supersedes_id
            for fact_id, version in first.items()
            if (row := rows.get(version)) is not None and row.supersedes_id is not None
        }
        if not before:
            return first
        first |= before


# --- for real -------------------------------------------------------------- #


def suggest(
    world: WorldModelService, scenario: WorldScenario, *, proposer: str
) -> list[ProposalData]:
    """Suggest every change as a person would by hand; somebody else decides on each.

    A fact that is changed gives two: the new one, and to withdraw the old. What already waits
    is not suggested again.
    """
    workspace_id = scenario.workspace_id
    _locked(world, scenario)
    waiting = world.list_proposals(
        workspace_id, status=ProposalStatus.PROPOSED, kinds=("fact", "withdraw"), limit=None
    )
    asked = {str(p.payload.get("identity")) for p in waiting if p.kind == "fact"}
    going = {p.fact_id for p in waiting if p.kind == "withdraw"}
    why = f'From the scenario "{scenario.name}".'
    made = []
    for change in changes_of(world, scenario):
        if change.payload:
            inp = StatementInput.from_payload(change.payload)
            if inp.identity() not in asked:
                asked.add(inp.identity())
                made.append(
                    world.create_proposal(
                        workspace_id,
                        inp,
                        proposer_kind=SourceKind.PERSON,
                        proposer=proposer,
                        rationale=why,
                    )
                )
        elif change.action != "withdraw":
            continue  # its words were removed for good
        if change.fact_id is None:
            continue
        # The version that stands now, whatever rewrote it since.
        fact = world._live_version(workspace_id, world.get_fact(workspace_id, change.fact_id))
        if fact.is_live and fact.id not in going:
            going.add(fact.id)
            made.append(
                world.suggest_withdrawal(
                    workspace_id,
                    fact.id,
                    proposer_kind=SourceKind.PERSON,
                    proposer=proposer,
                    rationale=why,
                )
            )
    if not made:
        raise ConflictError("nothing is left to suggest: all of it waits already, or is gone")
    return made


__all__ = [
    "MAX_CHANGES",
    "MAX_FACTS",
    "MAX_SECONDS",
    "Change",
    "Consequence",
    "Outcome",
    "changes_of",
    "create_scenario",
    "delete_scenario",
    "edit_scenario",
    "get_scenario",
    "list_scenarios",
    "set_changes",
    "suggest",
    "work_out",
]
