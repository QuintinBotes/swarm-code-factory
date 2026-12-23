"""Removing a fact's content for good (#759).

Nothing is deleted: the words are blanked in place, once, and a ``world_removal`` row says
of each blanked row who did it, when and why. Documents, names and search passages are
edited instead, for the rest of them stays.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, Text, cast, delete, func, or_, select, update
from sqlalchemy.orm import Session, defer

from scf_contracts.dtos import Chunk
from scf_contracts.enums import ChunkType
from scf_db.models import IdempotencyKey, RetrievalChunk, RetrievalChunkPast
from scf_db.models.world import (
    REMOVAL_BLANKS,
    REMOVED_TEXT,
    WorldConversation,
    WorldDatabaseQuestion,
    WorldDecision,
    WorldDerivation,
    WorldDocument,
    WorldEntity,
    WorldEntityMerge,
    WorldEntityPast,
    WorldEntityVector,
    WorldEvidence,
    WorldExtractionDrop,
    WorldFact,
    WorldFactLink,
    WorldMessage,
    WorldOpinion,
    WorldProposal,
    WorldRemoval,
    WorldRule,
    WorldScenario,
    WorldScenarioChange,
    WorldSpeaker,
)
from scf_knowledge.removed import (
    Removals,
    least_words,
    mask_passages,
    one_row,
    strings,
    title_of,
    widened,
    words,
)
from scf_knowledge.stores import Passage, PgVectorStore, in_document
from scf_world.documents import content_hash, holds_any, needle
from scf_world.extraction import table_row
from scf_world.jobs import note_change
from scf_world.ledger import (
    ALSO_ENTERED,
    KNOWN_AS_KEY,
    LABEL_KEY,
    ConflictError,
    FactData,
    InvalidatedReason,
    ProposalStatus,
    RelationDef,
    normalise_phrase,
    normalise_value,
)
from scf_world.repository import _fact_data
from scf_world.rules import PREFIX, REPEATED
from scf_world.service import WorldModelService

#: Why words are removed; the only reason that is kept.
REASON_KINDS = ("personal_data", "agreement_ended", "added_by_mistake", "other")
#: The most other facts with the same value that are offered for removal too.
MAX_OPTIONAL = 100

#: The rows a removal blanks, each with a ``world_removal`` row of its own.
_BLANKED: dict[str, Any] = {
    "world_fact": WorldFact,
    "world_evidence": WorldEvidence,
    "world_extraction_drop": WorldExtractionDrop,
    "world_proposal": WorldProposal,
    "world_decision": WorldDecision,
    "world_entity_merge": WorldEntityMerge,
    "world_entity_past": WorldEntityPast,
    "world_opinion": WorldOpinion,
}


class RemovalChangedError(ConflictError):
    """What would be removed is no longer what the person was shown (HTTP 409)."""

    def __init__(self, plan: RemovalPlan) -> None:
        super().__init__("what would be removed has changed since you looked")
        self.plan = plan


@dataclass(frozen=True)
class RemovalPlan:
    """What removing a fact takes with it."""

    facts: tuple[FactData, ...]
    #: Facts with the same value, or that lose a quote: theirs to remove too, or not.
    optional: tuple[FactData, ...]
    #: The ids of the rows it changes, by table.
    rows: dict[str, tuple[uuid.UUID, ...]]
    #: Stands for the whole set: another one means that something changed.
    digest: str
    #: The text each edited name, document and passage is left with.
    edits: dict[uuid.UUID, str]
    fingerprints: dict[uuid.UUID, dict[str, Any]]
    match: _Match
    #: The name and the definition that each rule which repeats it is left with.
    rules: dict[uuid.UUID, tuple[str, dict[str, Any]]]

    @property
    def counts(self) -> dict[str, int]:
        return {table: len(ids) for table, ids in self.rows.items()}


# --- what goes ------------------------------------------------------------- #


def plan_removal(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    fact_id: uuid.UUID,
    *,
    also: Iterable[uuid.UUID] = (),
) -> RemovalPlan:
    """What removing ``fact_id``, and the optional facts ``also``, takes with it."""
    return _Planner(world, workspace_id).plan([fact_id, *also])


def _parts(quote: str, text: str) -> list[str]:
    """``quote``, or the row alone when it is a table's heading row and one row of it."""
    row = table_row(quote, text)
    return [quote, text[slice(*row)]] if row is not None else [quote]


class _Planner:
    def __init__(self, world: WorldModelService, workspace_id: uuid.UUID) -> None:
        self.world = world
        self.workspace_id = workspace_id
        self.session: Session = world.session
        key = world.repository.removal_key
        if key is None:
            raise RuntimeError("removing a fact needs the removal key")
        self.key = key()
        now = world._now()
        #: What people's rules gave, unless it was chosen itself.
        self.by_rule: set[uuid.UUID] = set()
        self.merges = world._merge_map(workspace_id, as_of=now)
        #: Blanked before: they hold no words any more.
        self.recorded = set(
            self.session.scalars(
                select(WorldRemoval.target_id).where(WorldRemoval.workspace_id == workspace_id)
            )
        )

    def plan(self, seeds: Sequence[uuid.UUID]) -> RemovalPlan:
        for fact_id in seeds:
            fact = self.world.get_fact(self.workspace_id, fact_id)
            if fact.removed_at is not None:
                raise ConflictError(f"fact {fact_id} is already removed")
        covered, chosen, things = self._covered(seeds)
        names = self._names(
            {e for f in covered.values() for e in (f.subject_id, f.object_id) if e is not None}
        )
        fingerprints: dict[uuid.UUID, dict[str, Any]] = {
            fact_id: {"statement": self._statement(covered[fact_id], names)} for fact_id in chosen
        }
        stated = {i: fact for i, fact in covered.items() if i not in self.by_rule}
        own = self._live_evidence(WorldEvidence.fact_id.in_(list(covered)))
        fingerprints |= self._quotes(own)
        match = _Match(
            Removals(self.key, fingerprints.values()),
            exact=frozenset(words(row.quote) for row in own),
            values=frozenset(
                words(text) for fact in stated.values() for text in self._targets(fact, names)
            ),
            needles=[needle(row.quote) for row in own],
        )
        repeated = self._repeated(stated, names, match)
        rules = self._rules(repeated)
        given = self._given_with(repeated)
        names |= self._names(
            {e for f in given.values() for e in (f.subject_id, f.object_id) if e is not None}
        )
        covered |= given
        proposals = self._proposals(covered, match)
        rows: dict[str, Iterable[uuid.UUID]] = {
            "world_fact": covered,
            "world_evidence": self._evidence(own, match),
            "world_extraction_drop": self._drops(match),
            "world_proposal": proposals,
            "world_opinion": self._opinions(proposals, match),
            "world_decision": self._decisions(covered, match),
            "world_entity_merge": self._merge_rows(covered, match),
            "world_entity_past": self._past_names(covered, things),
            "world_rule": rules,
        }
        edits = {
            "world_entity": self._labels(covered, things),
            "world_document": self._documents(match),
        }
        repeats = self._repeats(covered, names, match)
        edits["world_scenario"], edits["world_scenario_change"] = self._scenarios(
            covered, names, repeats, match
        )
        # A thing that nothing else is said of loses its names too.
        lost = {words(name) for thing in things for name in names[thing]}
        read = self._read_in_database(covered, names, lost, match)
        asked = self._asked(read)
        edits["world_message"], edits["world_conversation"] = self._chats(
            covered, repeats, match, read, set(asked.values())
        )
        edits["world_database_question"] = dict.fromkeys(asked, REMOVED_TEXT)
        documents = list(edits["world_document"])
        edits["retrieval_chunk"] = self._passages(match, documents)
        edits["retrieval_chunk_past"] = self._past_passages(match, documents)
        found = {
            table: tuple(sorted(set(ids) - self.recorded, key=str)) for table, ids in rows.items()
        } | {table: tuple(sorted(texts, key=str)) for table, texts in edits.items()}
        optional = self._optional(covered, stated, found["world_evidence"])
        shown = {**found, "optional": [fact.id for fact in optional]}
        digest = hashlib.sha256(
            json.dumps({t: sorted(map(str, ids)) for t, ids in shown.items()}).encode()
        ).hexdigest()
        return RemovalPlan(
            facts=tuple(covered.values()),
            optional=tuple(optional),
            rows=found,
            digest=digest,
            edits={row: text for texts in edits.values() for row, text in texts.items()},
            fingerprints=fingerprints,
            match=match,
            rules=rules,
        )

    # --- the facts ----------------------------------------------------- #

    def _facts(self, *where: ColumnElement[bool]) -> list[FactData]:
        rows = self.session.scalars(
            select(WorldFact)
            .where(
                WorldFact.workspace_id == self.workspace_id,
                WorldFact.removed_at.is_(None),
                *where,
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        )
        return [_fact_data(row) for row in rows]

    def _same_thing(self, entity_id: uuid.UUID) -> list[uuid.UUID]:
        return self.world._closure_ids(self.world._resolve_id(entity_id, self.merges), self.merges)

    def _named_in(self, covered: dict[uuid.UUID, FactData]) -> set[uuid.UUID]:
        """The things ``covered`` is about, in whichever of their merged forms."""
        ends = {e for f in covered.values() for e in (f.subject_id, f.object_id) if e is not None}
        return {same for end in ends for same in self._same_thing(end)}

    def _covered(
        self, seeds: Sequence[uuid.UUID]
    ) -> tuple[dict[uuid.UUID, FactData], set[uuid.UUID], set[uuid.UUID]]:
        """The facts that go: versions, copies and what was worked out from them.

        Then which of them were chosen, and the things nothing else is said of. Those lose
        their names, which may be used again: only what was chosen stays away. What a
        person's rule gave goes too, but may come back while other facts make it so.
        """
        # shortcut: reads every proof of the workspace; by premise once there are too many.
        proofs: dict[uuid.UUID, set[uuid.UUID]] = {}
        for derived, rule, premises in self.session.execute(
            select(
                WorldDerivation.fact_id, WorldDerivation.rule, WorldDerivation.premise_ids
            ).where(WorldDerivation.workspace_id == self.workspace_id)
        ):
            if rule.startswith(PREFIX) and derived not in seeds:
                self.by_rule.add(derived)
            for premise in premises:
                proofs.setdefault(uuid.UUID(str(premise)), set()).add(derived)

        # And a fact in a document's words with the one it gave in the vocabulary's (#762).
        for said, given in self.session.execute(
            select(WorldFactLink.open_fact_id, WorldFactLink.typed_fact_id).where(
                WorldFactLink.workspace_id == self.workspace_id
            )
        ):
            proofs.setdefault(said, set()).add(given)
            proofs.setdefault(given, set()).add(said)

        covered: dict[uuid.UUID, FactData] = {}
        chosen: set[uuid.UUID] = set()
        todo = set(seeds)
        while True:
            while todo:
                found = self._facts(WorldFact.id.in_(todo))
                todo = set()
                for fact in found:
                    covered[fact.id] = fact
                for fact in found:
                    if fact.id not in self.by_rule:
                        todo |= self._versions(fact) | self._copies(fact)
                    todo |= proofs.get(fact.id, set())
                todo -= set(covered)
            chosen = chosen or set(covered) - self.by_rule
            things, todo = self._left_unsaid(covered)
            if not todo:
                return covered, chosen, things

    def _versions(self, fact: FactData) -> set[uuid.UUID]:
        later = self._facts(WorldFact.supersedes_id == fact.id)
        return {f.id for f in later} | ({fact.supersedes_id} if fact.supersedes_id else set())

    def _copies(self, fact: FactData) -> set[uuid.UUID]:
        """The facts that say the same of the same thing, whenever and in any layer."""
        target = (
            WorldFact.object_id.in_(self._same_thing(fact.object_id))
            if fact.object_id is not None
            else WorldFact.value.is_not(None)
        )
        return {
            other.id
            for other in self._facts(
                WorldFact.subject_id.in_(self._same_thing(fact.subject_id)), target
            )
            if normalise_value(other.value or "") == normalise_value(fact.value or "")
            and (
                (fact.predicate_key is not None and other.predicate_key == fact.predicate_key)
                or normalise_phrase(other.phrase) == normalise_phrase(fact.phrase)
            )
        }

    def _left_unsaid(
        self, covered: dict[uuid.UUID, FactData]
    ) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
        """The things ``covered`` names that no other fact is about, and their names' facts."""
        entities = self.world.repository.entities_by_ids(
            self.workspace_id, {f.subject_id for f in covered.values()}
        )
        candidates = {f.object_id for f in covered.values() if f.object_id is not None} | {
            entity.id for entity in entities.values() if entity.described
        }
        merged = set(self.merges) | set(self.merges.values())
        things: set[uuid.UUID] = set()
        names: set[uuid.UUID] = set()
        for thing in candidates - merged:
            about = [
                fact
                for fact in self._facts(
                    or_(WorldFact.subject_id == thing, WorldFact.object_id == thing)
                )
                if fact.id not in covered
            ]
            if all(f.predicate_key == KNOWN_AS_KEY and f.subject_id == thing for f in about):
                things.add(thing)
                names |= {fact.id for fact in about}
        return things, names

    def _optional(
        self,
        covered: dict[uuid.UUID, FactData],
        stated: dict[uuid.UUID, FactData],
        evidence: Sequence[uuid.UUID],
    ) -> list[FactData]:
        values = {f.value.strip().lower() for f in stated.values() if f.value is not None}
        things = {
            same
            for f in covered.values()
            if f.object_id is not None
            for same in self._same_thing(f.object_id)
        }
        unquoted = select(WorldEvidence.fact_id).where(WorldEvidence.id.in_(list(evidence)))
        return self._facts(
            WorldFact.id.not_in(list(covered)),
            or_(
                func.lower(func.trim(WorldFact.value)).in_(values),
                WorldFact.object_id.in_(things),
                (WorldFact.predicate_key == KNOWN_AS_KEY) & WorldFact.subject_id.in_(things),
                WorldFact.id.in_(unquoted),
            ),
        )[:MAX_OPTIONAL]

    # --- their words --------------------------------------------------- #

    def _names(self, entity_ids: set[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
        """Every name of each thing, whichever of its merged forms has it."""
        same = {entity_id: self._same_thing(entity_id) for entity_id in entity_ids}
        every = {one for ids in same.values() for one in ids}
        of: dict[uuid.UUID, set[str]] = {
            entity.id: {entity.label}
            for entity in self.world.repository.entities_by_ids(self.workspace_id, every).values()
        }
        for fact in self._facts(
            WorldFact.predicate_key == KNOWN_AS_KEY, WorldFact.subject_id.in_(every)
        ):
            of.setdefault(fact.subject_id, set()).add(fact.value or "")
        return {
            entity_id: {name for one in ids for name in of.get(one, ())}
            for entity_id, ids in same.items()
        }

    @staticmethod
    def _targets(fact: FactData, names: dict[uuid.UUID, set[str]]) -> set[str]:
        return names[fact.object_id] if fact.object_id is not None else {fact.value or ""}

    def _statement(self, fact: FactData, names: dict[uuid.UUID, set[str]]) -> list[str]:
        subjects = {str(fact.subject_id)} | names[fact.subject_id]
        targets = self._targets(fact, names)
        if fact.object_id is not None:
            targets = targets | {str(fact.object_id)}
        if fact.predicate_key == KNOWN_AS_KEY:  # a new thing by that name is that name too
            subjects |= targets
        relations = {fact.phrase, fact.predicate_key or fact.phrase}
        return sorted(Removals(self.key).statement(subjects, relations, targets))

    def _live_evidence(self, *where: ColumnElement[bool]) -> list[WorldEvidence]:
        rows = self.session.scalars(
            select(WorldEvidence).where(
                WorldEvidence.workspace_id == self.workspace_id,
                WorldEvidence.quote.not_in((REMOVED_TEXT, ALSO_ENTERED)),
                *where,
            )
        )
        return list(rows)

    def _quotes(self, rows: Sequence[WorldEvidence]) -> dict[uuid.UUID, dict[str, Any]]:
        """The hashes of each row's quote, as it stands in its document."""
        texts: dict[str, list[str]] = {}
        for ref, text in self.session.execute(
            select(WorldDocument.source_ref, WorldDocument.text).where(
                WorldDocument.workspace_id == self.workspace_id,
                WorldDocument.source_ref.in_({row.source_ref for row in rows}),
                WorldDocument.text.is_not(None),
            )
        ):
            texts.setdefault(ref, []).append(text or "")
        out: dict[uuid.UUID, dict[str, Any]] = {}
        for row in rows:
            found = {
                quote
                for text in texts.get(row.source_ref, ())
                for part in _parts(row.quote, text)
                for quote in widened(part, text)
            }
            if len(words(row.quote).split()) >= 5:
                found.add(row.quote)
            hashes = [digest for quote in found for digest in Removals(self.key).quote(quote)]
            if hashes:
                out[row.id] = {"quotes": sorted(hashes)}
        return out

    # --- the rows that hold them --------------------------------------- #

    def _evidence(self, own: Sequence[WorldEvidence], match: _Match) -> list[uuid.UUID]:
        others = self._live_evidence(holds_any(match.needles, WorldEvidence.quote)) if own else []
        return [row.id for row in own] + [row.id for row in others if match.holds(row.quote)]

    def _drops(self, match: _Match) -> list[uuid.UUID]:
        rows = self.session.execute(
            select(WorldExtractionDrop.id, WorldExtractionDrop.item).where(
                WorldExtractionDrop.workspace_id == self.workspace_id,
                holds_any(match.all_needles, WorldExtractionDrop.item),
            )
        )
        return [
            row_id
            for row_id, item in rows
            if item and (match.holds(item) or match.quotes.stated_in(item))
        ]

    def _proposals(self, covered: dict[uuid.UUID, FactData], match: _Match) -> list[uuid.UUID]:
        made = {fact.proposal_id for fact in covered.values() if fact.proposal_id is not None}
        things = {str(thing) for thing in self._named_in(covered)}
        rows = self.session.scalars(
            select(WorldProposal).where(
                WorldProposal.workspace_id == self.workspace_id,
                or_(
                    WorldProposal.id.in_(made),
                    WorldProposal.fact_id.in_(list(covered)),
                    holds_any(
                        match.all_needles,
                        WorldProposal.payload,
                        WorldProposal.rationale,
                        WorldProposal.decision_reason,
                    ),
                ),
            )
        )
        out = []
        for row in rows:
            statement = row.payload.get("statement")
            said = isinstance(statement, dict) and match.quotes.stated_in(statement)
            free = (row.payload, row.rationale, row.decision_reason or "")
            # Why two things may be one is a model's own words about their facts.
            to_merge = {row.payload.get("survivor_id"), row.payload.get("merged_id")}
            of_it = not things.isdisjoint(to_merge) and match.says_any(free)
            if row.id in made or row.fact_id in covered or said or of_it or match.holds(free):
                out.append(row.id)
        return out

    def _opinions(self, proposals: Sequence[uuid.UUID], match: _Match) -> list[uuid.UUID]:
        """What a model thought of those suggestions, and where it repeats what goes."""
        rows = self.session.execute(
            select(WorldOpinion.id, WorldOpinion.proposal_id, WorldOpinion.reason).where(
                WorldOpinion.workspace_id == self.workspace_id,
                or_(
                    WorldOpinion.proposal_id.in_(proposals),
                    holds_any(match.all_needles, WorldOpinion.reason),
                ),
            )
        )
        return [
            row_id
            for row_id, proposal_id, reason in rows
            if proposal_id in proposals or match.holds(reason) or match.says_any(reason)
        ]

    def _decisions(self, covered: dict[uuid.UUID, FactData], match: _Match) -> list[uuid.UUID]:
        ids = {str(fact_id) for fact_id in covered}
        rows = self.session.scalars(
            select(WorldDecision).where(WorldDecision.workspace_id == self.workspace_id)
        )
        return [
            row.id
            for row in rows
            # An approval of a spec holds ids and moments, and nothing that a fact says (#775).
            if not (row.key or "").startswith("spec:")
            and (
                match.holds(free := (row.title, row.outcome, row.links))
                or (not ids.isdisjoint(map(str, row.fact_ids)) and match.says_any(free))
            )
        ]

    def _merge_rows(self, covered: dict[uuid.UUID, FactData], match: _Match) -> list[uuid.UUID]:
        things = self._named_in(covered)
        rows = self.session.scalars(
            select(WorldEntityMerge).where(WorldEntityMerge.workspace_id == self.workspace_id)
        )
        return [
            row.id
            for row in rows
            if match.holds(free := (row.reason, row.revert_reason or ""))
            or (not things.isdisjoint((row.survivor_id, row.merged_id)) and match.says_any(free))
        ]

    @staticmethod
    def _repeated(
        stated: dict[uuid.UUID, FactData], names: dict[uuid.UUID, set[str]], match: _Match
    ) -> _Match:
        """What a rule, or what it gave, may not repeat: a quote or a value.

        Not for a label, or a value that was read as a number, a date or a choice: a rule
        that has the same one says nothing of whose it is.
        """
        return match._replace(
            values=frozenset(
                words(text)
                for fact in stated.values()
                if fact.predicate_key != LABEL_KEY
                and (fact.value_norm is None or fact.value_norm["type"] == "unread")
                for text in _Planner._targets(fact, names)
            )
        )

    def _given_with(self, said: _Match) -> dict[uuid.UUID, FactData]:
        """What people's rules gave, of anything, that repeats it."""
        given = select(WorldDerivation.fact_id).where(
            WorldDerivation.workspace_id == self.workspace_id,
            WorldDerivation.rule.startswith(PREFIX),
        )
        return {
            fact.id: fact
            for fact in self._facts(
                WorldFact.id.in_(given), holds_any(said.all_needles, WorldFact.value)
            )
            if said.holds(fact.value) or said.says_any(fact.value)
        }

    def _rules(self, said: _Match) -> dict[uuid.UUID, tuple[str, dict[str, Any]]]:
        """The rules that repeat it, and what they are left with."""

        def left(text: str) -> str:
            return REMOVED_TEXT if said.holds(text) or said.says_any(text) else text

        def values(item: Any) -> Any:
            """Its values and labels; the rest of a definition is words of the vocabulary."""
            if isinstance(item, dict):
                return {
                    key: _mapped(part, left) if key in ("value", "label") else values(part)
                    for key, part in item.items()
                }
            return [values(part) for part in item] if isinstance(item, list) else item

        rows = self.session.scalars(
            select(WorldRule).where(WorldRule.workspace_id == self.workspace_id)
        )
        found = {}
        for row in rows:
            kept = (left(row.name), values(row.definition))
            if kept != (row.name, row.definition) or left(row.problem or "") != (row.problem or ""):
                found[row.id] = kept
        return found

    def _labels(
        self, covered: dict[uuid.UUID, FactData], things: set[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """The things that lose their label, each with the name it keeps."""
        out = dict.fromkeys(things, REMOVED_TEXT)
        gone = self._gone_names(covered)
        entities = self.world.repository.entities_by_ids(self.workspace_id, gone)
        kept = self._facts(
            WorldFact.predicate_key == KNOWN_AS_KEY,
            WorldFact.subject_id.in_(list(gone)),
            WorldFact.id.not_in(list(covered)),
            WorldFact.invalidated_at.is_(None),
        )
        for entity_id, entity in entities.items():
            if entity_id not in out and normalise_value(entity.label) in gone[entity_id]:
                left = (f.value for f in kept if f.subject_id == entity_id and f.value)
                out[entity_id] = next(left, REMOVED_TEXT)
        return out

    @staticmethod
    def _gone_names(covered: dict[uuid.UUID, FactData]) -> dict[uuid.UUID, set[str]]:
        """The names each thing is no longer known as."""
        gone: dict[uuid.UUID, set[str]] = {}
        for fact in covered.values():
            if fact.predicate_key == KNOWN_AS_KEY:
                gone.setdefault(fact.subject_id, set()).add(normalise_value(fact.value or ""))
        return gone

    def _past_names(
        self, covered: dict[uuid.UUID, FactData], things: set[uuid.UUID]
    ) -> list[uuid.UUID]:
        """What things were called before a person renamed them, where that name goes (#755)."""
        gone = self._gone_names(covered)
        rows = self.session.scalars(
            select(WorldEntityPast).where(
                WorldEntityPast.workspace_id == self.workspace_id,
                WorldEntityPast.entity_id.in_(list(things | set(gone))),
            )
        )
        return [
            row.id
            for row in rows
            if row.entity_id in things or normalise_value(row.label) in gone.get(row.entity_id, ())
        ]

    def _documents(self, match: _Match) -> dict[uuid.UUID, str]:
        rows = self.session.execute(
            select(WorldDocument.id, WorldDocument.text, WorldDocument.title).where(
                WorldDocument.workspace_id == self.workspace_id,
                holds_any(match.needles, WorldDocument.text, WorldDocument.title),
            )
        ).all()
        mask = match.quotes.mask
        return {
            row_id: mask(text or "")
            for row_id, text, title in rows
            if mask(text or "") != (text or "") or mask(title or "") != (title or "")
        }

    def _places(
        self,
        match: _Match,
        documents: Sequence[uuid.UUID],
        of: type[RetrievalChunk] | type[RetrievalChunkPast],
    ) -> set[tuple[uuid.UUID | None, str | None]]:
        """The source and path of every text that may hold a quote."""
        hold = select(of.knowledge_source_id, of.path).where(
            of.workspace_id == self.workspace_id,
            holds_any(match.needles, of.content, of.chunk_metadata["title"].as_string()),
        )
        read_from = select(WorldDocument.knowledge_source_id, WorldDocument.path).where(
            WorldDocument.id.in_(documents)
        )
        return {
            (source_id, path)
            for query in (hold, read_from)
            for source_id, path in self.session.execute(query)
        }

    def _repeats(
        self,
        covered: dict[uuid.UUID, FactData],
        names: dict[uuid.UUID, set[str]],
        match: _Match,
    ) -> Callable[[object], bool]:
        """Whether something repeats a quote, or a fact's value beside a name of what it is
        about. A value alone says nothing of that fact: the words can be a person's own notes.
        """
        pairs = []
        for fact in covered.values():
            values = {words(text) for text in self._targets(fact, names)} - {""}
            # That a thing has a name takes another of its names to say.
            about = {words(name) for name in names[fact.subject_id]} - {""}
            if fact.predicate_key == KNOWN_AS_KEY:
                about -= values
            pairs.append((about, values))

        def repeats(item: object) -> bool:
            texts = [f" {words(text)} " for text in strings(item)]
            return match.holds(item) or any(
                any(f" {name} " in text for name in about)
                and any(f" {value} " in text for value in values)
                for text in texts
                for about, values in pairs
            )

        return repeats

    def _scenarios(
        self,
        covered: dict[uuid.UUID, FactData],
        names: dict[uuid.UUID, set[str]],
        repeats: Callable[[object], bool],
        match: _Match,
    ) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, str]]:
        """The scenarios' names, and what their changes say, that go (#783): what replaces such
        a fact, says it again, or has its value beside a thing it is about."""
        titles = self.session.execute(
            select(WorldScenario.id, WorldScenario.name).where(
                WorldScenario.workspace_id == self.workspace_id,
                holds_any(match.all_needles, WorldScenario.name),
            )
        )
        of = WorldScenarioChange
        # A change names a thing by its id, or by a name.
        about = {str(thing) for thing in self._named_in(covered)}
        about |= {words(name) for fact in covered.values() for name in names[fact.subject_id]}
        rows = self.session.scalars(
            select(of).where(
                of.workspace_id == self.workspace_id,
                or_(of.fact_id.in_(list(covered)), holds_any(match.all_needles, of.payload)),
            )
        )

        def goes(change: WorldScenarioChange) -> bool:
            return bool(change.payload) and (
                change.fact_id in covered
                or match.holds(change.payload)
                or match.quotes.stated_in(change.payload)
                or (
                    match.says_any(change.payload)
                    and any(
                        text in about or words(text) in about for text in strings(change.payload)
                    )
                )
            )

        return (
            {row_id: REMOVED_TEXT for row_id, name in titles if repeats(name)},
            {row.id: REMOVED_TEXT for row in rows if goes(row)},
        )

    def _chats(
        self,
        covered: dict[uuid.UUID, FactData],
        repeats: Callable[[object], bool],
        match: _Match,
        read: _Read,
        asked: set[str],
    ) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, str]]:
        """The chat messages and titles that go (#774), in every conversation of the workspace.

        Those that rest on such a fact, for they say it in their own words, and those that
        repeat it, in their sources too. Only a chat that read a database is held to more, as
        the question itself is: its rows name no fact.
        """
        of = WorldMessage
        cites = [cast(of.sources, Text).contains(str(fact_id)) for fact_id in covered]
        ids = {str(fact_id) for fact_id in covered}

        # An answer need not cite the rows, and an earlier removal took the sources of what it
        # blanked: a chat with one of the questions that go, or a blank message, counts too.
        in_database = set(
            self.session.scalars(
                select(of.conversation_id).where(
                    of.workspace_id == self.workspace_id,
                    or_(
                        cast(of.sources, Text).contains('"kind": "rows"'),
                        of.text.in_({REMOVED_TEXT, *asked}),
                    ),
                )
            )
        )
        messages = self.session.scalars(
            select(of).where(
                of.workspace_id == self.workspace_id,
                or_(holds_any(read.needles, of.text, of.sources), *cites),
            )
        )
        titles = self.session.execute(
            select(WorldConversation.id, WorldConversation.title).where(
                WorldConversation.workspace_id == self.workspace_id,
                holds_any(read.needles, WorldConversation.title),
            )
        )
        return (
            {
                row.id: REMOVED_TEXT
                for row in messages
                if repeats((row.text, row.sources))
                or any(s["id"] in ids for s in row.sources)
                or (row.conversation_id in in_database and read.goes((row.text, row.sources)))
            },
            {
                row_id: REMOVED_TEXT
                for row_id, title in titles
                if repeats(title) or (row_id in in_database and read.goes(title))
            },
        )

    def _read_in_database(
        self,
        covered: dict[uuid.UUID, FactData],
        names: dict[uuid.UUID, set[str]],
        lost: set[str],
        match: _Match,
    ) -> _Read:
        """What goes of a question to a connected database and of its answer (#786).

        That is a quote, a name or a value that goes. A short number, such as 40, can be about
        anything: it counts only beside its subject.
        """
        gone = lost | {
            words(fact.value or "")
            for fact in covered.values()
            if fact.predicate_key == KNOWN_AS_KEY
        }
        long = {value for value in match.values if not re.fullmatch(r"\d{1,4}", value)}
        alone = match._replace(values=frozenset(gone | long))
        facts = [
            (
                match._replace(values=frozenset(map(words, names[fact.subject_id]))),
                match._replace(values=frozenset(map(words, self._targets(fact, names)))),
            )
            for fact in covered.values()
        ]
        return _Read(
            needles=[*match.all_needles, *map(needle, gone)],
            goes=lambda said: (
                match.holds(said)
                or alone.says_any(said)
                or any(subject.says_any(said) and value.says_any(said) for subject, value in facts)
            ),
        )

    def _asked(self, read: _Read) -> dict[uuid.UUID, str]:
        """The questions to a connected database that repeat what goes (#786), as asked."""
        of = WorldDatabaseQuestion
        rows = self.session.scalars(
            select(of).where(
                of.workspace_id == self.workspace_id,
                holds_any(read.needles, of.question, of.parameters, of.error),
            )
        )
        texts = {row.id: (row.question, row.parameters, row.error or "") for row in rows}
        return {row_id: said[0] for row_id, said in texts.items() if read.goes(said)}

    def _passages(self, match: _Match, documents: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """The search passages that hold a quote, or part of one cut between two of them."""
        if not match.needles:
            return {}
        of = RetrievalChunk
        out: dict[uuid.UUID, str] = {}
        for source_id, path in self._places(match, documents, of):
            rows = self.session.scalars(
                select(of).where(
                    of.knowledge_source_id == source_id, of.path.is_not_distinct_from(path)
                )
            ).all()
            out |= _masked(match, path, sorted(rows, key=in_document))
        return out

    def _past_passages(self, match: _Match, documents: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Those that a search at a past date finds (#781), put together as they stood then."""
        if not match.needles:
            return {}
        out: dict[uuid.UUID, str] = {}
        for source_id, path in self._places(match, documents, RetrievalChunkPast):
            rows: list[Passage] = []
            for of in (RetrievalChunkPast, RetrievalChunk):
                rows += self.session.scalars(
                    select(of)
                    .where(of.knowledge_source_id == source_id, of.path.is_not_distinct_from(path))
                    .options(defer(of.embedding), defer(of.tsv))
                )
            out |= _masked_then(match, path, rows)
        return out


def _masked(match: _Match, path: str | None, rows: Sequence[Passage]) -> dict[uuid.UUID, str]:
    """The text, without it, of each of one document's passages that holds a quote, or whose
    title does."""
    texts = mask_passages(match.quotes, path, rows)
    return {
        row.id: text
        for row, text in zip(rows, texts, strict=True)
        if text != row.content or match.quotes.mask(title_of(row)) != title_of(row)
    }


def _masked_then(match: _Match, path: str | None, rows: Sequence[Passage]) -> dict[uuid.UUID, str]:
    """:func:`_masked` for the past ones of ``rows``, whatever stood beside them when.

    A document can have thousands of versions, most of which repeat the last one. So it is
    read again only around a passage that may hold a quote, and only with new neighbours.
    """
    hold = {row.id for row in rows if match.may_hold(f"{title_of(row)}\n{row.content}")}
    events: dict[datetime, tuple[list[Passage], list[Passage]]] = {}
    for row in rows if hold else ():
        events.setdefault(row.created_at, ([], []))[1].append(row)
        if isinstance(row, RetrievalChunkPast):
            events.setdefault(row.gone_at, ([], []))[0].append(row)
    then: list[Passage] = []
    sizes: dict[uuid.UUID, int] = {}

    def reach(at: int, step: int) -> int:
        """The last of the neighbours on one side that can share a quote with a passage, or
        the cells of a row."""
        room = match.quotes.longest - 1
        while 0 <= at + step < len(then):
            row = then[at + step]
            if room <= 0 and not one_row(path, then[at], row):
                break
            at += step
            if row.id not in sizes:
                sizes[row.id] = least_words(path, row.content)
            room -= sizes[row.id]
        return at

    seen: set[tuple[uuid.UUID, ...]] = set()
    out: dict[uuid.UUID, str] = {}
    for moment in sorted(events):
        gone, came = events[moment]
        for row in came:
            bisect.insort(then, row, key=in_document)
        for row in gone:
            if row in then:  # not so where two clocks disagree
                then.remove(row)
        for at, row in enumerate(then):
            if row.id not in hold:
                continue
            near = then[reach(at, -1) : reach(at, 1) + 1]
            ids = tuple(one.id for one in near)
            if ids not in seen:
                seen.add(ids)
                out |= _masked(match, path, near)
    past = {row.id for row in rows if isinstance(row, RetrievalChunkPast)}
    return {row_id: text for row_id, text in out.items() if row_id in past}


class _Match(NamedTuple):
    """What to look for: the quotes, and the statements, that go."""

    quotes: Removals
    exact: frozenset[str]
    values: frozenset[str]
    #: A word of each quote, to look for in the database first; ``None`` is any word.
    needles: list[str | None]

    @property
    def all_needles(self) -> list[str | None]:
        return [*self.needles, *map(needle, self.values)]

    def may_hold(self, text: str) -> bool:
        """A first cut, as :func:`~scf_world.documents.holds_any` makes it in the database."""
        lower = text.lower()
        return any(word is None or word in lower for word in self.needles)

    def holds(self, item: object) -> bool:
        """Whether it repeats a quote."""
        return self.quotes.found_in(item) or any(words(t) in self.exact for t in strings(item))

    def says_any(self, item: object) -> bool:
        """Whether it repeats a value, in so many words."""
        return any(
            f" {value} " in f" {words(text)} "
            for text in strings(item)
            for value in self.values
            if value
        )


class _Read(NamedTuple):
    """What goes of what was read in a database: words to look for first, and the rule."""

    needles: list[str | None]
    goes: Callable[[object], bool]


def _mapped(item: Any, change: Callable[[str], str]) -> Any:
    """``item`` with ``change`` made to every text in it."""
    if isinstance(item, str):
        return change(item)
    if isinstance(item, dict):
        return {key: _mapped(value, change) for key, value in item.items()}
    if isinstance(item, list):
        return [_mapped(value, change) for value in item]
    return item


# --- taking it away -------------------------------------------------------- #


def remove_fact(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    fact_id: uuid.UUID,
    *,
    also: Iterable[uuid.UUID] = (),
    digest: str,
    reason_kind: str,
    actor: str,
) -> tuple[uuid.UUID, RemovalPlan]:
    """Remove what ``digest`` stands for, all of it or none; the removal's id, and what went.

    Raises :class:`RemovalChangedError` when that is no longer what would go.
    """
    repo, session = world.repository, world.session
    repo.lock_names(workspace_id)
    plan = plan_removal(world, workspace_id, fact_id, also=also)
    if plan.digest != digest:
        raise RemovalChangedError(plan)
    now = world._now()
    request_id = uuid.uuid4()
    for table in _BLANKED:
        session.add_all(
            WorldRemoval(
                workspace_id=workspace_id,
                request_id=request_id,
                target_table=table,
                target_id=row_id,
                actor=actor,
                reason_kind=reason_kind,
                fingerprints=plan.fingerprints.get(row_id, {}),
                created_at=now,
                updated_at=now,
            )
            for row_id in plan.rows[table]
        )
    session.flush()

    _blank_facts(session, plan, now=now)
    for table, model in _BLANKED.items():
        if table in REMOVAL_BLANKS and table != "world_fact":
            session.execute(
                update(model)
                .where(model.id.in_(plan.rows[table]))
                .values(**REMOVAL_BLANKS[table], updated_at=now)
                .execution_options(synchronize_session=False)
            )
    session.expire_all()
    _blank_proposals(session, plan, actor=actor, now=now)
    for merge in session.scalars(
        select(WorldEntityMerge).where(WorldEntityMerge.id.in_(plan.rows["world_entity_merge"]))
    ):
        merge.reason = REMOVED_TEXT
        merge.revert_reason = merge.revert_reason and REMOVED_TEXT
    for rule in session.scalars(select(WorldRule).where(WorldRule.id.in_(plan.rows["world_rule"]))):
        name, definition = plan.rules[rule.id]
        blocks = not rule.enabled and rule.problem is not None
        if definition != rule.definition:  # it no longer says what its writer meant
            blocks, rule.enabled = blocks or rule.enabled, False
        rule.name, rule.definition = name, definition
        rule.problem = REPEATED if blocks else None
        rule.version += 1
        note_change(session, workspace_id)
    for entity in session.scalars(
        select(WorldEntity).where(WorldEntity.id.in_(plan.rows["world_entity"]))
    ):
        entity.label = plan.edits[entity.id]
        entity.described_in = None
    for document in session.scalars(
        select(WorldDocument).where(WorldDocument.id.in_(plan.rows["world_document"]))
    ):
        if document.title is not None:
            document.title = plan.match.quotes.mask(document.title)
        if document.text is not None:
            document.text = plan.edits[document.id]
            document.content_hash = content_hash(document.text)
        if document.status == "running":  # its reader has the words: it is to start again
            document.status, document.lease_until = "pending", None
    for speaker in session.scalars(
        select(WorldSpeaker).where(WorldSpeaker.workspace_id == workspace_id)
    ):
        if plan.match.quotes.mask(speaker.name) != speaker.name:
            session.delete(speaker)  # and is "Speaker 1" again
    session.execute(
        update(WorldMessage)
        .where(WorldMessage.id.in_(plan.rows["world_message"]))
        .values(text=REMOVED_TEXT, sources=[], updated_at=now)
    )
    session.execute(
        update(WorldConversation)
        .where(WorldConversation.id.in_(plan.rows["world_conversation"]))
        .values(title=REMOVED_TEXT, updated_at=now)
    )
    session.execute(
        update(WorldScenario)
        .where(WorldScenario.id.in_(plan.rows["world_scenario"]))
        .values(name=REMOVED_TEXT, updated_at=now)
    )
    session.execute(
        update(WorldScenarioChange)
        .where(WorldScenarioChange.id.in_(plan.rows["world_scenario_change"]))
        .values(payload={}, updated_at=now)
    )
    for asked in session.scalars(
        select(WorldDatabaseQuestion).where(
            WorldDatabaseQuestion.id.in_(plan.rows["world_database_question"])
        )
    ):
        asked.question, asked.parameters = REMOVED_TEXT, []
        asked.error = asked.error and REMOVED_TEXT
    # Its words are in the numbers of the things it names, and of those near them. The next
    # comparison makes them again; what was judged stays judged.
    session.execute(delete(WorldEntityVector).where(WorldEntityVector.workspace_id == workspace_id))
    session.flush()
    _rewrite_passages(world, plan)
    _forget_responses(session, plan)

    gone = {fact.predicate_key for fact in plan.facts if fact.is_live and fact.predicate_key}
    for key in sorted(gone):
        relation: RelationDef | None = world.get_relation(workspace_id, key)
        world._close_after(workspace_id, relation, now=now)
    if reason_kind == "added_by_mistake":
        world._taken_back(workspace_id, [fact.proposal_id for fact in plan.facts])
    return request_id, plan


def _blank_facts(session: Session, plan: RemovalPlan, *, now: datetime) -> None:
    for fact in plan.facts:
        ended = (
            {"invalidated_at": now, "invalidated_reason": InvalidatedReason.REMOVED.value}
            if fact.is_live
            else {}
        )
        session.execute(
            update(WorldFact)
            .where(WorldFact.id == fact.id)
            .values(
                **REMOVAL_BLANKS["world_fact"],
                dedup_key=f"removed:{fact.id}",
                removed_at=now,
                updated_at=now,
                **ended,
            )
            .execution_options(synchronize_session=False)
        )


def _blank_proposals(session: Session, plan: RemovalPlan, *, actor: str, now: datetime) -> None:
    for row in session.scalars(
        select(WorldProposal).where(WorldProposal.id.in_(plan.rows["world_proposal"]))
    ):
        row.payload, row.rationale = {}, REMOVED_TEXT
        if row.status == ProposalStatus.PROPOSED.value:  # nothing is left to accept
            row.status = ProposalStatus.REJECTED.value
            row.decided_by, row.decided_at = actor, now
            row.decision_reason = REMOVED_TEXT
        elif row.decision_reason is not None:
            row.decision_reason = REMOVED_TEXT


def passages(world: WorldModelService) -> PgVectorStore:
    """The search passages, changed in ``world``'s own transaction."""
    connection = world.session.connection()
    return PgVectorStore(
        lambda: Session(bind=connection, join_transaction_mode="create_savepoint"),
        None,  # their vectors are made at the next sync: no model call in a transaction
        removal_key=world.repository.removal_key,
    )


def _rewrite_passages(world: WorldModelService, plan: RemovalPlan) -> None:
    """Put each masked passage in the index and take the old one out, in this transaction."""
    session = world.session
    store = passages(world)
    by_source: dict[uuid.UUID, list[RetrievalChunk]] = {}
    for row in session.scalars(
        select(RetrievalChunk).where(RetrievalChunk.id.in_(plan.rows["retrieval_chunk"]))
    ):
        by_source.setdefault(row.knowledge_source_id, []).append(row)
    for source_id, rows in by_source.items():
        chunks = [
            Chunk(
                content=plan.edits[row.id],
                chunk_type=ChunkType(row.chunk_type.value),
                path=row.path,
                start_line=row.start_line,
                end_line=row.end_line,
                language=row.language,
                weight=row.weight,
                # With only another title, it must not pass for the row it replaces.
                content_hash=content_hash(f"{row.id}\0{row.content}")
                if plan.edits[row.id] == row.content
                else None,
                metadata=_mapped(row.chunk_metadata or {}, plan.match.quotes.mask),
            )
            for row in rows
        ]
        written = store.index(str(source_id), chunks)
        if written.errors:
            raise RuntimeError("the search passages could not be rewritten")
        store.delete_chunk_ids(str(source_id), [row.id for row in rows])
        store.refresh_counts(str(source_id))
    # What was replaced since is not rewritten: a search at a past date finds it no more. Last,
    # so that it takes what a sync that ran meanwhile moved here from the index.
    session.execute(
        delete(RetrievalChunkPast)
        .where(
            RetrievalChunkPast.id.in_(
                [*plan.rows["retrieval_chunk_past"], *plan.rows["retrieval_chunk"]]
            )
        )
        .execution_options(synchronize_session=False)
    )
    session.expire_all()


def _forget_responses(session: Session, plan: RemovalPlan) -> None:
    """Delete the stored answers of the API that name a row it changed, or repeat a quote."""
    # An answer with an opinion names the suggestion it is on, not the opinion's own row.
    judged = select(WorldOpinion.proposal_id).where(WorldOpinion.id.in_(plan.rows["world_opinion"]))
    changed = {str(row_id) for ids in plan.rows.values() for row_id in ids}
    changed |= {str(proposal_id) for proposal_id in session.scalars(judged)}
    # An answer with a scenario's changes names the scenario, and an added fact by its words only.
    of = WorldScenarioChange
    tried = select(of.scenario_id).where(of.id.in_(plan.rows["world_scenario_change"]))
    changed |= {str(scenario_id) for scenario_id in session.scalars(tried)}
    for row in session.scalars(select(IdempotencyKey)):
        body = base64.b64decode(row.response.get("body_b64", "")).decode(errors="replace")
        if plan.match.holds(body) or any(row_id in body for row_id in changed):
            session.delete(row)
    session.flush()


__all__ = [
    "MAX_OPTIONAL",
    "REASON_KINDS",
    "RemovalChangedError",
    "RemovalPlan",
    "plan_removal",
    "remove_fact",
]
