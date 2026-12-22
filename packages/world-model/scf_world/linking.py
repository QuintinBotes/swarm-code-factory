"""What a document's words mean in the vocabulary, applied to the ledger (#762).

A fact read in a document keeps the document's own words, for good. Where its phrase has a
link, the ledger also holds the same fact in the vocabulary's words, and reads show that
one. :func:`refresh_links` rebuilds those copies from the links as they stand, so undoing a
link withdraws what it gave and nothing is lost.

The functions take the service and work in its transaction.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from scf_db.models.world import WorldCheck, WorldPhraseLink, WorldTableLink
from scf_world.identity import ancestors
from scf_world.ledger import (
    ClassDef,
    ConflictError,
    FactData,
    InvalidatedReason,
    Layer,
    NotFoundError,
    ProposalData,
    RelationDef,
    RemovedError,
    SourceKind,
    Statement,
    WorldValidationError,
    dedup_key,
    normalise_phrase,
)
from scf_world.links import IS_A, QUOTES_SHOWN, LinkAnswer, LinkKind, Words
from scf_world.time import WorldBound, holds_at

if TYPE_CHECKING:
    from scf_world.service import WorldModelService

#: Who suggests links, makes the ones that need no asking, and records what they give.
LINK_ACTOR = "scf:link"
#: ``WorldEntity.type_source`` of a kind that came from a link.
LINK_SOURCE = "link"


@dataclass(frozen=True)
class LinksRefreshed:
    """What a refresh changed."""

    created: int = 0
    withdrawn: int = 0
    things_typed: int = 0


# --- looking ---------------------------------------------------------------- #


def words_behind(
    world: WorldModelService, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[FactData]]:
    """The facts in documents' words that each of ``fact_ids`` came from, where it did.

    Of a live fact only the live ones: the others say nothing any more.
    """
    links = world.repository.fact_links_of(workspace_id, fact_ids) if fact_ids else []
    facts = world.repository.facts_by_ids(
        workspace_id, [i for link in links for i in (link.open_fact_id, link.typed_fact_id)]
    )
    found: dict[uuid.UUID, list[FactData]] = {}
    for link in links:
        words = facts[link.open_fact_id]
        if words.is_live or not facts[link.typed_fact_id].is_live:
            found.setdefault(link.typed_fact_id, []).append(words)
    return found


def target_fingerprint(target: RelationDef | ClassDef) -> str:
    """Stands for what a relation or kind meant: another one means that it changed.

    Only what is set counts, so a new column changes no fingerprint.
    """
    unrelated = ("id", "iri", "inverse_of", "sub_property_of")
    said = {k: v for k, v in asdict(target).items() if v and k not in unrelated}
    return hashlib.sha256(json.dumps(said, sort_keys=True, default=str).encode()).hexdigest()


def _vocabulary(
    world: WorldModelService, workspace_id: uuid.UUID, kind: str
) -> Mapping[str, RelationDef | ClassDef]:
    if kind == "class":
        return world._classes_map(workspace_id)
    return {row.key: row for row in world.repository.list_relations(workspace_id)}


# --- deciding ---------------------------------------------------------------- #


def _check_key(kind: str, phrase: str) -> str:
    return hashlib.sha256(f"{kind}|{phrase}".encode()).hexdigest()


def _checks(world: WorldModelService, workspace_id: uuid.UUID) -> dict[str, WorldCheck]:
    rows = world.session.scalars(
        select(WorldCheck).where(
            WorldCheck.workspace_id == workspace_id, WorldCheck.kind == "phrase"
        )
    )
    return {row.key: row for row in rows}


def _remember(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    kind: str,
    phrase: str,
    *,
    verdict: str,
    decided_by: str | None = None,
    proposal_id: uuid.UUID | None = None,
) -> None:
    key = _check_key(kind, phrase)
    row = _checks(world, workspace_id).get(key)
    if row is None:
        row = WorldCheck(workspace_id=workspace_id, kind="phrase", key=key)
        world.session.add(row)
    row.verdict, row.decided_by = verdict, decided_by
    row.proposal_id = proposal_id or row.proposal_id
    world.session.flush()


def make_link(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    kind: str,
    phrase: str,
    target_key: str,
    inverse: bool,
    decided_by: str,
    proposal_id: uuid.UUID | None = None,
) -> WorldPhraseLink:
    """Link a phrase to a relation, or a word to a kind, in place of any link it had."""
    target = _vocabulary(world, workspace_id, kind).get(target_key)
    if target is None:
        raise ConflictError(f"there is no {kind} {target_key!r} any more")
    phrase = normalise_phrase(phrase)
    now = world._now()
    link = next(
        (
            row
            for row in world.repository.phrase_links(workspace_id)
            if (row.kind, row.phrase_norm) == (kind, phrase)
        ),
        None,
    )
    if link is None:
        link = WorldPhraseLink(
            workspace_id=workspace_id, kind=kind, phrase_norm=phrase, created_at=now
        )
        world.session.add(link)
    link.target_key = target_key
    link.inverse = inverse and kind == "relation"
    link.target_fingerprint = target_fingerprint(target)
    link.state = "active"
    link.decided_by = decided_by
    link.proposal_id = proposal_id
    link.updated_at = now
    world.session.flush()
    return link


def decide(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    proposal: ProposalData,
    *,
    decider: str,
    accept: bool,
    target_key: str | None = None,
    inverse: bool | None = None,
) -> WorldPhraseLink | None:
    """Do what a person decided about a suggested link; the link when there is one."""
    kind, phrase = proposal.payload.get("kind"), proposal.payload.get("phrase")
    if kind not in ("relation", "class") or not isinstance(phrase, str):
        raise WorldValidationError("the suggestion names no words to link")
    _remember(
        world,
        workspace_id,
        kind,
        phrase,
        verdict="accepted" if accept else "rejected",
        decided_by=decider,
        proposal_id=proposal.id,
    )
    if not accept:
        return None
    if target_key is not None and target_key not in _vocabulary(world, workspace_id, kind):
        raise WorldValidationError(f"unknown {kind} {target_key!r}")
    link = make_link(
        world,
        workspace_id,
        kind=kind,
        phrase=phrase,
        target_key=target_key or str(proposal.payload.get("target_key")),
        inverse=bool(proposal.payload.get("inverse")) if inverse is None else inverse,
        decided_by=decider,
        proposal_id=proposal.id,
    )
    refresh_links(world, workspace_id)
    return link


def undo_link(
    world: WorldModelService, workspace_id: uuid.UUID, link_id: uuid.UUID, *, actor: str
) -> tuple[WorldPhraseLink, LinksRefreshed]:
    """Take a link back, with the facts and kinds it gave. SCF doesn't make it again."""
    link = world.session.get(WorldPhraseLink, link_id)
    if link is None or link.workspace_id != workspace_id:
        raise NotFoundError(f"no link {link_id}")
    _remember(world, workspace_id, link.kind, link.phrase_norm, verdict="undone", decided_by=actor)
    world.session.delete(link)
    world.session.flush()
    return link, refresh_links(world, workspace_id)


def retarget(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    kind: LinkKind,
    key: str,
    to: RelationDef | ClassDef | None,
) -> None:
    """The links to a relation or kind that was removed: now to ``to``, or gone with it."""
    for link in world.repository.phrase_links(workspace_id):
        if (link.kind, link.target_key) != (kind, key):
            continue
        if to is None:
            world.session.delete(link)
        else:
            link.target_key, link.target_fingerprint = to.key, target_fingerprint(to)
    for table in world.session.scalars(
        select(WorldTableLink).where(WorldTableLink.workspace_id == workspace_id)
    ):
        if kind == "relation":
            meant = {c: to.key if to and r == key else r for c, r in table.columns.items()}
            table.columns = {c: r for c, r in meant.items() if to or r != key}
        elif table.type_key == key and to is None:
            world.session.delete(table)
        elif table.type_key == key and to is not None:
            table.type_key = to.key
    world.session.flush()


# --- what still needs a link ------------------------------------------------- #


def _used_words(
    world: WorldModelService, workspace_id: uuid.UUID
) -> dict[tuple[LinkKind, str], list[str]]:
    """The words that stand for a relation or a kind, most used first, each with how the
    facts that use them write their phrase."""
    uses: dict[tuple[LinkKind, str], int] = {}
    written: dict[tuple[LinkKind, str], list[str]] = {}
    for phrase, count in world.repository.open_phrases(workspace_id).items():
        norm = normalise_phrase(phrase)
        said: list[tuple[LinkKind, str]] = [("relation", norm)]
        if norm in IS_A:
            count = 1
            said = [
                ("class", normalise_phrase(fact.value))
                for fact in world.repository.open_facts(workspace_id, [phrase])
                if fact.value
            ]
        for words in said:
            uses[words] = uses.get(words, 0) + count
            if phrase not in written.setdefault(words, []):
                written[words].append(phrase)
    return {words: written[words] for words in sorted(written, key=lambda w: (-uses[w], w))}


def link_same_words(world: WorldModelService, workspace_id: uuid.UUID) -> int:
    """Link the words that are a relation's or kind's own key or label; how many."""
    linked = {(row.kind, row.phrase_norm) for row in world.repository.phrase_links(workspace_id)}
    checks = _checks(world, workspace_id)
    named: dict[tuple[str, str], set[str]] = {}
    for kind in ("relation", "class"):
        for key, target in _vocabulary(world, workspace_id, kind).items():
            for name in (key, normalise_phrase(target.label)):
                named.setdefault((kind, name), set()).add(key)
    made = 0
    for kind, phrase in _used_words(world, workspace_id):
        targets = named.get((kind, phrase), set())
        check = checks.get(_check_key(kind, phrase))
        decided = check is not None and check.decided_by is not None
        if len(targets) != 1 or (kind, phrase) in linked or decided:
            continue
        make_link(
            world,
            workspace_id,
            kind=kind,
            phrase=phrase,
            target_key=next(iter(targets)),
            inverse=False,
            decided_by=LINK_ACTOR,
        )
        made += 1
    return made


def words_to_ask(world: WorldModelService, workspace_id: uuid.UUID, *, limit: int) -> list[Words]:
    """The most used words that have no link and were never judged, with quotes."""
    linked = {(row.kind, row.phrase_norm) for row in world.repository.phrase_links(workspace_id)}
    checks = _checks(world, workspace_id)
    kinds = [k for k in ("relation", "class") if _vocabulary(world, workspace_id, k)]
    out: list[Words] = []
    for (kind, phrase), written in _used_words(world, workspace_id).items():
        if len(out) == limit:
            break
        if kind not in kinds or (kind, phrase) in linked or _check_key(kind, phrase) in checks:
            continue
        facts = [
            fact
            for fact in world.repository.open_facts(
                workspace_id, written, limit=QUOTES_SHOWN if kind == "relation" else None
            )
            if kind == "relation" or normalise_phrase(fact.value or "") == phrase
        ][:QUOTES_SHOWN]
        quotes = world.repository.evidence_for(workspace_id, [fact.id for fact in facts])
        shown = dict.fromkeys(quote.quote for rows in quotes.values() for quote in rows)
        out.append(Words(kind, phrase, tuple(shown)[:QUOTES_SHOWN]))
    return out


def suggest_links(
    world: WorldModelService, workspace_id: uuid.UUID, answers: Iterable[LinkAnswer]
) -> int:
    """Remember what the model answered, and suggest a link where it found one; how many."""
    world.repository.lock_names(workspace_id)
    checks = _checks(world, workspace_id)
    suggested = 0
    for answer in answers:
        words = answer.words
        if _check_key(words.kind, words.phrase) in checks:  # answered while the model thought
            continue
        proposal = None
        if answer.target_key in _vocabulary(world, workspace_id, words.kind):
            proposal = world.repository.insert_proposal(
                workspace_id,
                kind="link",
                payload={
                    "kind": words.kind,
                    "phrase": words.phrase,
                    "target_key": answer.target_key,
                    "inverse": answer.inverse,
                },
                proposer_kind=SourceKind.RULE,
                proposer=LINK_ACTOR,
                rationale=answer.why,
                gate={},
                now=world._now(),
            )
            suggested += 1
        _remember(
            world,
            workspace_id,
            words.kind,
            words.phrase,
            verdict="match" if proposal else "none",
            proposal_id=proposal.id if proposal else None,
        )
    return suggested


# --- the facts and kinds that links give --------------------------------------- #


def refresh_links(world: WorldModelService, workspace_id: uuid.UUID) -> LinksRefreshed:
    """Make the ledger hold what the links give, and no more. Repeating it changes nothing."""
    repo = world.repository
    repo.lock_names(workspace_id)
    now = world._now()
    link_same_words(world, workspace_id)
    links = {(row.kind, row.phrase_norm): row for row in repo.phrase_links(workspace_id)}
    relations = {row.key: row for row in repo.list_relations(workspace_id)}
    written = [
        phrase
        for phrase in repo.open_phrases(workspace_id)
        if ("relation", normalise_phrase(phrase)) in links
    ]
    # The live facts already in the vocabulary's words, by what they say: one that a document
    # or a person states themselves serves too.
    held: dict[str, FactData] = {}
    for key in sorted({row.target_key for row in links.values() if row.kind == "relation"}):
        for fact in repo.group_facts(workspace_id, as_of=now, predicate_key=key):
            if fact.layer is Layer.TYPED:
                held.setdefault(_said(fact.to_statement()), fact)
    pairs = {(link.open_fact_id, link.typed_fact_id) for link in repo.fact_links_of(workspace_id)}

    given: dict[str, tuple[Statement, list[tuple[FactData, WorldPhraseLink]]]] = {}
    for fact in repo.open_facts(workspace_id, written) if written else ():
        link = links["relation", normalise_phrase(fact.phrase)]
        statement = _in_vocabulary(fact, relations[link.target_key], inverse=link.inverse)
        if statement is None:
            continue
        try:
            statement, _ = world._validate_statement(workspace_id, statement)
        except WorldValidationError:
            continue  # a target the relation doesn't take
        first, words = given.setdefault(_said(statement), (statement, []))
        words.append((fact, link))
        given[_said(statement)] = (replace(first, known_on=_earlier(first, statement)), words)

    created: list[FactData] = []
    wanted: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for key, (statement, words) in given.items():
        typed = held.get(key)
        if typed is None:
            try:
                typed, _ = repo.insert_fact(
                    workspace_id,
                    statement,
                    source_kind=SourceKind.RULE,
                    actor=LINK_ACTOR,
                    now=now,
                )
            except RemovedError:
                continue
            created.append(typed)
        elif typed.known_on != statement.known_on.instant:
            before = typed
            if typed.source_kind is SourceKind.RULE and not repo.evidence_for(
                workspace_id, [typed.id]
            ):
                typed = world._known_from(workspace_id, typed, statement.known_on, now=now)
            else:
                # shortcut: a fact that is stated itself too keeps the earlier day when the link
                # goes; read its own day from its quotes if that ever matters.
                typed = world._known_since(workspace_id, typed, statement.known_on, now=now)
            pairs |= {(open_id, typed.id) for open_id, old in pairs if old == before.id}
        for fact, link in words:
            wanted.add((fact.id, typed.id))
            if (fact.id, typed.id) not in pairs:
                repo.insert_fact_link(
                    workspace_id,
                    open_fact_id=fact.id,
                    typed_fact_id=typed.id,
                    phrase_link_id=link.id,
                    now=now,
                )
    gone = _withdraw(world, workspace_id, keep={typed for _, typed in wanted}, now=now)
    for key in sorted({fact.predicate_key for fact in [*created, *gone] if fact.predicate_key}):
        world._close_after(workspace_id, relations.get(key), now=now)
    return LinksRefreshed(
        created=len(created),
        withdrawn=len(gone),
        things_typed=_type_things(world, workspace_id, links, now=now),
    )


def withdraw_unlinked(
    world: WorldModelService, workspace_id: uuid.UUID, *, now: datetime
) -> list[FactData]:
    """Withdraw what links gave from words that are withdrawn themselves."""
    links = world.repository.fact_links_of(workspace_id)
    words = world.repository.facts_by_ids(workspace_id, [link.open_fact_id for link in links])
    stand = {link.typed_fact_id for link in links if words[link.open_fact_id].is_live}
    gone = _withdraw(world, workspace_id, keep=stand, now=now)
    relations = world._relations_map(workspace_id)
    for key in sorted({fact.predicate_key for fact in gone if fact.predicate_key}):
        world._close_after(workspace_id, relations.get(key), now=now)
    return gone


def withdraw_words_of(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    fact_id: uuid.UUID,
    *,
    reason: InvalidatedReason,
    now: datetime,
) -> None:
    """A person withdrew or corrected a fact: the words it came from go with it, or the next
    refresh would give it again."""
    links = world.repository.fact_links_of(workspace_id, [fact_id])
    words = world.repository.facts_by_ids(workspace_id, [link.open_fact_id for link in links])
    for fact in words.values():
        if fact.is_live:
            world.repository.invalidate_fact(workspace_id, fact.id, reason=reason, now=now)


def _said(statement: Statement) -> str:
    """What a statement says, whatever end the rules gave it."""
    if statement.end_derived:
        statement = replace(statement, valid_to=WorldBound.unknown(), end_derived=False)
    return dedup_key(statement)


def _earlier(one: Statement, other: Statement) -> WorldBound:
    """The day from which either holds: no day holds always."""
    days = [one.known_on, other.known_on]
    return min(days, key=lambda day: (day.instant is not None, day.instant))


def _in_vocabulary(fact: FactData, relation: RelationDef, *, inverse: bool) -> Statement | None:
    """A fact in the vocabulary's words; ``None`` where a value would have to be a thing."""
    statement = replace(
        fact.to_statement(),
        phrase=relation.label,
        predicate_key=relation.key,
        layer=Layer.TYPED,
    )
    if not inverse:
        return statement
    if fact.object_id is None:
        return None
    return replace(statement, subject_id=fact.object_id, object_id=fact.subject_id)


def _withdraw(
    world: WorldModelService, workspace_id: uuid.UUID, *, keep: set[uuid.UUID], now: datetime
) -> list[FactData]:
    """Withdraw the facts that links gave but for ``keep``, and those stated otherwise too."""
    repo = world.repository
    given = {link.typed_fact_id for link in repo.fact_links_of(workspace_id)} - keep
    facts = [
        fact
        for fact in repo.facts_by_ids(workspace_id, list(given)).values()
        if fact.source_kind is SourceKind.RULE
    ]
    stated = repo.evidence_for(workspace_id, [fact.id for fact in facts])
    gone = [fact for fact in facts if fact.id not in stated]
    for fact in gone:
        repo.invalidate_fact(workspace_id, fact.id, reason=InvalidatedReason.UNDERIVED, now=now)
    return gone


def _type_things(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    links: Mapping[tuple[str, str], WorldPhraseLink],
    *,
    now: datetime,
) -> int:
    """Give each thing the kind that "is a" says, unless it has one from somewhere else.

    Of kinds where one is above the other the closer one counts; two that disagree give none.
    """
    repo = world.repository
    classes = world._classes_map(workspace_id)
    said: dict[uuid.UUID, set[str]] = {}
    written = [p for p in repo.open_phrases(workspace_id) if normalise_phrase(p) in IS_A]
    for fact in repo.open_facts(workspace_id, written) if written else ():
        link = links.get(("class", normalise_phrase(fact.value or "")))
        if link is not None and fact.mood is None and holds_at(fact, now):
            said.setdefault(fact.subject_id, set()).add(link.target_key)
    changed = 0
    for entity in repo.list_entities(workspace_id):
        if entity.type_key is not None and entity.type_source != LINK_SOURCE:
            continue
        kinds = said.get(entity.id, set())
        closest = {k for k in kinds if not any(k in ancestors(o, classes) for o in kinds - {k})}
        kind = next(iter(closest)) if len(closest) == 1 else None
        if kind != entity.type_key:
            repo.set_entity_type(
                workspace_id,
                entity.id,
                type_key=kind,
                source=LINK_SOURCE if kind else None,
                now=now,
            )
            changed += 1
    return changed


__all__ = [
    "LINK_ACTOR",
    "LinksRefreshed",
    "decide",
    "link_same_words",
    "make_link",
    "refresh_links",
    "retarget",
    "suggest_links",
    "undo_link",
    "withdraw_unlinked",
    "withdraw_words_of",
    "words_behind",
    "words_to_ask",
]
