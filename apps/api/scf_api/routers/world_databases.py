"""``/world/databases``: a person's own Postgres, and questions about it (#786)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status

from scf_api.auth.rbac import Permission, can
from scf_api.auth.service import AuthServiceDep
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers.world import (
    PersonDep,
    ReaderDep,
    SignedInAdminDep,
    _actor,
    _people,
    _world_errors,
)
from scf_api.schemas.world_databases import (
    DatabaseAnswer,
    DatabaseAskIn,
    DatabaseEditIn,
    DatabaseIn,
    DatabaseOut,
    DatabasesOut,
    TableLinkIn,
    TableLinkOut,
    TableLinksOut,
)
from scf_api.services.database_query import Catalogue, DatabaseRefusedError
from scf_api.services.world_databases import WorldDatabases
from scf_api.services.world_service import make_world_service
from scf_api.settings import Settings, get_settings
from scf_db.models import WorldTableLink

router = APIRouter(
    prefix="/world/databases", tags=["world"], dependencies=[Depends(get_current_principal)]
)


#: No replay store keeps a question's rows, nor a refusal that repeats its words: a removal for
#: good would miss them.
_NO_STORE = {"Cache-Control": "no-store"}


def get_world_databases(
    session: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
    auth: AuthServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> WorldDatabases:
    return WorldDatabases(session, principal, auth.vault, settings)


DatabasesDep = Annotated[WorldDatabases, Depends(get_world_databases)]


@contextmanager
def _database_errors(principal: Principal) -> Iterator[None]:
    """A refusal as 422, in the database's own words too when an admin asks."""
    try:
        with _world_errors():
            yield
    except DatabaseRefusedError as exc:
        words = exc.detail if can(principal.role, Permission.ADMIN) else None
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"{exc} {words}" if words else str(exc)
        ) from exc


@router.get("", response_model=DatabasesOut)
def list_databases(principal: ReaderDep, databases: DatabasesDep) -> DatabasesOut:
    """The connected databases, and what may be read. Only an admin sees where they are."""
    return DatabasesOut(items=[databases.out(row) for row in databases.rows()])


@router.post("", response_model=DatabaseOut, status_code=status.HTTP_201_CREATED)
def connect_database(
    principal: SignedInAdminDep, session: DbSession, databases: DatabasesDep, body: DatabaseIn
) -> DatabaseOut:
    """Connect a database. ``422`` when it can't be reached, or its login can do too much."""
    with _database_errors(principal):
        row = databases.create(body)
    session.commit()
    return databases.out(row)


@router.get("/{database_id}", response_model=DatabaseOut)
def get_database(
    principal: ReaderDep, databases: DatabasesDep, database_id: uuid.UUID
) -> DatabaseOut:
    with _world_errors():
        return databases.out(databases.row(database_id))


@router.patch("/{database_id}", response_model=DatabaseOut)
def edit_database(
    principal: SignedInAdminDep,
    session: DbSession,
    databases: DatabasesDep,
    database_id: uuid.UUID,
    body: DatabaseEditIn,
) -> DatabaseOut:
    """Change the connection, the number of rows, or what may be read."""
    with _database_errors(principal):
        row = databases.edit(database_id, body)
    session.commit()
    return databases.out(row)


@router.delete("/{database_id}", status_code=status.HTTP_204_NO_CONTENT)
def disconnect_database(
    principal: SignedInAdminDep,
    session: DbSession,
    databases: DatabasesDep,
    database_id: uuid.UUID,
) -> None:
    """Forget the connection and its password. Nothing changes in the database itself."""
    with _world_errors():
        secret_ref = databases.row(database_id).secret_ref
        databases.delete(database_id)
    session.commit()
    databases.forget(secret_ref)


@router.get("/{database_id}/catalogue", response_model=Catalogue)
def get_catalogue(
    principal: SignedInAdminDep, databases: DatabasesDep, database_id: uuid.UUID
) -> Catalogue:
    """Every table and column that the login can read, to choose from."""
    with _database_errors(principal):
        return databases.catalogue(database_id)


def _links_out(
    session: DbSession, principal: Principal, rows: list[WorldTableLink]
) -> list[TableLinkOut]:
    names = _people(
        make_world_service(session), principal.workspace_id, [row.decided_by for row in rows]
    )
    return [
        TableLinkOut(
            id=row.id,
            table=row.table_name,
            type_key=row.type_key,
            key_column=row.key_column,
            columns=row.columns,
            decided_by=row.decided_by,
            decided_by_name=names.get(row.decided_by),
        )
        for row in rows
    ]


@router.get("/{database_id}/links", response_model=TableLinksOut)
def list_table_links(
    principal: ReaderDep, session: DbSession, databases: DatabasesDep, database_id: uuid.UUID
) -> TableLinksOut:
    """What the tables mean in the vocabulary, and what SCF suggests."""
    with _world_errors():
        rows, suggestions = databases.links(database_id)
    return TableLinksOut(items=_links_out(session, principal, rows), suggestions=suggestions)


@router.put("/{database_id}/links", response_model=TableLinkOut)
def link_a_table(
    principal: PersonDep,
    session: DbSession,
    databases: DatabasesDep,
    database_id: uuid.UUID,
    body: TableLinkIn,
) -> TableLinkOut:
    """Say what a table means, in place of what was said before (WRITE, signed in on the web)."""
    with _world_errors():
        row = databases.link(database_id, body, actor=_actor(principal))
    out = _links_out(session, principal, [row])[0]
    session.commit()
    return out


@router.delete("/{database_id}/links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
def unlink_a_table(
    principal: PersonDep,
    session: DbSession,
    databases: DatabasesDep,
    database_id: uuid.UUID,
    link_id: uuid.UUID,
) -> None:
    """Take a link back (WRITE, signed in on the web). SCF doesn't suggest it again."""
    with _world_errors():
        databases.unlink(database_id, link_id, actor=_actor(principal))
    session.commit()


@router.post("/{database_id}/ask", response_model=DatabaseAnswer)
def ask_database(
    principal: ReaderDep,
    databases: DatabasesDep,
    database_id: uuid.UUID,
    body: DatabaseAskIn,
    response: Response,
) -> DatabaseAnswer:
    """Read the rows for a question put as a form: SCF writes the SQL. Only for a person."""
    if not principal.web_session:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="only a signed-in person asks a database"
        )
    response.headers.update(_NO_STORE)
    try:
        with _database_errors(principal):
            return databases.ask(database_id, body.question, body.query)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE}
        raise


__all__ = ["get_world_databases", "router"]
