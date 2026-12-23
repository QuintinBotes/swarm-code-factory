"""What the tables of a connected database mean in the vocabulary (#786).

A table can stand for a kind, one of its columns for the name of the thing, and others for
relations. SCF suggests these from the names of tables and columns, never from the rows, and
a person decides (ADR-0010). Nothing here opens a database, and no row goes into the ledger.

The functions take the service and work in its transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from scf_db.models.world import WorldDatabase, WorldProposal, WorldTableLink
from scf_world.identity import ancestors
from scf_world.ledger import (
    ClassDef,
    ConflictError,
    NotFoundError,
    ProposalData,
    ProposalStatus,
    RelationDef,
    SourceKind,
    WorldValidationError,
)
from scf_world.linking import LINK_ACTOR, _check_key, _checks, _remember, _vocabulary

if TYPE_CHECKING:
    from scf_world.service import WorldModelService

#: What a ``link`` suggestion about a database links.
TABLE_KINDS = ("table", "column")
#: Columns that one link reads beside the name: a question shows 20 at most.
MAX_LINKED_COLUMNS = 19
#: The last word of a column that names the thing.
_NAMING = {"name", "label", "title"}


def table_links(
    world: WorldModelService, workspace_id: uuid.UUID, database_id: uuid.UUID | None = None
) -> list[WorldTableLink]:
    statement = select(WorldTableLink).where(WorldTableLink.workspace_id == workspace_id)
    if database_id is not None:
        statement = statement.where(WorldTableLink.database_id == database_id)
    return list(world.session.scalars(statement.order_by(WorldTableLink.table_name)))


def waiting(
    world: WorldModelService, workspace_id: uuid.UUID, database_id: uuid.UUID
) -> list[WorldProposal]:
    """The suggestions about a database that nobody has decided."""
    return list(
        world.session.scalars(
            select(WorldProposal)
            .where(
                WorldProposal.workspace_id == workspace_id,
                WorldProposal.kind == "link",
                WorldProposal.status == ProposalStatus.PROPOSED.value,
                WorldProposal.payload["database_id"].as_string() == str(database_id),
            )
            .order_by(WorldProposal.created_at, WorldProposal.id)
        )
    )


# --- deciding -------------------------------------------------------------- #


def link_table(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    database_id: uuid.UUID,
    table: str,
    *,
    type_key: str,
    key_column: str,
    columns: Mapping[str, str],
    decided_by: str,
    proposal_id: uuid.UUID | None = None,
) -> WorldTableLink:
    """Say what a table means, in place of what was said before."""
    world.repository.lock_names(workspace_id)  # before the database's row, as a question does
    there = _tables(world, workspace_id, database_id).get(table)
    if there is None:
        raise WorldValidationError(f"{table!r} is not one of the tables SCF may read")
    names = {column["name"] for column in there["columns"]}
    if gone := sorted({key_column, *columns} - names):
        raise WorldValidationError(f"{gone[0]!r} is not one of the columns SCF may read")
    if key_column in columns:
        raise WorldValidationError(f"{key_column!r} is the name of the thing already")
    if len(columns) > MAX_LINKED_COLUMNS:
        raise WorldValidationError(f"link {MAX_LINKED_COLUMNS} columns at most")
    if type_key not in _vocabulary(world, workspace_id, "class"):
        raise WorldValidationError(f"unknown class {type_key!r}")
    relations = _vocabulary(world, workspace_id, "relation")
    if unknown := sorted(set(columns.values()) - relations.keys()):
        raise WorldValidationError(f"unknown relation {unknown[0]!r}")
    link = _link_of(world, workspace_id, database_id, table)
    if link is None:
        link = WorldTableLink(workspace_id=workspace_id, database_id=database_id, table_name=table)
        world.session.add(link)
    link.type_key, link.key_column, link.columns = type_key, key_column, dict(columns)
    link.decided_by = decided_by
    link.proposal_id = proposal_id
    world.session.flush()
    suggest_table_links(world, workspace_id)
    return link


def decide_table(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    proposal: ProposalData,
    *,
    decider: str,
    accept: bool,
    target_key: str | None = None,
) -> WorldTableLink | None:
    """Do what a person decided about a suggested table or column; the link if accepted."""
    said = proposal.payload
    kind, table, column = str(said["kind"]), str(said["table"]), said.get("column")
    database_id = uuid.UUID(str(said["database_id"]))
    _remember(
        world,
        workspace_id,
        kind,
        _named(database_id, table, column),
        verdict="accepted" if accept else "rejected",
        decided_by=decider,
        proposal_id=proposal.id,
    )
    if not accept:
        return None
    target = target_key or str(said["target_key"])
    link = _link_of(world, workspace_id, database_id, table)
    if column is None:
        if link is not None:
            raise ConflictError(f"{table!r} is linked already")
        type_key, key_column, columns = target, str(said["key_column"]), {}
    elif link is None:
        raise ConflictError(f"{table!r} is no longer linked to a kind")
    else:
        type_key, key_column = link.type_key, link.key_column
        columns = {**link.columns, str(column): target}
    return link_table(
        world,
        workspace_id,
        database_id,
        table,
        type_key=type_key,
        key_column=key_column,
        columns=columns,
        decided_by=decider,
        proposal_id=proposal.id,
    )


def unlink_table(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    database_id: uuid.UUID,
    link_id: uuid.UUID,
    *,
    actor: str,
) -> WorldTableLink:
    """Take a link back. SCF doesn't suggest it again."""
    link = world.session.get(WorldTableLink, link_id)
    if link is None or (link.workspace_id, link.database_id) != (workspace_id, database_id):
        raise NotFoundError(f"no link {link_id}")
    _remember(
        world,
        workspace_id,
        "table",
        _named(database_id, link.table_name),
        verdict="undone",
        decided_by=actor,
    )
    world.session.delete(link)
    world.session.flush()
    return link


# --- suggesting ------------------------------------------------------------ #


def suggest_table_links(world: WorldModelService, workspace_id: uuid.UUID) -> int:
    """Suggest a link for each table and column with the name of a kind or relation; how many.

    A table comes first: its columns are suggested once a person linked it.

    shortcut: only the same words match, in the singular or the plural; ask the model as
    ``link`` upkeep does when people have to link many tables by hand.
    """
    databases = world.session.scalars(
        select(WorldDatabase).where(WorldDatabase.workspace_id == workspace_id)
    ).all()
    if not databases:
        return 0
    world.repository.lock_names(workspace_id)
    checks = _checks(world, workspace_id)
    classes = world._classes_map(workspace_id)
    relations = _vocabulary(world, workspace_id, "relation")
    links = {(link.database_id, link.table_name): link for link in table_links(world, workspace_id)}
    made = 0
    for database in databases:
        for table in database.tables:
            link = links.get((database.id, table["table"]))
            found = (
                _table_suggestion(table, classes)
                if link is None
                else _column_suggestions(table, link, relations, classes)
            )
            for said, why in found:
                kind = "column" if "column" in said else "table"
                name = _named(database.id, table["table"], said.get("column"))
                if _check_key(kind, name) in checks:
                    continue
                proposal = world.repository.insert_proposal(
                    workspace_id,
                    kind="link",
                    payload={
                        "kind": kind,
                        "phrase": ".".join(filter(None, [table["table"], said.get("column")])),
                        "database_id": str(database.id),
                        "database": database.name,
                        "table": table["table"],
                        **said,
                    },
                    proposer_kind=SourceKind.RULE,
                    proposer=LINK_ACTOR,
                    rationale=why,
                    gate={},
                    now=world._now(),
                )
                _remember(world, workspace_id, kind, name, verdict="match", proposal_id=proposal.id)
                made += 1
    return made


def _table_suggestion(
    table: Mapping[str, Any], classes: Mapping[str, ClassDef]
) -> list[tuple[dict[str, str], str]]:
    kinds = _same_name(table["name"], classes.values())
    naming = [
        column["name"]
        for column in table["columns"]
        if (_words(column["name"]).split() or [""])[-1] in _NAMING
    ]
    if len(kinds) != 1 or not naming:
        return []
    return [
        (
            {"target_key": kinds[0], "key_column": min(naming, key=len)},
            "The table has the name of the kind.",
        )
    ]


def _column_suggestions(
    table: Mapping[str, Any],
    link: WorldTableLink,
    relations: Mapping[str, RelationDef | ClassDef],
    classes: Mapping[str, ClassDef],
) -> list[tuple[dict[str, str], str]]:
    fitting = [
        relation
        for relation in relations.values()
        if isinstance(relation, RelationDef)
        and relation.domain_class in (None, *ancestors(link.type_key, classes))
    ]
    # shortcut: a foreign key holds a number where the ledger has a name, so it isn't
    # suggested; read the name in the table it leads to when people ask for it.
    keys = {column for key in table["links"] for column in key["columns"]}
    found = []
    for column in table["columns"]:
        name = column["name"]
        if name == link.key_column or name in link.columns or name in keys:
            continue
        same = _same_name(name, fitting)
        if len(same) == 1:
            found.append(
                ({"column": name, "target_key": same[0]}, "The column has the relation's name.")
            )
    return found


def _same_name(name: str, entries: Iterable[RelationDef | ClassDef]) -> list[str]:
    forms = _forms(_words(name))
    return [
        entry.key
        for entry in entries
        if forms & (_forms(_words(entry.key)) | _forms(_words(entry.label)))
    ]


def _words(name: str) -> str:
    """``CustomerOrders`` and ``customer_orders`` as "customer orders"."""
    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return " ".join(re.findall(r"\w+", split.replace("_", " ").casefold()))


def _forms(words: str) -> set[str]:
    """A name and what may be its singular."""
    forms = {words}
    for ending, instead in (("ies", "y"), ("es", ""), ("s", "")):
        if len(words) > len(ending) + 1 and words.endswith(ending):
            forms.add(words.removesuffix(ending) + instead)
    return forms


# --- helpers --------------------------------------------------------------- #


def _named(database_id: uuid.UUID, table: str, column: object = None) -> str:
    return "|".join(str(part) for part in (database_id, table, column) if part is not None)


def _link_of(
    world: WorldModelService, workspace_id: uuid.UUID, database_id: uuid.UUID, table: str
) -> WorldTableLink | None:
    links = table_links(world, workspace_id, database_id)
    return next((link for link in links if link.table_name == table), None)


def _tables(
    world: WorldModelService, workspace_id: uuid.UUID, database_id: uuid.UUID
) -> dict[str, dict[str, Any]]:
    """What may be read of a database, held until the caller's transaction ends."""
    database = world.session.scalars(
        select(WorldDatabase)
        .where(WorldDatabase.id == database_id, WorldDatabase.workspace_id == workspace_id)
        .with_for_update(key_share=True)
    ).one_or_none()
    if database is None:
        raise NotFoundError("no such database")
    return {table["table"]: table for table in database.tables}


__all__ = [
    "MAX_LINKED_COLUMNS",
    "TABLE_KINDS",
    "decide_table",
    "link_table",
    "suggest_table_links",
    "table_links",
    "unlink_table",
    "waiting",
]
