"""Test helper: one row in every table a workspace owns, made from the metadata (#949)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    Table,
    Uuid,
    insert,
    text,
)
from sqlalchemy.engine import Connection

from scf_db.base import Base
from scf_db.workspace_tables import owned_tables

__all__ = ["seed_workspace"]

#: Values that a check constraint asks for, by ``table.column``.
_VALUES: dict[str, Any] = {
    "benchmark_submission.status": "pending",
    "benchmark_submission.visibility": "private",
    "board_route.project_id": None,
    "failed_task.state": "open",
    "marketplace_registry.trust_level": "community",
    "marketplace_registry.type": "git",
    "mcp_indexed_resource.deleted_at": None,
    "workflow_station_visit.kind": "agent",
    "workflow_station_visit.status": "succeeded",
    "world_auto_accept.kind": "fact",
    "world_check.kind": "pair",
    "world_fact.invalidated_at": None,
    "world_fact.invalidated_reason": None,
    "world_fact.object_id": None,
    "world_fact_feedback.outcome": "reinforced",
    "world_opinion.verdict": "accept",
    "world_phrase_link.kind": "relation",
    "world_phrase_link.state": "active",
    "world_proposal.kind": "fact",
    "world_removal.reason_kind": "other",
    "world_scenario_change.action": "withdraw",
}
#: Foreign keys that only the migrations make, by ``table.column``: the table referred to.
_MIGRATED_KEYS = {
    "change_verdict.change_outcome_id": "change_outcome",
    "incident.deployment_id": "deployment",
    "project.owner_team_id": "team",
    "sub_agent_run.agent_run_id": "agent_run",
    "world_evidence.document_id": "world_document",
}


def _value(table: Table, column: Column[Any], ids: dict[str, uuid.UUID], marker: str) -> Any:
    if (key := f"{table.name}.{column.name}") in _VALUES:
        return _VALUES[key]
    if column.name == "workspace_id" or key == "role_grant.scope_id":
        return ids["workspace"]
    if key in _MIGRATED_KEYS:
        return ids[_MIGRATED_KEYS[key]]
    for fk in column.foreign_keys:
        return ids[fk.column.table.name]
    kind = column.type
    if isinstance(kind, Enum):
        return kind.enums[0] if kind.enum_class is None else next(iter(kind.enum_class))
    if isinstance(kind, Uuid):
        return uuid.uuid4()
    if isinstance(kind, Boolean):
        return False
    if isinstance(kind, Integer | BigInteger | SmallInteger):
        return 1
    if isinstance(kind, Float):
        return 0.5
    if isinstance(kind, Numeric):
        return Decimal(1)
    if isinstance(kind, DateTime):
        return datetime.now(UTC)
    if isinstance(kind, Date):
        return date(2026, 1, 1)
    if isinstance(kind, LargeBinary):
        return marker.encode()
    if isinstance(kind, JSON):
        return {"text": marker}
    if type(kind).__name__ in ("VECTOR", "Vector", "TSVECTOR"):
        return None
    length = getattr(kind, "length", None)
    return marker[:length] if length else marker


def seed_workspace(connection: Connection, name: str) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """Make a workspace with a row in every table it can own; its id and each row's id.

    Every text and JSON value holds ``name``, so a row of it is recognised anywhere.
    """
    workspace_id = uuid.uuid4()
    ids = {table.name: uuid.uuid4() for table in owned_tables()} | {"workspace": workspace_id}
    postgres = connection.dialect.name == "postgresql"
    if postgres:  # rows refer to rows made after them
        connection.execute(text("SET LOCAL session_replication_role = replica"))
    connection.execute(
        insert(Base.metadata.tables["workspace"]).values(
            id=workspace_id, name=name, slug=name, settings={"text": name}
        )
    )
    for table in owned_tables():
        values = {
            c.name: _value(table, c, ids, f"{name} {table.name} {c.name}")
            for c in table.columns
            if c.name not in ("id", "created_at", "updated_at") and c.computed is None
        }
        connection.execute(insert(table).values(id=ids[table.name], **values))
    if postgres:
        connection.execute(text("SET LOCAL session_replication_role = origin"))
    return workspace_id, ids
