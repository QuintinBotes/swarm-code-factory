"""Which rows of which tables belong to a workspace (#949).

Every table is declared: it has a ``workspace_id``, or it is reached through its owner in
:data:`VIA`, or it is in :data:`NOT_OWNED` with the reason. ``test_workspace_tables.py``
fails on a new table that is none of these, so none is left out of what covers a whole
workspace.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, Table, select

import scf_db.models  # noqa: F401  (registers every table)
from scf_db.base import Base

__all__ = ["NOT_OWNED", "VIA", "owned_by", "owned_tables"]

#: Tables without a ``workspace_id``: the column that names the owning row, and its table.
VIA = {
    "board_route_target": ("route_id", "board_route"),
    "marketplace_listing_version": ("listing_id", "marketplace_listing"),
    "pm_webhook_delivery": ("connection_id", "pm_connection"),
}

#: Tables that hold nothing of one workspace, each with the reason.
NOT_OWNED = {
    "workspace": "the workspace itself",
    "attestation_signing_key": "one key for the whole deployment",
    "factory_stop": "a stop of every workspace",
    "fx_rate": "exchange rates, shared",
    "idempotency_key": "cached responses under a hashed credential; each row expires",
    "observability_audit_chain_head": "the end of one hash chain over every workspace",
    "observability_audit_entry": "one hash chain over every workspace: it breaks without a row",
    "saml_replay": "used sign-in assertion ids; each row expires",
}


def owned_tables() -> list[Table]:
    """The tables with rows of a workspace, each after the tables it refers to."""
    return [t for t in Base.metadata.sorted_tables if "workspace_id" in t.c or t.name in VIA]


def owned_by(table: Table, workspace_id: uuid.UUID) -> ColumnElement[bool]:
    """The condition that a row of ``table`` belongs to the workspace."""
    if "workspace_id" in table.c:
        return table.c.workspace_id == workspace_id
    column, owner_name = VIA[table.name]
    owner = Base.metadata.tables[owner_name]
    return table.c[column].in_(select(owner.c.id).where(owner.c.workspace_id == workspace_id))
