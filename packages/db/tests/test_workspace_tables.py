"""Every table says whether its rows belong to a workspace (#949)."""

from __future__ import annotations

from scf_db.base import Base
from scf_db.workspace_tables import NOT_OWNED, VIA, owned_tables


def test_every_table_is_owned_or_says_why_not() -> None:
    owned = {table.name for table in owned_tables()}
    assert owned | NOT_OWNED.keys() == set(Base.metadata.tables)
    assert not owned & NOT_OWNED.keys()


def test_a_table_reached_through_its_owner_has_no_workspace_of_its_own() -> None:
    for name, (column, owner) in VIA.items():
        table = Base.metadata.tables[name]
        assert "workspace_id" not in table.c
        assert [fk.column.table.name for fk in table.c[column].foreign_keys] == [owner]
        assert "workspace_id" in Base.metadata.tables[owner].c
