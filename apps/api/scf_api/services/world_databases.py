"""The databases a workspace connected, and asking one (#786).

An admin connects a database and ticks what may be read; any member may ask. The password is
in the vault. Rows go to who asked and are not kept, except in the chat answer that shows them.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from time import monotonic
from typing import Any

import psycopg
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission, can
from scf_api.auth.service import get_auth_service
from scf_api.auth.vault import SecretNotFoundError, SecretVault
from scf_api.deps import Principal
from scf_api.mcp_server.registry import McpTool, ToolContext, ToolError
from scf_api.schemas.world_databases import (
    DatabaseAnswer,
    DatabaseEditIn,
    DatabaseIn,
    DatabaseOut,
    TableLinkIn,
    TableLinkSuggestionOut,
)
from scf_api.services.database_query import (
    Catalogue,
    Compiled,
    DatabaseQuery,
    DatabaseRefusedError,
    DatabaseTable,
    Login,
    catalogue,
    check_login,
    compile_query,
    connect,
    fetch,
    reading,
    shown_sql,
    tick,
)
from scf_api.services.world_service import make_world_service
from scf_api.settings import Settings, get_settings
from scf_contracts import APIKeyKind
from scf_contracts.audit import AuditEvent
from scf_contracts.conditions import Condition, ConditionGroup, ConditionOp
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import WorldDatabase, WorldTableLink
from scf_knowledge.redaction import redact_secrets
from scf_world import ConflictError, EntityProfile, NotFoundError
from scf_world.table_links import (
    link_table,
    suggest_table_links,
    table_links,
    unlink_table,
    waiting,
)

logger = logging.getLogger(__name__)

#: Characters of rows that one question in a chat gives.
MAX_CHAT_CHARS = 15_000
#: Rows with the same name that are shown for one thing.
MAX_ROWS_ABOUT = 5


class WorldDatabases:
    """What ``principal`` may do with the workspace's databases. The routes say who that is."""

    def __init__(
        self, session: Session, principal: Principal, vault: SecretVault, settings: Settings
    ) -> None:
        self._session = session
        self._principal = principal
        self._vault = vault
        self._settings = settings
        self._world = make_world_service(session)

    # --- what is connected ------------------------------------------------- #

    def rows(self) -> list[WorldDatabase]:
        return list(
            self._session.scalars(
                select(WorldDatabase)
                .where(WorldDatabase.workspace_id == self._principal.workspace_id)
                .order_by(WorldDatabase.name)
            )
        )

    def row(self, database_id: uuid.UUID, *, hold: bool = False) -> WorldDatabase:
        statement = select(WorldDatabase).where(
            WorldDatabase.id == database_id,
            WorldDatabase.workspace_id == self._principal.workspace_id,
        )
        if hold:
            statement = statement.with_for_update(nowait=True, key_share=True)
        row = self._session.scalars(statement).one_or_none()
        if row is None:
            raise NotFoundError("no such database")
        return row

    def out(self, row: WorldDatabase) -> DatabaseOut:
        """The connection, without where it is unless an admin reads it."""
        found = DatabaseOut.model_validate(row, from_attributes=True)
        if can(self._principal.role, Permission.ADMIN):
            return found
        where = dict.fromkeys(["host", "port", "database", "username", "tls"])
        return found.model_copy(update=where)

    # --- an admin's changes ------------------------------------------------ #

    def create(self, body: DatabaseIn) -> WorldDatabase:
        self._free(body.name)
        password = body.password.get_secret_value()
        where = body.model_dump(include={"host", "port", "database", "username", "tls"})
        with self._reading(Login(password=password, **where)) as connection:
            check_login(connection)
        secret = self._vault.put_secret(
            workspace_id=self._principal.workspace_id,
            name=f"world_database:{body.name}",
            secret=password,
            kind=APIKeyKind.INTEGRATION_TOKEN,
        )
        row = WorldDatabase(
            workspace_id=self._principal.workspace_id,
            name=body.name,
            secret_ref=str(secret.id),
            tables=[],
            row_limit=200,
            created_by=self._principal.user_id,
            **where,
        )
        self._session.add(row)
        try:
            self._session.flush()
        except IntegrityError as exc:
            self._session.rollback()
            self._vault.delete_secret(self._principal.workspace_id, secret.id)
            raise ConflictError(f"a database is already called {body.name!r}") from exc
        self._audit("created", row, {"host": row.host, "username": row.username, "tls": row.tls})
        return row

    def edit(self, database_id: uuid.UUID, body: DatabaseEditIn) -> WorldDatabase:
        row = self.row(database_id)
        if body.name is not None and body.name != row.name:
            self._free(body.name)
        for field in ("name", "host", "port", "database", "username", "tls", "row_limit"):
            if (value := getattr(body, field)) is not None:
                setattr(row, field, value)
        if body.moves & {"host", "port", "database"}:
            row.tables = []  # They were chosen in another database, and linked there.
            for link in table_links(self._world, row.workspace_id, row.id):
                self._session.delete(link)
        password = body.password.get_secret_value() if body.password else None
        chosen = (
            {table.table: table.columns for table in body.tables}
            if body.tables is not None
            else _names(_ticked(row))
        )
        if password is not None or body.tables is not None:
            with self._reading(self._login(row, password)) as connection:
                check_login(connection, chosen)
                tables, missing = tick(catalogue(connection, chosen).tables, chosen)
            if missing and body.tables is not None:
                raise DatabaseRefusedError(f"The login can't read {', '.join(missing[:5])}.")
            if body.tables is not None:
                row.tables = [table.model_dump() for table in tables]
        try:
            self._session.flush()
        except IntegrityError as exc:
            self._session.rollback()
            raise ConflictError(f"a database is already called {body.name!r}") from exc
        if password is not None:
            self._vault.rotate_secret(
                workspace_id=row.workspace_id,
                secret_id=uuid.UUID(row.secret_ref),
                new_secret=password,
            )
        if body.tables is not None:
            suggest_table_links(self._world, row.workspace_id)
        details: dict[str, Any] = {"changed": sorted(body.model_fields_set)}
        if body.tables is not None:
            details["tables"] = chosen
        self._audit("updated", row, details)
        return row

    def delete(self, database_id: uuid.UUID) -> None:
        """Remove the connection. The caller commits, then calls :meth:`forget`."""
        row = self.row(database_id)
        self._session.delete(row)
        self._audit("removed", row, {})

    def forget(self, secret_ref: str) -> None:
        try:
            self._vault.delete_secret(self._principal.workspace_id, uuid.UUID(secret_ref))
        except SecretNotFoundError:
            logger.warning("the password of a removed database was already gone")

    def catalogue(self, database_id: uuid.UUID) -> Catalogue:
        """Every table and column that the login can read."""
        with self._reading(self._login(self.row(database_id))) as connection:
            check_login(connection)
            return catalogue(connection)

    # --- what the tables mean ---------------------------------------------- #

    def links(
        self, database_id: uuid.UUID
    ) -> tuple[list[WorldTableLink], list[TableLinkSuggestionOut]]:
        """The links, and the suggestions that can still be accepted."""
        row = self.row(database_id)
        links = table_links(self._world, row.workspace_id, row.id)
        by_table = {link.table_name: link for link in links}
        names = _names(_ticked(row))
        suggestions = []
        for proposal in waiting(self._world, row.workspace_id, row.id):
            said = TableLinkSuggestionOut.model_validate(
                {**proposal.payload, "proposal_id": proposal.id, "why": proposal.rationale}
            )
            link = by_table.get(said.table)
            if said.column is None:
                open_ = link is None and said.key_column in names.get(said.table, [])
            else:
                open_ = (
                    link is not None
                    and said.column not in {link.key_column, *link.columns}
                    and said.column in names.get(said.table, [])
                )
            if open_:
                suggestions.append(said)
        return links, suggestions

    def link(self, database_id: uuid.UUID, body: TableLinkIn, *, actor: str) -> WorldTableLink:
        link = link_table(
            self._world,
            self._principal.workspace_id,
            database_id,
            **body.model_dump(),
            decided_by=actor,
        )
        self._audit("linked", self.row(database_id), body.model_dump())
        return link

    def unlink(self, database_id: uuid.UUID, link_id: uuid.UUID, *, actor: str) -> None:
        row = self.row(database_id)
        link = unlink_table(self._world, row.workspace_id, row.id, link_id, actor=actor)
        self._audit("unlinked", row, {"table": link.table_name, "type_key": link.type_key})

    def about(self, link: WorldTableLink, thing: EntityProfile, question: str) -> DatabaseAnswer:
        """The rows of a linked table with one of the thing's names, read now."""
        ticked = _names(_ticked(self.row(link.database_id))).get(link.table_name, [])
        # What an admin no longer ticks is left out, but without the name there is no row.
        columns = [link.key_column, *(name for name in link.columns if name in ticked)]
        field = f"{link.table_name}.{link.key_column}"
        # shortcut: the name has to be written the same, capitals too; compare loosely when
        # people miss rows.
        named = Condition(
            field=field, op=ConditionOp.IN, value=[thing.entity.label, *thing.names][:200]
        )
        return self.ask(
            link.database_id,
            question,
            DatabaseQuery(
                table=link.table_name,
                columns=[f"{link.table_name}.{name}" for name in columns],
                where=ConditionGroup(conditions=[named]),
                limit=MAX_ROWS_ABOUT,
            ),
        )

    # --- a question -------------------------------------------------------- #

    def ask(self, database_id: uuid.UUID, question: str, query: DatabaseQuery) -> DatabaseAnswer:
        """The rows for ``query``. The question, the query and how it went are recorded."""
        try:
            # Held until the audit entry is committed: one question at a time.
            row = self.row(database_id, hold=True)
        except OperationalError as exc:
            self._session.rollback()
            raise ConflictError("Someone else is asking this database. Try again shortly.") from exc
        ticked = _ticked(row)
        details: dict[str, Any] = {"question": redact_secrets(question), "database": row.name}
        started = monotonic()
        try:
            chosen = _names(ticked)
            if not ticked:
                raise DatabaseRefusedError("No table of this database may be read yet.")
            with self._reading(self._login(row)) as connection:
                check_login(connection, chosen)
                tables, missing = tick(catalogue(connection, chosen).tables, chosen)
                compiled = _compiled(query, tables, missing, row.row_limit)
                text = shown_sql(compiled)
                parameters = [redact_secrets(value) for value in compiled.parameters]
                details |= {"sql": text, "parameters": parameters}
                found = fetch(
                    connection, compiled.statement, compiled.parameters, limit=compiled.limit
                )
        except DatabaseRefusedError as exc:
            details |= {"reason": str(exc), "ms": _since(started)}
            self._audit("asked", row, details, result="failure")
            self._session.commit()
            raise
        self._audit("asked", row, details | {"rows": len(found.rows), "ms": _since(started)})
        self._session.commit()
        return DatabaseAnswer(
            database_id=row.id,
            database=row.name,
            sql=text,
            parameters=parameters,
            columns=compiled.columns,
            rows=[[v and redact_secrets(v) for v in values] for values in found.rows],
            cut=found.cut,
            missing=missing,
        )

    # --- helpers ----------------------------------------------------------- #

    @contextmanager
    def _reading(self, login: Login) -> Iterator[psycopg.Connection[Any]]:
        with (
            connect(
                login,
                allowlist=self._settings.outbound_allowlist,
                allow_private=self._settings.ssrf_allow_private,
            ) as connection,
            reading(connection),
        ):
            yield connection

    def _login(self, row: WorldDatabase, password: str | None = None) -> Login:
        if password is None:
            try:
                password = self._vault.get_secret(row.workspace_id, uuid.UUID(row.secret_ref))
            except SecretNotFoundError as exc:
                raise DatabaseRefusedError(
                    "The password of this database is gone. An admin can set it again."
                ) from exc
        return Login(row.host, row.port, row.database, row.username, password, row.tls)

    def _free(self, name: str) -> None:
        if any(row.name == name for row in self.rows()):
            raise ConflictError(f"a database is already called {name!r}")

    def _audit(
        self, action: str, row: WorldDatabase, details: dict[str, Any], *, result: str = "success"
    ) -> None:
        SqlAuditWriter(self._session).emit(
            AuditEvent(
                workspace_id=self._principal.workspace_id,
                action=f"world.database_{action}",
                actor_id=self._principal.user_id,
                target_type="world_database",
                target_id=row.id,
                result=result,
                details={"name": row.name, **details},
            )
        )


def _ticked(row: WorldDatabase) -> list[DatabaseTable]:
    return [DatabaseTable.model_validate(table) for table in row.tables]


def _names(tables: Iterable[DatabaseTable]) -> dict[str, list[str]]:
    return {table.table: [column.name for column in table.columns] for table in tables}


def _compiled(
    query: DatabaseQuery, tables: Iterable[DatabaseTable], missing: list[str], row_limit: int
) -> Compiled:
    try:
        return compile_query(query, tables, row_limit=row_limit)
    except DatabaseRefusedError as exc:
        if gone := [name for name in missing if repr(name) in str(exc)]:
            raise DatabaseRefusedError(f"{gone[0]!r} is no longer in the database.") from exc
        raise


def _since(started: float) -> int:
    return round((monotonic() - started) * 1000)


def described(rows: Iterable[WorldDatabase], limit: int = 20_000) -> str:
    """What may be asked, for the model: every table and column by the name a query uses."""
    lines = []
    for row in rows:
        lines.append(f"Database {row.id} ({row.name})")
        for table in _ticked(row):
            columns = ", ".join(f"{table.table}.{c.name} ({c.type})" for c in table.columns)
            lines.append(f"- table {table.table}: {columns}")
            lines += [
                f"  foreign key {', '.join(link.columns)} to {link.table}" for link in table.links
            ]
    text = "\n".join(lines)
    return text if len(text) <= limit else f"{text[:limit]}\n(More tables are not listed.)"


class DatabaseToolIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    database_id: uuid.UUID
    query: DatabaseQuery


def for_chat(ctx: ToolContext) -> WorldDatabases:
    return WorldDatabases(
        ctx.session, ctx.principal, ctx.provide(get_auth_service).vault, ctx.provide(get_settings)
    )


def shortened(answer: DatabaseAnswer) -> DatabaseAnswer:
    """What the model doesn't read, the answer can't rest on, and a saved chat doesn't keep."""
    size, rows = 0, []
    for row in answer.rows:
        size += len(json.dumps(row))
        if size > MAX_CHAT_CHARS:
            break
        rows.append(row)
    return answer.model_copy(
        update={"rows": rows, "cut": answer.cut or len(rows) < len(answer.rows)}
    )


def database_tool(question: str) -> McpTool:
    """What chat asks a database with, for the person who put ``question``. Not over MCP."""

    def handler(ctx: ToolContext, given: DatabaseToolIn) -> BaseModel:
        try:
            return shortened(for_chat(ctx).ask(given.database_id, question, given.query))
        except (DatabaseRefusedError, NotFoundError, ConflictError) as exc:
            raise ToolError(str(exc)) from exc

    return McpTool(
        name="database_ask",
        description="Read rows, or totals of them, from a connected database that is listed under "
        "Databases. Use the names exactly as they are listed. It holds what is so now.",
        input_model=DatabaseToolIn,
        handler=handler,
    )


__all__ = ["WorldDatabases", "database_tool", "described", "for_chat", "shortened"]
