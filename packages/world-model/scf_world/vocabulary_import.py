"""Adds a vocabulary file's kinds and relations to a workspace, and takes them out (#787).

First a preview, which changes nothing: what is new, and what differs from an entry the
workspace has. What is there stays as it is unless a person chooses the file's version.
An import is all or nothing.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path
from typing import Literal, NamedTuple

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from scf_db.models import WorldClass, WorldRelation, WorldVocabularyImport
from scf_world import linking
from scf_world.ledger import (
    SYSTEM_RELATIONS,
    ClassDef,
    ConflictError,
    NotFoundError,
    RelationDef,
    WorldValidationError,
)
from scf_world.service import VocabularyChange, WorldModelService
from scf_world.vocabulary import VALUE, _loops
from scf_world.vocabulary_file import Unused, VocabularyFile, read_vocabulary

__all__ = [
    "Entry",
    "ImportPlan",
    "ImportResult",
    "Pack",
    "apply_import",
    "content_hash",
    "list_imports",
    "packs",
    "preview_import",
    "take_out",
]

EntrySort = Literal["class", "relation"]
Definition = ClassDef | RelationDef
#: How many of the entries in the way a refusal names.
_NAMED = 20


class Entry(NamedTuple):
    """A kind (``class``) or a relation, by its key."""

    sort: EntrySort
    key: str


@dataclass(frozen=True)
class ImportPlan:
    """What an import would do. ``version`` stands for the vocabulary it was compared with."""

    version: str
    new: dict[Entry, Definition]
    #: What is there, and what the file says instead.
    different: dict[Entry, tuple[Definition, Definition]]
    unused: list[Unused]
    #: The import of this same file, when there is one. What is missing now is ``new``.
    already: uuid.UUID | None = None


@dataclass(frozen=True)
class ImportResult:
    row: WorldVocabularyImport
    #: Whether this call made it: the same file twice is one import.
    created: bool
    added: int = 0
    changes: tuple[VocabularyChange[ClassDef] | VocabularyChange[RelationDef], ...] = ()


@dataclass(frozen=True)
class Pack:
    """A vocabulary that ships with SCF."""

    key: str
    file: VocabularyFile
    content_hash: str


@cache
def packs() -> dict[str, Pack]:
    """The vocabularies in ``packs/``, written for SCF under its own licence."""
    found = {}
    for path in sorted((Path(__file__).parent / "packs").glob("*.ttl")):
        data = path.read_bytes()
        found[path.stem] = Pack(path.stem, read_vocabulary(data, "turtle"), content_hash(data))
    return found


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _version(classes: Mapping[str, ClassDef], relations: Mapping[str, RelationDef]) -> str:
    entries: list[ClassDef | RelationDef] = [*classes.values(), *relations.values()]
    rows = [{**asdict(entry), "id": None} for entry in entries]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


# --- comparing ------------------------------------------------------------- #


class _Names:
    """Which key each address in the file has in this workspace."""

    def __init__(
        self, workspace_id: uuid.UUID, sort: EntrySort, here: Mapping[str, Definition]
    ) -> None:
        word = "kind" if sort == "class" else "relation"
        self._own = f"urn:scf:{workspace_id}:{word}:"
        self._here = here
        self._by_address = {entry.iri: key for key, entry in here.items() if entry.iri}
        self._given: dict[str, str] = {}

    def give(self, entries: Sequence[tuple[str, str]]) -> None:
        """Give each (address, key) its key: what has that address or name here, or a new one."""
        self._given = {
            address: known for address, _ in entries if (known := self._known(address)) is not None
        }
        taken = set(self._given.values())
        for address, wanted in entries:
            if address in self._given:
                continue
            key, number = wanted, 2
            while key in taken or key in (*SYSTEM_RELATIONS, VALUE):
                end = f"_{number}"
                key, number = wanted[: 40 - len(end)] + end, number + 1
            self._given[address] = key
            taken.add(key)

    def _known(self, address: str) -> str | None:
        if (key := self._by_address.get(address)) is not None:
            return key
        key = address.removeprefix(self._own)
        return key if key != address and key in self._here else None

    def address(self, address: str) -> str | None:
        """What an entry keeps as its address; none for this workspace's own export."""
        return None if address.startswith(self._own) else address

    def find(self, address: str) -> str | None:
        if address.startswith("urn:scf:"):
            for key in SYSTEM_RELATIONS:
                if address.endswith(f":relation:{key}"):
                    return key
        return self._given.get(address) or self._known(address)


class _Reading:
    """The file's entries, in this workspace's keys."""

    def __init__(
        self,
        workspace_id: uuid.UUID,
        file: VocabularyFile,
        classes: Mapping[str, ClassDef],
        relations: Mapping[str, RelationDef],
    ) -> None:
        self._kind_names = _Names(workspace_id, "class", classes)
        self._relation_names = _Names(workspace_id, "relation", relations)
        self._kind_names.give([(kind.address, kind.key) for kind in file.kinds])
        self._relation_names.give([(entry.address, entry.key) for entry in file.relations])
        self.outside: Counter[str] = Counter()
        self.classes = {entry.key: entry for entry in self._classes(file)}
        self.relations = {entry.key: entry for entry in self._relations(file)}

    def _find(self, names: _Names, address: str | None) -> str | None:
        if address is None:
            return None
        found = names.find(address)
        if found is None:
            self.outside["a kind or relation that isn't in the file or here"] += 1
        return found

    def _classes(self, file: VocabularyFile) -> Iterator[ClassDef]:
        for kind in file.kinds:
            key = self._kind_names.find(kind.address)
            assert key is not None
            others = [
                tuple(
                    dict.fromkeys(
                        found
                        for address in addresses
                        if (found := self._find(self._kind_names, address)) and found != key
                    )
                )
                for addresses in (kind.parents, kind.disjoint)
            ]
            yield ClassDef(
                key=key,
                label=kind.label,
                parent_keys=others[0],
                disjoint_with=others[1],
                iri=self._kind_names.address(kind.address),
            )

    def _relations(self, file: VocabularyFile) -> Iterator[RelationDef]:
        for entry in file.relations:
            key = self._relation_names.find(entry.address)
            assert key is not None
            end = VALUE if entry.takes_value else self._find(self._kind_names, entry.range)
            yield RelationDef(
                key=key,
                label=entry.label,
                kind=entry.kind,
                domain_class=self._find(self._kind_names, entry.domain),
                range_class=end,
                functional=entry.functional,
                inverse_functional=entry.inverse_functional,
                transitive=entry.transitive,
                symmetric=entry.symmetric,
                asymmetric=entry.asymmetric,
                irreflexive=entry.irreflexive,
                inverse_of=self._find(self._relation_names, entry.inverse_of),
                sub_property_of=self._find(self._relation_names, entry.sub_property_of),
                iri=self._relation_names.address(entry.address),
            )


def _same_class(
    mine: ClassDef,
    theirs: ClassDef,
    my_classes: Mapping[str, ClassDef],
    their_classes: Mapping[str, ClassDef],
) -> bool:
    """Whether both say the same. An exclusion may stand at either of its two kinds."""

    def unsaid(ones: ClassDef, others: Mapping[str, ClassDef], said: Collection[str]) -> bool:
        return any(
            key not in said and not (key in others and ones.key in others[key].disjoint_with)
            for key in ones.disjoint_with
        )

    return (
        (mine.label, set(mine.parent_keys), mine.iri)
        == (theirs.label, set(theirs.parent_keys), theirs.iri)
        and not unsaid(mine, their_classes, theirs.disjoint_with)
        and not unsaid(theirs, my_classes, mine.disjoint_with)
    )


def preview_import(
    service: WorldModelService, workspace_id: uuid.UUID, file: VocabularyFile, *, hash: str
) -> ImportPlan:
    """What importing ``file`` would add, and where it differs from what is there."""
    classes = service._classes_map(workspace_id)
    relations = service._relations_map(workspace_id)
    version = _version(classes, relations)
    same = _import_of(service, workspace_id, hash)
    said = _Reading(workspace_id, file, classes, relations)
    new: dict[Entry, Definition] = {}
    different: dict[Entry, tuple[Definition, Definition]] = {}
    for key, theirs in said.classes.items():
        if (mine := classes.get(key)) is None:
            # The file may say what it excludes at the other kind, which can stay as it is here.
            also = [k for k in classes if key in getattr(said.classes.get(k), "disjoint_with", ())]
            new[Entry("class", key)] = replace(
                theirs, disjoint_with=tuple(dict.fromkeys((*theirs.disjoint_with, *also)))
            )
        elif not _same_class(mine, theirs, classes, said.classes):
            different[Entry("class", key)] = (mine, theirs)
    for key, their_relation in said.relations.items():
        if (my_relation := relations.get(key)) is None:
            new[Entry("relation", key)] = their_relation
            continue
        if their_relation.range_class in (None, VALUE):  # no file says what type a value is
            their_relation = replace(
                their_relation,
                value_type=my_relation.value_type,
                value_unit=my_relation.value_unit,
                value_choices=my_relation.value_choices,
            )
        if replace(my_relation, id=None) != their_relation:
            different[Entry("relation", key)] = (my_relation, their_relation)

    _refuse_loops(*_with(classes, relations, new), changed=new)
    unused = [*file.unused, *(Unused(what=what, count=n) for what, n in said.outside.items())]
    return ImportPlan(version, new, different, unused, already=same.id if same else None)


def _with(
    classes: Mapping[str, ClassDef],
    relations: Mapping[str, RelationDef],
    entries: Mapping[Entry, Definition],
) -> tuple[dict[str, ClassDef], dict[str, RelationDef]]:
    new_classes, new_relations = dict(classes), dict(relations)
    for definition in entries.values():
        if isinstance(definition, ClassDef):
            new_classes[definition.key] = definition
        else:
            new_relations[definition.key] = definition
    return new_classes, new_relations


def _refuse_loops(
    classes: Mapping[str, ClassDef],
    relations: Mapping[str, RelationDef],
    *,
    changed: Collection[Entry],
) -> None:
    above: dict[EntrySort, dict[str, Sequence[str]]] = {
        "class": {key: entry.parent_keys for key, entry in classes.items()},
        "relation": {
            key: (entry.sub_property_of,) if entry.sub_property_of else ()
            for key, entry in relations.items()
        },
    }
    for sort, parents in above.items():
        for loop in _loops(parents):
            if any(Entry(sort, key) in changed for key in loop):
                raise WorldValidationError(
                    f"each of these would be above itself: {', '.join(loop[:_NAMED])}"
                )


# --- changing -------------------------------------------------------------- #


def _import_of(
    service: WorldModelService, workspace_id: uuid.UUID, hash: str
) -> WorldVocabularyImport | None:
    return service.session.scalars(
        select(WorldVocabularyImport).where(
            WorldVocabularyImport.workspace_id == workspace_id,
            WorldVocabularyImport.content_hash == hash,
        )
    ).one_or_none()


def _hold_vocabulary(service: WorldModelService, workspace_id: uuid.UUID) -> None:
    """Until this transaction ends, nobody else changes or removes an entry there is.

    One added meanwhile under a key of the import breaks a unique rule instead.
    """
    for model in (WorldClass, WorldRelation):
        service.session.execute(
            select(model.id)
            .where(model.workspace_id == workspace_id)
            .order_by(model.id)
            .with_for_update()
        )


def apply_import(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    file: VocabularyFile,
    *,
    hash: str,
    name: str,
    version: str,
    use_theirs: Collection[Entry] = (),
    actor_id: uuid.UUID | None,
) -> ImportResult:
    """Add what is new in ``file``, and of what differs only the entries in ``use_theirs``.

    ``version`` is the preview's: a vocabulary that changed since is a ``ConflictError``.
    The same file again puts back what is missing, in the import there is.
    """
    service.repository.lock_names(workspace_id)  # before the rows, as every change does
    _hold_vocabulary(service, workspace_id)
    same = _import_of(service, workspace_id, hash)
    plan = preview_import(service, workspace_id, file, hash=hash)
    if same is not None and not plan.new and plan.different.keys().isdisjoint(use_theirs):
        return ImportResult(same, created=False)  # Sent twice: there is nothing left to do.
    if plan.version != version:
        raise ConflictError("the vocabulary changed since the preview: look at it again")
    if unknown := set(use_theirs) - plan.different.keys():
        raise WorldValidationError(f"nothing differs for {min(unknown).key!r}")
    chosen = {entry: plan.different[entry][1] for entry in plan.different if entry in use_theirs}
    classes, relations = _with(
        service._classes_map(workspace_id), service._relations_map(workspace_id), plan.new | chosen
    )
    _refuse_loops(classes, relations, changed={*plan.new, *chosen})
    row = same or WorldVocabularyImport(
        workspace_id=workspace_id,
        name=name,
        content_hash=hash,
        source=file.source,
        licence=file.licence,
        created_by=actor_id,
    )
    now = service._now()
    try:
        with service.session.begin_nested():
            service.session.add(row)
            service.session.flush()
            for definition in plan.new.values():
                if isinstance(definition, ClassDef):
                    service.repository.insert_class(
                        workspace_id, definition, import_id=row.id, now=now
                    )
                else:
                    service.repository.insert_relation(
                        workspace_id, definition, import_id=row.id, now=now
                    )
    except IntegrityError as exc:
        raise ConflictError("the vocabulary changed since the preview: look at it again") from exc
    changes: list[VocabularyChange[ClassDef] | VocabularyChange[RelationDef]] = []
    # shortcut: one at a time, as a person's own change, so that what follows from it does;
    # in bulk once someone replaces thousands of entries at once.
    for theirs in chosen.values():
        if isinstance(theirs, ClassDef):
            changes.append(service.update_class(workspace_id, theirs, among=classes))
        else:
            changes.append(
                service.update_relation(workspace_id, theirs, among=(relations, classes))
            )
    # An entry of this import that is as the file has it again can go with the import.
    for model, sort in ((WorldClass, "class"), (WorldRelation, "relation")):
        service.session.execute(
            update(model)
            .where(
                model.workspace_id == workspace_id,
                model.import_id == row.id,
                model.key.in_([entry.key for entry in chosen if entry.sort == sort]),
            )
            .values(updated_at=model.created_at)
        )
    return ImportResult(row, created=same is None, added=len(plan.new), changes=tuple(changes))


def list_imports(
    service: WorldModelService, workspace_id: uuid.UUID
) -> list[tuple[WorldVocabularyImport, int]]:
    """The imports, newest first, each with how many entries it added that are still here."""
    added: Counter[uuid.UUID] = Counter()
    for model in (WorldClass, WorldRelation):
        counts = service.session.execute(
            select(model.import_id, func.count())
            .where(model.workspace_id == workspace_id, model.import_id.is_not(None))
            .group_by(model.import_id)
        )
        for import_id, count in counts:
            if import_id is not None:
                added[import_id] += count
    rows = service.session.scalars(
        select(WorldVocabularyImport)
        .where(WorldVocabularyImport.workspace_id == workspace_id)
        .order_by(WorldVocabularyImport.created_at.desc(), WorldVocabularyImport.id)
    )
    return [(row, added[row.id]) for row in rows]


def take_out(
    service: WorldModelService, workspace_id: uuid.UUID, import_id: uuid.UUID
) -> tuple[WorldVocabularyImport, list[Definition]]:
    """Remove an import with the entries it added; refuse, with what is in the way, when a
    fact, a thing or another entry uses one, or a person changed one since. What it replaced
    doesn't come back."""
    service.repository.lock_names(workspace_id)  # or a fact could use one meanwhile
    _hold_vocabulary(service, workspace_id)
    row = service.session.scalars(
        select(WorldVocabularyImport).where(
            WorldVocabularyImport.workspace_id == workspace_id,
            WorldVocabularyImport.id == import_id,
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"no import {import_id}")
    class_keys, relation_keys = (
        set(
            service.session.scalars(
                select(model.key).where(
                    model.workspace_id == workspace_id, model.import_id == import_id
                )
            )
        )
        for model in (WorldClass, WorldRelation)
    )
    changed = [
        f"the {word} {key!r}, which was changed since the import"
        for word, model in (("kind", WorldClass), ("relation", WorldRelation))
        for key in service.session.scalars(
            select(model.key)
            .where(
                model.workspace_id == workspace_id,
                model.import_id == import_id,
                model.updated_at != model.created_at,
            )
            .order_by(model.key)
        )
    ]
    used_classes, used_relations = service.repository.keys_in_use(workspace_id)
    in_the_way = [
        *changed,
        *(f"things of the kind {key!r}" for key in sorted(class_keys & used_classes)),
        *(f"facts that say {key!r}" for key in sorted(relation_keys & used_relations)),
        *(
            f"the kind {entry.key!r}"
            for entry in service.list_classes(workspace_id)
            if entry.key not in class_keys
            and class_keys.intersection((*entry.parent_keys, *entry.disjoint_with))
        ),
        *(
            f"the relation {entry.key!r}"
            for entry in service.list_relations(workspace_id)
            if entry.key not in relation_keys
            and (
                class_keys.intersection((entry.domain_class or "", entry.range_class or ""))
                or relation_keys.intersection((entry.inverse_of or "", entry.sub_property_of or ""))
            )
        ),
    ]
    if in_the_way:
        more = f" and {len(in_the_way) - _NAMED} more" if len(in_the_way) > _NAMED else ""
        raise ConflictError(f"in the way: {', '.join(in_the_way[:_NAMED])}{more}")
    removed: list[Definition] = [
        *(entry for entry in service.list_classes(workspace_id) if entry.key in class_keys),
        *(entry for entry in service.list_relations(workspace_id) if entry.key in relation_keys),
    ]
    for model in (WorldRelation, WorldClass):
        service.session.execute(
            delete(model).where(model.workspace_id == workspace_id, model.import_id == import_id)
        )
    linking.drop_targets(service, workspace_id, removed)
    service.session.delete(row)
    service.session.flush()
    return row, removed
