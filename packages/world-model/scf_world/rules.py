"""People's own rules: what follows for things of a kind when conditions hold (#770).

A rule is data. Its fields come from the vocabulary and its values are compared, so nothing
in it is ever run. ``evaluate`` is pure; the functions that take a ``world`` keep the rules
and feed them its facts.

A value that can't be compared (unread, or in another currency), or a fact known only from
a later day, leaves a thing out: SCF can't tell, and doesn't guess.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select

from scf_contracts.conditions import Condition, ConditionGroup, ConditionOp, evaluate_condition
from scf_db.models.world import WorldRule
from scf_world.identity import ancestors
from scf_world.jobs import note_change
from scf_world.ledger import (
    KNOWN_AS_KEY,
    LABEL_KEY,
    ClassDef,
    ConflictError,
    EntityData,
    FactData,
    Layer,
    Mood,
    NotFoundError,
    RelationDef,
    RelationKind,
    SourceKind,
    WorldValidationError,
    normalise_value,
    validate_key,
    value_key,
)
from scf_world.reasoning import DerivedFact
from scf_world.time import WorldBound, ensure_utc, holds_at, intervals_overlap
from scf_world.values import ValueType, amount

if TYPE_CHECKING:
    from scf_world.service import WorldModelService

#: A proof's rule, before the key of one of these.
PREFIX = "rule:"
MAX_THINGS = 10_000
MAX_SECONDS = 30.0
_MAX_CONDITIONS = 50
_MAX_NESTING = 5
_EARLIEST = datetime.min.replace(tzinfo=UTC)
_NAMESPACE = uuid.UUID("8f1cf0a4-5b0b-4d0c-9c1e-7f2a7d6f9b11")


class RuleThen(BaseModel):
    """What follows: a label, or a value of a relation."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=100)
    relation: str | None = Field(default=None, max_length=40)
    value: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _one_result(self) -> RuleThen:
        if (self.label is None) == (self.relation is None) or (
            (self.relation is None) != (self.value is None)
        ):
            raise ValueError("a rule gives either a label, or a relation and its value")
        return self

    @property
    def said(self) -> tuple[str, str]:
        """The relation and the value of the facts it gives."""
        return self.relation or LABEL_KEY, " ".join((self.label or self.value or "").split())


class RuleDefinition(BaseModel):
    """``when`` a thing of the kind meets the conditions, ``then`` this is so."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kind: str = Field(alias="class", max_length=40)
    when: ConditionGroup
    then: RuleThen
    include_plans: bool = False


@dataclass(frozen=True)
class Rule:
    key: str
    definition: RuleDefinition


@dataclass(frozen=True)
class Match:
    """A thing that meets a rule, and the facts that made it so."""

    rule: str
    thing_id: uuid.UUID
    facts: tuple[FactData, ...]


@dataclass(frozen=True)
class RuleMatches:
    matches: tuple[Match, ...] = ()
    #: Things that nobody can say it of.
    unclear: int = 0
    #: Why there are no matches: a limit, or a rule that no longer fits the vocabulary.
    problem: str | None = None


# --- what a rule may say ------------------------------------------------------- #

type _Kind = Literal["thing", "text", "choice", "boolean", "number", "amount", "date"]

_NONE_OPS = {ConditionOp.IS_NULL, ConditionOp.IS_NOT_NULL}
_SAME_OPS = _NONE_OPS | {ConditionOp.EQ, ConditionOp.NE, ConditionOp.IN, ConditionOp.NOT_IN}
_TEXT_OPS = _SAME_OPS | {ConditionOp.CONTAINS, ConditionOp.NOT_CONTAINS}
_ORDER_OPS = _SAME_OPS | {ConditionOp.LT, ConditionOp.LTE, ConditionOp.GT, ConditionOp.GTE}
_OPS: Mapping[_Kind, set[ConditionOp]] = {
    "thing": _SAME_OPS,
    "text": _TEXT_OPS,
    "choice": _SAME_OPS,
    "boolean": _NONE_OPS | {ConditionOp.EQ, ConditionOp.NE},
    "number": _ORDER_OPS,
    "amount": _ORDER_OPS,
    "date": _ORDER_OPS,
}
#: A thing can have several values: "is not" means that none of them is.
_NOT = {
    ConditionOp.NE: ConditionOp.EQ,
    ConditionOp.NOT_IN: ConditionOp.IN,
    ConditionOp.NOT_CONTAINS: ConditionOp.CONTAINS,
}
_PARTS: Mapping[str, set[_Kind]] = {
    "count": {"thing", "text", "choice", "boolean", "number", "amount", "date"},
    "sum": {"number", "amount"},
    "min": {"number", "amount", "date"},
    "max": {"number", "amount", "date"},
    "first": {"thing", "text", "choice", "boolean", "number", "amount", "date"},
    "last": {"thing", "text", "choice", "boolean", "number", "amount", "date"},
}


class _CantTellError(Exception):
    """Whether a condition holds, nobody knows."""


@dataclass(frozen=True)
class _Test:
    """A condition with its field and value looked up."""

    relation: RelationDef
    part: str | None
    kind: _Kind
    op: ConditionOp
    operand: Any
    #: Of an amount: the one unit that is compared.
    unit: str | None = None


def _kind_of(relation: RelationDef) -> _Kind:
    if relation.range_class not in (None, "value"):
        return "thing"
    kinds: Mapping[ValueType, _Kind] = {
        ValueType.TEXT: "text",
        ValueType.NUMBER: "number",
        ValueType.AMOUNT: "amount",
        ValueType.DATE: "date",
        ValueType.BOOLEAN: "boolean",
        ValueType.CHOICE: "choice",
    }
    return kinds[relation.value_type]


def _tested(condition: Condition, relations: Mapping[str, RelationDef]) -> _Test:
    """``condition`` made ready to be compared, or refused with the reason."""
    name, dot, part = condition.field.partition(".")
    relation, op = relations.get(name), condition.op
    if relation is None:
        raise WorldValidationError(f"unknown relation {name!r} in the field {condition.field!r}")
    kind = _kind_of(relation)
    if dot and part not in _PARTS:
        raise WorldValidationError(f"unknown field {condition.field!r}: use {', '.join(_PARTS)}")
    if dot and kind not in _PARTS[part]:
        raise WorldValidationError(f"{condition.field!r} needs numbers, and {name!r} has {kind}")
    if part == "count":
        kind = "number"
    if op not in _OPS[kind]:
        raise WorldValidationError(f"{op.value!r} does not work on {condition.field!r} ({kind})")
    if op in _NONE_OPS:
        return _Test(relation, part or None, kind, op, None)
    many = op in (ConditionOp.IN, ConditionOp.NOT_IN)
    given = condition.value if many else [condition.value]
    if not isinstance(given, list) or not 1 <= len(given) <= 100:
        raise WorldValidationError(f"{op.value!r} needs a list of 1 to 100 values")
    read = [_operand(condition.field, kind, relation, value) for value in given]
    units = {unit for unit, _ in read}
    if len(units) > 1:
        raise WorldValidationError(f"{condition.field!r} is compared with more than one unit")
    values = [value for _, value in read]
    return _Test(relation, part or None, kind, op, values if many else values[0], next(iter(units)))


def _operand(field_: str, kind: _Kind, relation: RelationDef, value: Any) -> tuple[str | None, Any]:
    """The unit and the value to compare with."""
    if isinstance(value, bool):
        if kind == "boolean":
            return None, value
    elif isinstance(value, int | float):
        number = Decimal(str(value))
        if kind == "number" and number.is_finite():
            return None, number
        if kind == "amount" and number.is_finite():
            if relation.value_unit is None:
                raise WorldValidationError(f"{field_!r} needs a unit, such as '10 kg'")
            norm = amount(number, relation.value_unit)
            return norm["unit"], Decimal(norm["n"])
    elif isinstance(value, str) and 0 < len(value) <= 500:
        if kind == "text":
            return None, normalise_value(value)
        if kind == "thing":
            try:
                return None, str(uuid.UUID(value))
            except ValueError:
                raise WorldValidationError(f"{field_!r} is compared with a thing's id") from None
        meant = relation.read(value) if kind != "number" else None
        if meant is not None and meant["type"] == kind:
            return meant.get("unit"), _meant(meant)
    article = "an" if kind == "amount" else "a"
    raise WorldValidationError(f"{field_!r} needs {article} {kind}, not {value!r}")


def _meant(norm: Mapping[str, Any]) -> Any:
    match norm["type"]:
        case "number" | "amount":
            return Decimal(norm["n"])
        case "date":
            # shortcut: a year or a month counts as its first day; compare periods if people
            # write rules about dates that are no more exact.
            return date.fromisoformat(f"{norm['d']}-01-01"[:10])
        case "boolean":
            return norm["b"]
        case _:
            return normalise_value(norm["c"])


def _conditions(group: ConditionGroup, depth: int = 1) -> Iterator[Condition]:
    if depth > _MAX_NESTING:
        raise WorldValidationError(f"conditions can be at most {_MAX_NESTING} groups deep")
    if not group.conditions and not group.groups:
        raise WorldValidationError("a group needs at least one condition")
    yield from group.conditions
    for inner in group.groups:
        yield from _conditions(inner, depth + 1)


def _reads(definition: RuleDefinition) -> Iterator[tuple[str, set[str] | None]]:
    """Each relation a rule looks at, and at which values; ``None`` for any."""
    for condition in _conditions(definition.when):
        name, _, part = condition.field.partition(".")
        given = condition.value if isinstance(condition.value, list) else [condition.value]
        # Only labels: other values can be written in more than one way.
        exact = name == LABEL_KEY and not part and condition.op in _SAME_OPS - _NONE_OPS
        yield name, {normalise_value(str(value)) for value in given} if exact else None


def _feeds(one: Rule, other: Rule) -> bool:
    """Whether what ``one`` gives can decide ``other``."""
    relation, value = one.definition.then.said
    return any(
        name == relation and (values is None or normalise_value(value) in values)
        for name, values in _reads(other.definition)
    )


def in_order(rules: Sequence[Rule]) -> tuple[list[Rule], list[Rule]]:
    """``rules`` with each after those that feed it, and those that feed each other."""
    left, ordered = sorted(rules, key=lambda rule: rule.key), list[Rule]()
    while ready := [rule for rule in left if not any(_feeds(other, rule) for other in left)]:
        ordered += ready
        left = [rule for rule in left if rule not in ready]
    return ordered, left


def check(
    rule: Rule,
    others: Sequence[Rule],
    relations: Mapping[str, RelationDef],
    classes: Mapping[str, ClassDef],
) -> None:
    """Refuse a rule that can't work, with the reason."""
    definition = rule.definition
    if definition.kind not in classes:
        raise WorldValidationError(f"unknown class {definition.kind!r}")
    conditions = list(_conditions(definition.when))
    if len(conditions) > _MAX_CONDITIONS:
        raise WorldValidationError(f"a rule has at most {_MAX_CONDITIONS} conditions")
    for condition in conditions:
        _tested(condition, relations)
    key, value = definition.then.said
    relation = relations.get(key)
    if relation is None or key == KNOWN_AS_KEY:
        raise WorldValidationError(f"a rule can't give a value of {key!r}")
    if relation.range_class not in (None, "value") or relation.kind is RelationKind.EVENT:
        raise WorldValidationError(f"{key!r} takes a thing or an event, not a value")
    if not value:
        raise WorldValidationError("what a rule gives needs words")
    if (norm := relation.read(value)) is not None and norm["type"] == "unread":
        raise WorldValidationError(f"{value!r} is no {relation.value_type.value} for {key!r}")
    _, circle = in_order([rule, *(other for other in others if other.key != rule.key)])
    if rule in circle:
        names = sorted(other.key for other in circle if other != rule)
        through = f" through {', '.join(names)}" if names else ""
        raise WorldValidationError(f"what this rule gives would decide it itself{through}")


# --- whether a thing meets it --------------------------------------------------- #


def _value_of(fact: FactData, test: _Test) -> Any:
    if test.kind in ("thing", "text"):
        return str(fact.object_id) if fact.object_id else normalise_value(fact.value or "")
    norm = fact.value_norm
    if norm is None or norm["type"] != test.kind or norm.get("unit") != test.unit:
        raise _CantTellError
    return _meant(norm)


def _compare(op: ConditionOp, actual: Any, operand: Any) -> bool:
    condition = Condition(field="it", op=op, value=operand)
    return evaluate_condition(
        ConditionGroup(conditions=[condition]), {"it": actual}, field_whitelist=frozenset({"it"})
    )


def _since(fact: FactData) -> datetime | None:
    since = fact.valid_from or fact.known_on
    return ensure_utc(since) if since is not None else None


def _meets(test: _Test, facts: Sequence[FactData]) -> tuple[bool, Sequence[FactData]]:
    """Whether the thing's ``facts`` of the relation pass, and the ones that made it so."""
    if test.op in _NONE_OPS:
        return bool(facts) == (test.op is ConditionOp.IS_NOT_NULL), facts
    if test.part is None:
        positive, passed, unclear = _NOT.get(test.op, test.op), [], False
        for fact in facts:
            try:
                if _compare(positive, _value_of(fact, test), test.operand):
                    passed.append(fact)
            except _CantTellError:
                unclear = True
        if unclear and not passed:
            raise _CantTellError
        return bool(passed) == (positive is test.op), passed if positive is test.op else ()
    if test.part == "count":
        said = {fact.object_id or value_key(fact.value, fact.value_norm) for fact in facts}
        return _compare(test.op, Decimal(len(said)), test.operand), facts
    if test.part in ("first", "last"):
        dated = sorted(facts, key=lambda f: (_since(f) or _EARLIEST, f.recorded_at, str(f.id)))
        facts = dated[:1] if test.part == "first" else dated[-1:]
    values = [_value_of(fact, test) for fact in facts]
    actual: Any
    if test.part == "sum":
        actual = sum(values, Decimal(0))
    elif not values:
        actual = None
    else:
        actual = min(values) if test.part == "min" else max(values)
    return _compare(test.op, actual, test.operand), facts


def _holds(
    group: ConditionGroup, tests: Mapping[int, _Test], facts: Mapping[str, Sequence[FactData]]
) -> tuple[bool, list[FactData]]:
    """Whether a thing's ``facts``, by relation, meet the group, and the ones that did."""
    results = [
        *(_meets(tests[id(c)], facts.get(tests[id(c)].relation.key, ())) for c in group.conditions),
        *(_holds(inner, tests, facts) for inner in group.groups),
    ]
    used = [fact for met, made in results if met for fact in made]
    match group.match:
        case "all":
            return all(met for met, _ in results), used
        case "any":
            return any(met for met, _ in results), used
        case "none":
            return not any(met for met, _ in results), []


class _Prepared:
    """A checked rule, ready to be asked about one thing after another."""

    def __init__(self, rule: Rule, relations: Mapping[str, RelationDef]) -> None:
        self.rule, self.when = rule, rule.definition.when
        self.tests = {id(c): _tested(c, relations) for c in _conditions(self.when)}
        self.events = {
            test.relation.key
            for test in self.tests.values()
            if test.relation.kind is RelationKind.EVENT
        }
        self.relations = {test.relation.key for test in self.tests.values()}

    def counted(self, facts: Iterable[FactData]) -> list[FactData]:
        """The facts it looks at; a plan only when the rule says so."""
        moods = (None, Mood.PLAN) if self.rule.definition.include_plans else (None,)
        return [f for f in facts if f.predicate_key in self.relations and f.mood in moods]

    def at(self, facts: Sequence[FactData], at: datetime) -> tuple[FactData, ...] | None:
        """The facts that make the rule hold ``at`` a moment; ``None`` when it doesn't."""
        known: dict[str, list[FactData]] = {}
        for fact in facts:
            if fact.valid_from is None and fact.known_on is not None and fact.known_on > at:
                raise _CantTellError
            key = fact.predicate_key or ""
            since = _since(fact)
            # An event counts from when it happened on: "more than 10,000 in orders".
            if (since is None or since <= at) if key in self.events else holds_at(fact, at):
                known.setdefault(key, []).append(fact)
        met, used = _holds(self.when, self.tests, known)
        return tuple({fact.id: fact for fact in used}.values()) if met else None

    def spans(
        self, facts: Sequence[FactData]
    ) -> Iterator[tuple[WorldBound, WorldBound, tuple[FactData, ...]]]:
        """Every span of time in which the rule holds.

        Between two dates of its facts nothing changes, so each stretch is asked about once.
        """
        turns: dict[datetime, WorldBound] = {}
        for fact in facts:
            ends = [fact.from_bound if fact.valid_from is not None else fact.known_bound]
            if fact.predicate_key not in self.events:
                ends.append(fact.to_bound)
            for bound in ends:
                if bound.instant is not None:
                    turns.setdefault(bound.instant, replace(bound, end_after_period=False))
        days = sorted(turns)
        start, held = WorldBound.unknown(), None
        for moment in (_EARLIEST, *days):
            try:
                now = self.at(facts, moment)
            except _CantTellError:
                now = None
            if held is not None and (now is None or {f.id for f in now} != {f.id for f in held}):
                yield start, turns[moment], held
                held = None
            if held is None and now is not None:
                start, held = turns.get(moment, WorldBound.unknown()), now
        if held is not None:
            yield start, WorldBound.unknown(), held


def _by_thing(facts: Iterable[FactData]) -> dict[uuid.UUID, list[FactData]]:
    out: dict[uuid.UUID, list[FactData]] = {}
    for fact in facts:
        out.setdefault(fact.subject_id, []).append(fact)
    return out


class _LimitError(Exception):
    """A rule reached a limit; the message says which."""


def _within_limits[T](things: Sequence[T], clock: Callable[[], float]) -> Iterator[T]:
    if len(things) > MAX_THINGS:
        raise _LimitError(f"it looks at more than {MAX_THINGS:,} things")
    end = clock() + MAX_SECONDS
    for thing in things:
        if clock() > end:
            raise _LimitError(f"it took longer than {MAX_SECONDS:.0f} seconds")
        yield thing


def matches_of(
    rule: Rule,
    facts: Iterable[FactData],
    things: Sequence[uuid.UUID],
    relations: Mapping[str, RelationDef],
    *,
    at: datetime,
    clock: Callable[[], float] = time.monotonic,
) -> RuleMatches:
    """The ``things`` that meet the rule at a moment."""
    prepared = _Prepared(rule, relations)
    by_thing = _by_thing(prepared.counted(facts))
    found, unclear = [], 0
    try:
        for thing in _within_limits(things, clock):
            try:
                used = prepared.at(by_thing.get(thing, ()), at)
            except _CantTellError:
                unclear += 1
                continue
            if used is not None:
                found.append(Match(rule.key, thing, used))
    except _LimitError as exc:
        return RuleMatches(problem=str(exc))
    return RuleMatches(tuple(found), unclear)


@dataclass
class RuleRun:
    """What the rules give; those in ``problems`` gave nothing, for the reason there."""

    derived: list[DerivedFact] = field(default_factory=list)
    problems: dict[str, str] = field(default_factory=dict)


def run_rules(
    rules: Sequence[Rule],
    facts: Sequence[FactData],
    worked_out: Sequence[DerivedFact],
    things: Mapping[str, Sequence[uuid.UUID]],
    relations: Mapping[str, RelationDef],
    classes: Mapping[str, ClassDef],
    *,
    now: datetime,
    clock: Callable[[], float] = time.monotonic,
) -> RuleRun:
    """The facts the rules give, for every span of time they hold.

    ``things`` are those of each rule, by its key. One rule that fails leaves the others be.
    A stated value of a relation that takes one at a time is never contradicted.
    shortcut: the vocabulary's own rules don't run again over what these give; chain them
    when somebody wants, say, a rule's fact to count for the relation it implies.
    """
    run = RuleRun()
    depth = {item.id: item.depth for item in worked_out}
    known = [*facts, *(_as_fact(item, now) for item in worked_out)]
    taken = {_identity(fact) for fact in known}
    ordered, circle = in_order(rules)
    run.problems = {rule.key: "it and other rules decide each other" for rule in circle}
    for rule in ordered:
        try:
            check(rule, (), relations, classes)
            given = list(_given(rule, known, things[rule.key], relations, depth, clock))
        except (WorldValidationError, _LimitError) as exc:
            run.problems[rule.key] = str(exc)
            continue
        for item in given:
            fact = _as_fact(item, now)
            if _identity(fact) not in taken:
                taken.add(_identity(fact))
                depth[item.id] = item.depth
                run.derived.append(item)
                known.append(fact)
    return run


def _given(
    rule: Rule,
    known: Sequence[FactData],
    things: Sequence[uuid.UUID],
    relations: Mapping[str, RelationDef],
    depth: Mapping[uuid.UUID, int],
    clock: Callable[[], float],
) -> Iterator[DerivedFact]:
    prepared = _Prepared(rule, relations)
    by_thing = _by_thing(prepared.counted(known))
    key, value = rule.definition.then.said
    relation = relations[key]
    norm = relation.read(value)
    stated: dict[uuid.UUID, list[FactData]] = {}
    if relation.functional:
        stated = _by_thing(
            f
            for f in known
            if f.predicate_key == key
            and f.mood is None
            and value_key(f.value, f.value_norm) != value_key(value, norm)
        )
    for thing in _within_limits(things, clock):
        for start, end, used in prepared.spans(by_thing.get(thing, ())):
            if any(
                intervals_overlap(f.valid_from, f.valid_to, start.instant, end.instant)
                for f in stated.get(thing, ())
            ):
                continue
            name = f"{key}|{value}|{thing}|{start.instant}|{end.instant}"
            yield DerivedFact(
                id=uuid.uuid5(_NAMESPACE, name),
                subject_id=thing,
                phrase=relation.label,
                predicate_key=key,
                object_id=None,
                value=value,
                value_norm=norm,
                valid_from=start,
                valid_to=end,
                known_on=WorldBound.unknown(),
                confidence=min((f.confidence for f in used), default=1.0),
                rule=f"{PREFIX}{rule.key}",
                premise_ids=tuple(sorted((f.id for f in used), key=str)),
                depth=1 + max((depth.get(f.id, 0) for f in used), default=0),
            )


def _identity(fact: FactData) -> tuple[Any, ...]:
    said = fact.object_id or value_key(fact.value, fact.value_norm)
    return fact.subject_id, fact.predicate_key, said, fact.valid_from, fact.valid_to, fact.mood


def _as_fact(item: DerivedFact, now: datetime) -> FactData:
    return FactData(
        id=item.id,
        subject_id=item.subject_id,
        phrase=item.phrase,
        predicate_key=item.predicate_key,
        object_id=item.object_id,
        value=item.value,
        value_norm=item.value_norm,
        layer=Layer.DERIVED,
        mood=None,
        qualifiers={},
        confidence=item.confidence,
        valid_from=item.valid_from.instant,
        valid_from_precision=item.valid_from.precision,
        valid_to=item.valid_to.instant,
        valid_to_precision=item.valid_to.precision,
        known_on=item.known_on.instant,
        known_on_precision=item.known_on.precision,
        end_derived=False,
        end_after_period=False,
        source_kind=SourceKind.RULE,
        actor="",
        proposal_id=None,
        supersedes_id=None,
        dedup_key="",
        recorded_at=now,
        invalidated_at=None,
        invalidated_reason=None,
    )


# --- the rules of a workspace ----------------------------------------------------- #


def list_rules(world: WorldModelService, workspace_id: uuid.UUID) -> list[WorldRule]:
    return list(
        world.session.scalars(
            select(WorldRule).where(WorldRule.workspace_id == workspace_id).order_by(WorldRule.key)
        )
    )


def get_rule(world: WorldModelService, workspace_id: uuid.UUID, key: str) -> WorldRule:
    row = world.session.scalar(
        select(WorldRule).where(WorldRule.workspace_id == workspace_id, WorldRule.key == key)
    )
    if row is None:
        raise NotFoundError(f"no rule {key!r}")
    return row


def _parsed(rows: Iterable[WorldRule]) -> tuple[list[Rule], dict[str, str]]:
    """The rules, and why one can't be read any more."""
    rules, problems = [], {}
    for row in rows:
        try:
            rules.append(Rule(row.key, RuleDefinition.model_validate(row.definition)))
        except ValidationError:
            problems[row.key] = "it can't be read; write it again"
    return rules, problems


def _checked(
    world: WorldModelService, workspace_id: uuid.UUID, key: str, definition: RuleDefinition
) -> Rule:
    rule = Rule(key, definition)
    others, _ = _parsed(row for row in list_rules(world, workspace_id) if row.key != key)
    check(rule, others, world._relations_map(workspace_id), world._classes_map(workspace_id))
    return rule


def create_rule(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    key: str,
    name: str,
    definition: RuleDefinition,
    enabled: bool = False,
) -> WorldRule:
    validate_key(key, what="rule key")
    world.repository.lock_names(workspace_id)  # so that two can't be made to feed each other
    if any(row.key == key for row in list_rules(world, workspace_id)):
        raise ConflictError(f"rule {key!r} already exists")
    _checked(world, workspace_id, key, definition)
    row = WorldRule(
        workspace_id=workspace_id,
        key=key,
        name=name,
        definition=definition.model_dump(mode="json", by_alias=True),
        enabled=enabled,
    )
    world.session.add(row)
    world.session.flush()
    note_change(world.session, workspace_id)
    return row


def update_rule(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    key: str,
    *,
    name: str,
    definition: RuleDefinition,
    enabled: bool,
) -> WorldRule:
    world.repository.lock_names(workspace_id)
    row = get_rule(world, workspace_id, key)
    if enabled or row.definition != definition.model_dump(mode="json", by_alias=True):
        # One that broke can still be switched off as it is.
        _checked(world, workspace_id, key, definition)
    row.name, row.enabled, row.problem = name, enabled, None
    row.definition = definition.model_dump(mode="json", by_alias=True)
    row.version += 1
    world.session.flush()
    note_change(world.session, workspace_id)
    return row


def delete_rule(world: WorldModelService, workspace_id: uuid.UUID, key: str) -> WorldRule:
    """Remove a rule; what it gave goes at the next refresh."""
    row = get_rule(world, workspace_id, key)
    world.session.delete(row)
    world.session.flush()
    note_change(world.session, workspace_id)
    return row


def _things(
    world: WorldModelService, workspace_id: uuid.UUID, kind: str, *, as_of: datetime
) -> list[EntityData]:
    """The things of a kind, or of one under it, as they were known then."""
    classes = world._classes_map(workspace_id)
    kinds = [key for key in classes if kind in ancestors(key, classes)]
    merged = world._merge_map(workspace_id, as_of=as_of)
    entities = world.repository.entities_of_kinds(workspace_id, kinds, as_of=as_of)
    return [entity for entity in entities if entity.id not in merged]


def _merged_rule(
    world: WorldModelService, rule: Rule, merged: Mapping[uuid.UUID, uuid.UUID]
) -> Rule:
    """``rule`` about the things that the ones it names were merged into."""
    into = {str(old): str(world._resolve_id(old, merged)) for old in merged}

    def follow(value: Any) -> Any:
        if isinstance(value, list):
            return [follow(item) for item in value]
        return into.get(value, value) if isinstance(value, str) else value

    definition = rule.definition.model_copy(deep=True)
    for condition in _conditions(definition.when):
        condition.value = follow(condition.value)
    return replace(rule, definition=definition)


def apply_rules(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    worked_out: Sequence[DerivedFact],
    *,
    now: datetime,
) -> RuleRun:
    """What the rules that are on give now; each row says why its rule gave nothing."""
    rows = [row for row in list_rules(world, workspace_id) if row.enabled]
    if not rows:
        return RuleRun()
    rules, problems = _parsed(rows)
    merged = world._merge_map(workspace_id, as_of=now)
    rules = [_merged_rule(world, rule, merged) for rule in rules]
    run = run_rules(
        rules,
        world._merged_view(
            workspace_id,
            world.repository.group_facts(workspace_id, as_of=now, layer=Layer.TYPED),
            as_of=now,
        ),
        worked_out,
        {
            rule.key: [t.id for t in _things(world, workspace_id, rule.definition.kind, as_of=now)]
            for rule in rules
        },
        world._relations_map(workspace_id),
        world._classes_map(workspace_id),
        now=now,
    )
    run.problems |= problems
    for row in rows:
        row.problem = run.problems.get(row.key)
    return run


def ask(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    rule: Rule,
    *,
    at: datetime | None = None,
    as_of: datetime | None = None,
    thing_id: uuid.UUID | None = None,
) -> RuleMatches:
    """What a rule matches at a moment, as SCF knew it at another; it writes nothing."""
    now = world._now()
    at, as_of = ensure_utc(at or now), ensure_utc(as_of or now)
    merged = world._merge_map(workspace_id, as_of=as_of)
    rule = _merged_rule(world, rule, merged)
    relations = world._relations_map(workspace_id)
    try:
        prepared = _Prepared(rule, relations)
    except WorldValidationError as exc:
        return RuleMatches(problem=str(exc))
    things = [thing.id for thing in _things(world, workspace_id, rule.definition.kind, as_of=as_of)]
    ids: list[uuid.UUID] | None = None
    if thing_id is not None:
        thing_id = world._resolve_id(thing_id, merged)
        ids = world._closure_ids(thing_id, merged)
        things = [thing for thing in things if thing == thing_id]
    if len(things) > MAX_THINGS:
        return matches_of(rule, (), things, relations, at=at)
    read = partial(world.repository.group_facts, workspace_id, as_of=as_of, subject_ids=ids)
    facts = chain.from_iterable(read(predicate_key=key) for key in sorted(prepared.relations))
    return matches_of(
        rule,
        world._merged_view(workspace_id, list(facts), as_of=as_of),
        things,
        relations,
        at=at,
    )


def preview(
    world: WorldModelService, workspace_id: uuid.UUID, definition: RuleDefinition, *, key: str = ""
) -> RuleMatches:
    """What a rule would match now, before it is kept; refused like one that is."""
    return ask(world, workspace_id, _checked(world, workspace_id, key, definition))


def rule_matches(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    key: str | None = None,
    thing_id: uuid.UUID | None = None,
    at: datetime | None = None,
    as_of: datetime | None = None,
) -> RuleMatches:
    """What one rule matches, or which rules that are on a thing meets."""
    if (key is None) == (thing_id is None):
        raise WorldValidationError("give either a rule or a thing")
    if key is not None:
        rules, problems = _parsed([get_rule(world, workspace_id, key)])
    else:
        assert thing_id is not None
        world._entity_or_404(workspace_id, thing_id)
        rules, problems = _parsed(r for r in list_rules(world, workspace_id) if r.enabled)
    found = [
        ask(world, workspace_id, rule, at=at, as_of=as_of, thing_id=thing_id) for rule in rules
    ]
    problems |= {
        rule.key: result.problem
        for rule, result in zip(rules, found, strict=True)
        if result.problem
    }
    said = [text if key else f"{name}: {text}" for name, text in sorted(problems.items())]
    return RuleMatches(
        matches=tuple(match for result in found for match in result.matches),
        unclear=sum(result.unclear for result in found),
        problem="; ".join(said) or None,
    )


__all__ = [
    "MAX_SECONDS",
    "MAX_THINGS",
    "PREFIX",
    "Match",
    "Rule",
    "RuleDefinition",
    "RuleMatches",
    "RuleRun",
    "RuleThen",
    "apply_rules",
    "ask",
    "check",
    "create_rule",
    "delete_rule",
    "get_rule",
    "in_order",
    "list_rules",
    "matches_of",
    "preview",
    "rule_matches",
    "run_rules",
    "update_rule",
]
