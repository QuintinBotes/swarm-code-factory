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
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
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
    ProposalStatus,
    RelationDef,
    RelationKind,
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
#: A phrase that matches nothing is suggested for the vocabulary once this many facts, from
#: this many documents, use it; a rejected one again once its facts have doubled.
WANTED_FACTS = 5
WANTED_DOCUMENTS = 2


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


def _checks(
    world: WorldModelService, workspace_id: uuid.UUID, about: str = "phrase"
) -> dict[str, WorldCheck]:
    rows = world.session.scalars(
        select(WorldCheck).where(WorldCheck.workspace_id == workspace_id, WorldCheck.kind == about)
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
    about: str = "phrase",
) -> None:
    key = _check_key(kind, phrase)
    row = _checks(world, workspace_id, about).get(key)
    if row is None:
        row = WorldCheck(workspace_id=workspace_id, kind=about, key=key)
        world.session.add(row)
    row.verdict, row.decided_by = verdict, decided_by
    row.proposal_id = proposal_id or row.proposal_id
    world.session.flush()


def _link_of(
    world: WorldModelService, workspace_id: uuid.UUID, kind: str, phrase: str
) -> WorldPhraseLink | None:
    return world.session.scalar(
        select(WorldPhraseLink).where(
            WorldPhraseLink.workspace_id == workspace_id,
            WorldPhraseLink.kind == kind,
            WorldPhraseLink.phrase_norm == phrase,
        )
    )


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
    link = _link_of(world, workspace_id, kind, phrase)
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
        # Words that were linked already, and shown again because the vocabulary changed.
        link = _link_of(world, workspace_id, kind, phrase)
        if link is not None:
            world.session.delete(link)
            world.session.flush()
            refresh_links(world, workspace_id)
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
    world.repository.lock_names(workspace_id)
    link = world.session.get(WorldPhraseLink, link_id)
    if link is None or link.workspace_id != workspace_id:
        raise NotFoundError(f"no link {link_id}")
    _remember(world, workspace_id, link.kind, link.phrase_norm, verdict="undone", decided_by=actor)
    world.session.delete(link)
    world.session.flush()
    refreshed = refresh_links(world, workspace_id)
    world._taken_back(workspace_id, [link.proposal_id])
    return link, refreshed


def retarget(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    kind: LinkKind,
    key: str,
    to: RelationDef | ClassDef | None,
) -> None:
    """The links to a relation or kind that was removed: now to ``to``, or gone with it.

    Words whose link went, or was only suggested, are as new: they are asked about again.
    """
    again: list[str] = []
    for link in world.repository.phrase_links(workspace_id):
        if (link.kind, link.target_key) != (kind, key):
            continue
        if to is None:
            again.append(link.phrase_norm)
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
    linked = {row.phrase_norm for row in world.repository.phrase_links(workspace_id)}
    checks = _checks(world, workspace_id)
    for proposal in _pending(world, workspace_id):
        if _aim(proposal) != (kind, key):
            continue
        world.repository.decide_proposal(
            workspace_id,
            proposal.id,
            accept=False,
            decided_by=LINK_ACTOR,
            reason=f"{key} was removed from the vocabulary",
            fact_id=None,
            now=world._now(),
        )
        if proposal.payload["kind"] != kind:  # of a database's table or column
            for judged in checks.values():
                if judged.proposal_id == proposal.id:
                    world.session.delete(judged)
        elif proposal.payload["phrase"] not in linked:
            again.append(proposal.payload["phrase"])
    for phrase in set(again):
        check = checks.get(_check_key(kind, phrase))
        if check is not None:
            world.session.delete(check)
    world.session.flush()


def _aim(proposal: ProposalData) -> tuple[str, str]:
    """Whether a suggested link is to a kind or a relation, and which."""
    kind = str(proposal.payload["kind"])
    means = {"table": "class", "column": "relation"}
    return means.get(kind, kind), str(proposal.payload["target_key"])


def drop_targets(
    world: WorldModelService, workspace_id: uuid.UUID, gone: Iterable[RelationDef | ClassDef]
) -> None:
    """The links to several relations and kinds that were removed go with them."""
    named = {(link.kind, link.target_key) for link in world.repository.phrase_links(workspace_id)}
    named |= {_aim(proposal) for proposal in _pending(world, workspace_id)}
    for table in world.session.scalars(
        select(WorldTableLink).where(WorldTableLink.workspace_id == workspace_id)
    ):
        named |= {("class", table.type_key), *(("relation", key) for key in table.columns.values())}
    for entry in gone:
        kind: LinkKind = "class" if isinstance(entry, ClassDef) else "relation"
        if (kind, entry.key) in named:
            retarget(world, workspace_id, kind, entry.key, None)


def _pending(world: WorldModelService, workspace_id: uuid.UUID) -> list[ProposalData]:
    """The suggested links nobody decided yet."""
    return world.repository.list_proposals(
        workspace_id, status=ProposalStatus.PROPOSED, kinds=["link"], limit=None
    )


def look_again(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    kind: LinkKind,
    target: RelationDef | ClassDef,
) -> int:
    """A relation or kind was changed: put the links to it that a model suggested back in the
    queue; how many. They keep working meanwhile, and one a person chose stays as it is."""
    now, meaning = world._now(), target_fingerprint(target)
    names = {target.key, normalise_phrase(target.label)}
    waiting = {(p.payload["kind"], p.payload["phrase"]) for p in _pending(world, workspace_id)}
    found = 0
    for link in world.repository.phrase_links(workspace_id):
        if (link.kind, link.target_key) != (kind, target.key):
            continue
        if link.target_fingerprint == meaning or (kind, link.phrase_norm) in waiting:
            continue
        if link.decided_by == LINK_ACTOR:
            chosen = link.phrase_norm in names  # still the vocabulary's own word
        else:
            asked = (
                world.repository.get_proposal(workspace_id, link.proposal_id)
                if link.proposal_id is not None
                else None
            )
            chosen = asked is None or (
                asked.payload.get("target_key"),
                bool(asked.payload.get("inverse")),
            ) != (link.target_key, link.inverse)
        if chosen:
            link.target_fingerprint = meaning
            continue
        link.state, link.updated_at = "stale", now
        world.repository.insert_proposal(
            workspace_id,
            kind="link",
            payload={
                "kind": kind,
                "phrase": link.phrase_norm,
                "target_key": link.target_key,
                "inverse": link.inverse,
                "linked": True,
            },
            proposer_kind=SourceKind.RULE,
            proposer=LINK_ACTOR,
            rationale=f"{target.key} was changed after these words were linked to it.",
            gate={},
            now=now,
        )
        found += 1
    world.session.flush()
    return found


# --- words the vocabulary has nothing for (#763) -------------------------------- #


@dataclass(frozen=True)
class WordUse:
    """How many live facts use some words, and a few of their quotes."""

    uses: int
    quotes: tuple[str, ...] = ()


def suggest_vocabulary(world: WorldModelService, workspace_id: uuid.UUID) -> int:
    """Suggest a relation or kind for words that match nothing and come up often; how many.

    Calls no model: those words were judged once, or there is nothing yet to match them to.
    """
    linked = {(row.kind, row.phrase_norm) for row in world.repository.phrase_links(workspace_id)}
    judged = _checks(world, workspace_id)
    offered = _checks(world, workspace_id, "vocabulary")
    vocabulary = {k: _vocabulary(world, workspace_id, k) for k in ("relation", "class")}
    suggested = 0
    for (kind, phrase), used in _used_words(world, workspace_id).items():
        if used.count < WANTED_FACTS or (kind, phrase) in linked:
            continue
        check = judged.get(_check_key(kind, phrase))
        nothing = check.verdict in ("none", "rejected") if check else not vocabulary[kind]
        before = offered.get(_check_key(kind, phrase))
        if not nothing or (before is not None and not _doubled(world, workspace_id, before, used)):
            continue
        facts = _facts_with(world, workspace_id, kind, phrase, used)
        quotes = world.repository.evidence_for(workspace_id, [fact.id for fact in facts])
        documents = {quote.source_ref for rows in quotes.values() for quote in rows}
        key = _free_key(phrase, vocabulary[kind])
        if len(documents) < WANTED_DOCUMENTS or key is None:
            continue
        payload = {"kind": kind, "phrase": phrase, "key": key, "facts": used.count}
        payload["label"] = phrase if kind == "relation" else phrase[:1].upper() + phrase[1:]
        if kind == "relation":
            payload["relation_kind"] = RelationKind.STATE.value
            payload["value"] = all(fact.object_id is None for fact in facts)
        proposal = world.repository.insert_proposal(
            workspace_id,
            kind="vocabulary",
            payload=payload,
            proposer_kind=SourceKind.RULE,
            proposer=LINK_ACTOR,
            rationale=f"{used.count} facts from {len(documents)} documents say this.",
            gate={},
            now=world._now(),
        )
        _remember(
            world,
            workspace_id,
            kind,
            phrase,
            verdict="suggested",
            proposal_id=proposal.id,
            about="vocabulary",
        )
        suggested += 1
    return suggested


def _doubled(
    world: WorldModelService, workspace_id: uuid.UUID, before: WorldCheck, used: _Used
) -> bool:
    """Whether words that were rejected come up twice as often as when they were suggested."""
    if before.proposal_id is None:
        return True
    proposal = world.repository.get_proposal(workspace_id, before.proposal_id)
    if proposal is None or proposal.status is not ProposalStatus.REJECTED:
        return False
    return used.count >= 2 * int(proposal.payload.get("facts", 0))


def _free_key(phrase: str, taken: Mapping[str, object]) -> str | None:
    """A key for the vocabulary out of a phrase; ``None`` when it has no letter to use."""
    stem = re.sub(r"[^a-z0-9]+", "_", phrase).strip("_")[:36].strip("_")
    if not stem:
        return None
    return next(
        k for n in range(1, len(taken) + 2) if (k := stem if n == 1 else f"{stem}_{n}") not in taken
    )


def decide_vocabulary(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    proposal: ProposalData,
    *,
    decider: str,
    accept: bool,
) -> WorldPhraseLink | None:
    """Add a suggested relation or kind, and link its words to it, or leave them be."""
    said = proposal.payload
    kind, phrase, key = str(said["kind"]), str(said["phrase"]), str(said["key"])
    if not accept:
        return None
    if kind == "class":
        world.create_class(workspace_id, key=key, label=str(said["label"]))
    else:
        world.create_relation(
            workspace_id,
            key=key,
            label=str(said["label"]),
            kind=RelationKind(said["relation_kind"]),
            range_class="value" if said.get("value") else None,
        )
    _remember(world, workspace_id, kind, phrase, verdict="accepted", decided_by=decider)
    link = make_link(
        world,
        workspace_id,
        kind=kind,
        phrase=phrase,
        target_key=key,
        inverse=False,
        decided_by=decider,
        proposal_id=proposal.id,
    )
    refresh_links(world, workspace_id)
    return link


def uses_of(
    world: WorldModelService, workspace_id: uuid.UUID, proposals: Sequence[ProposalData]
) -> dict[uuid.UUID, WordUse]:
    """How often the words of each suggestion are used, and quotes of them."""
    asked = [p for p in proposals if p.kind in ("link", "vocabulary") and p.payload.get("phrase")]
    used = _used_words(world, workspace_id) if asked else {}
    out: dict[uuid.UUID, WordUse] = {}
    for proposal in asked:
        kind, phrase = proposal.payload["kind"], proposal.payload["phrase"]
        words = used.get((kind, phrase))
        out[proposal.id] = (
            WordUse(words.count, _quotes(world, workspace_id, kind, phrase, words))
            if words
            else WordUse(0)
        )
    return out


def most_used_first(
    world: WorldModelService, workspace_id: uuid.UUID, proposals: Sequence[ProposalData]
) -> list[ProposalData]:
    used = _used_words(world, workspace_id) if proposals else {}

    def uses(proposal: ProposalData) -> int:
        words = used.get((proposal.payload.get("kind"), proposal.payload.get("phrase")))  # type: ignore[arg-type]
        return words.count if words else 0

    return sorted(proposals, key=uses, reverse=True)


# --- what still needs a link ------------------------------------------------- #


@dataclass
class _Used:
    """How many live facts use some words, and how those write their phrase."""

    count: int = 0
    written: list[str] = field(default_factory=list)


def _used_words(
    world: WorldModelService, workspace_id: uuid.UUID
) -> dict[tuple[LinkKind, str], _Used]:
    """The words that stand for a relation or a kind, most used first."""
    used: dict[tuple[LinkKind, str], _Used] = {}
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
            its = used.setdefault(words, _Used())
            its.count += count
            if phrase not in its.written:
                its.written.append(phrase)
    return dict(sorted(used.items(), key=lambda item: (-item[1].count, item[0])))


def _facts_with(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    kind: LinkKind,
    phrase: str,
    used: _Used,
    *,
    limit: int | None = None,
) -> list[FactData]:
    """The live facts that use some words, oldest first."""
    return [
        fact
        for fact in world.repository.open_facts(
            workspace_id, used.written, limit=limit if kind == "relation" else None
        )
        if kind == "relation" or normalise_phrase(fact.value or "") == phrase
    ][:limit]


def _quotes(
    world: WorldModelService, workspace_id: uuid.UUID, kind: LinkKind, phrase: str, used: _Used
) -> tuple[str, ...]:
    facts = _facts_with(world, workspace_id, kind, phrase, used, limit=QUOTES_SHOWN)
    quotes = world.repository.evidence_for(workspace_id, [fact.id for fact in facts])
    return tuple(dict.fromkeys(q.quote for rows in quotes.values() for q in rows))[:QUOTES_SHOWN]


def _own_words(world: WorldModelService, workspace_id: uuid.UUID) -> dict[tuple[str, str], str]:
    """The key or label of each relation and kind that still has to be linked to it, by kind
    and phrase. Not one that two of them have, or that a person decided on."""
    linked = {(row.kind, row.phrase_norm) for row in world.repository.phrase_links(workspace_id)}
    checks = _checks(world, workspace_id)
    named: dict[tuple[str, str], set[str]] = {}
    for kind in ("relation", "class"):
        for key, target in _vocabulary(world, workspace_id, kind).items():
            for name in (key, normalise_phrase(target.label)):
                named.setdefault((kind, name), set()).add(key)

    def decided(kind: str, phrase: str) -> bool:
        check = checks.get(_check_key(kind, phrase))
        return check is not None and check.decided_by is not None

    return {
        word: next(iter(targets))
        for word, targets in named.items()
        if len(targets) == 1 and word not in linked and not decided(*word)
    }


def meanings(world: WorldModelService, workspace_id: uuid.UUID) -> dict[str, tuple[str, bool]]:
    """The relation each phrase stands for, or will at the next refresh, and whether the other
    way round."""
    own = {
        phrase: (key, False)
        for (kind, phrase), key in _own_words(world, workspace_id).items()
        if kind == "relation"
    }
    return own | {
        row.phrase_norm: (row.target_key, row.inverse)
        for row in world.repository.phrase_links(workspace_id)
        if row.kind == "relation"
    }


def link_same_words(world: WorldModelService, workspace_id: uuid.UUID) -> int:
    """Link the words that are a relation's or kind's own key or label; how many."""
    own = _own_words(world, workspace_id)
    made = 0
    for kind, phrase in _used_words(world, workspace_id):
        if (kind, phrase) not in own:
            continue
        make_link(
            world,
            workspace_id,
            kind=kind,
            phrase=phrase,
            target_key=own[kind, phrase],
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
    for (kind, phrase), used in _used_words(world, workspace_id).items():
        if len(out) == limit:
            break
        if kind not in kinds or (kind, phrase) in linked or _check_key(kind, phrase) in checks:
            continue
        out.append(Words(kind, phrase, _quotes(world, workspace_id, kind, phrase, used)))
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
    in_words: dict[str, FactData] = {}
    for key in sorted({row.target_key for row in links.values() if row.kind == "relation"}):
        for fact in repo.group_facts(workspace_id, as_of=now, predicate_key=key):
            if fact.layer is Layer.TYPED:
                held.setdefault(_said(fact.to_statement()), fact)
                in_words.setdefault(_said(replace(fact.to_statement(), value_norm=None)), fact)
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
        # By its words where it is from before the relation said what its values are.
        typed = held.get(key) or in_words.get(_said(replace(statement, value_norm=None)))
        before = typed
        if typed is not None and typed.value_norm != statement.value_norm:
            now_means = replace(typed.to_statement(), value_norm=statement.value_norm)
            typed = world._replace_fact(workspace_id, typed, now_means, now=now)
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
            if typed.source_kind is SourceKind.RULE and not repo.evidence_for(
                workspace_id, [typed.id]
            ):
                typed = world._known_from(workspace_id, typed, statement.known_on, now=now)
            else:
                # shortcut: a fact that is stated itself too keeps the earlier day when the link
                # goes; read its own day from its quotes if that ever matters.
                typed = world._known_since(workspace_id, typed, statement.known_on, now=now)
        if before is not None and typed.id != before.id:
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


def kinds_said(
    world: WorldModelService, workspace_id: uuid.UUID, facts: Iterable[FactData]
) -> dict[uuid.UUID, str]:
    """The kind each of ``facts`` gives its subject, for those that say "is a" with a word
    that is linked to one."""
    links = {
        row.phrase_norm: row.target_key
        for row in world.repository.phrase_links(workspace_id)
        if row.kind == "class"
    }
    return {
        fact.id: links[normalise_phrase(fact.value)]
        for fact in facts
        if fact.predicate_key is None
        and fact.value
        and normalise_phrase(fact.phrase) in IS_A
        and normalise_phrase(fact.value) in links
    }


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
) -> list[FactData]:
    """A person withdrew or corrected a fact: the words it came from go with it, or the next
    refresh would give it again. Which those were."""
    links = world.repository.fact_links_of(workspace_id, [fact_id])
    words = world.repository.facts_by_ids(workspace_id, [link.open_fact_id for link in links])
    live = [fact for fact in words.values() if fact.is_live]
    for fact in live:
        world.repository.invalidate_fact(workspace_id, fact.id, reason=reason, now=now)
    return live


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
    "WordUse",
    "decide",
    "decide_vocabulary",
    "kinds_said",
    "link_same_words",
    "look_again",
    "make_link",
    "most_used_first",
    "refresh_links",
    "retarget",
    "suggest_links",
    "suggest_vocabulary",
    "undo_link",
    "uses_of",
    "withdraw_unlinked",
    "withdraw_words_of",
    "words_behind",
    "words_to_ask",
]
