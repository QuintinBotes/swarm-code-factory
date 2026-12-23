"""The databases a workspace connected, and asking one (#786).

An admin connects a database and ticks what may be read; any member may ask. The password is
in the vault. Rows go to who asked and are not kept, except in the chat answer that shows them.
The audit log keeps the query without its values. Those and the question are in a row of their
own, which a removal for good (#759) blanks.

The other server can be slow or silent, so nothing of SCF's own database is held while it is
waited for.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic
from typing import Any

import psycopg
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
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
    SECONDS,
    UNSTORABLE,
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
from scf_db.models import WorldDatabase, WorldDatabaseQuestion, WorldRemoval, WorldTableLink
from scf_db.models.world import REMOVED_TEXT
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
#: After this long another question may be asked, though the last one was never recorded.
_LEASE = timedelta(seconds=SECONDS + 20)
_WHERE = ("host", "port", "database", "username", "tls")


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
            statement = statement.with_for_update(key_share=True).execution_options(
                populate_existing=True
            )
        row = self._session.scalars(statement).one_or_none()
        if row is None:
            raise NotFoundError("no such database")
        return row

    def out(self, row: WorldDatabase) -> DatabaseOut:
        """The connection, without where it is unless an admin reads it."""
        found = DatabaseOut.model_validate(row, from_attributes=True)
        if can(self._principal.role, Permission.ADMIN):
            return found
        return found.model_copy(update=dict.fromkeys(_WHERE))

    # --- an admin's changes ------------------------------------------------ #

    def create(self, body: DatabaseIn) -> WorldDatabase:
        self._free(body.name)
        password = body.password.get_secret_value()
        where = body.model_dump(include=set(_WHERE))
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
        self._audit(
            "created",
            row.id,
            row.name,
            {"host": row.host, "username": row.username, "tls": row.tls},
        )
        return row

    def edit(self, database_id: uuid.UUID, body: DatabaseEditIn) -> WorldDatabase:
        row = self.row(database_id, hold=True)  # Until its password is read, too.
        if body.name is not None and body.name != row.name:
            self._free(body.name)
        fields = ("name", *_WHERE, "row_limit")
        changed = {f: value for f in fields if (value := getattr(body, f)) is not None}
        moved = bool(body.moves & {"host", "port", "database"})
        if moved:
            changed["tables"] = []  # They were chosen in another database.
        password = body.password.get_secret_value() if body.password else None
        chosen = (
            {table.table: table.columns for table in body.tables}
            if body.tables is not None
            else _names([] if "tables" in changed else _ticked(row))
        )
        seen = row.updated_at
        if password is not None or body.tables is not None:
            login = self._login(row, password, changed)
            with self._reading(login) as connection:
                check_login(connection, chosen)
                tables, missing = tick(catalogue(connection, chosen).tables, chosen)
            if missing and body.tables is not None:
                raise DatabaseRefusedError(f"The login can't read {', '.join(missing[:5])}.")
            if body.tables is not None:
                changed["tables"] = [table.model_dump() for table in tables]
        if body.tables is not None:
            # Before the row, as :meth:`_record` does, or this and a question can deadlock. The
            # first hold of the row ended when the other server was read.
            self._world.repository.lock_names(self._principal.workspace_id)
        row = self.row(database_id, hold=True)
        if row.updated_at != seen:
            raise ConflictError("Someone else changed this database meanwhile. Look at it again.")
        for field, value in changed.items():
            setattr(row, field, value)
        if moved:
            for link in table_links(self._world, row.workspace_id, row.id):
                self._session.delete(link)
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
        self._audit("updated", row.id, row.name, details)
        return row

    def delete(self, database_id: uuid.UUID) -> None:
        """Remove the connection. The caller commits, then calls :meth:`forget`."""
        row = self.row(database_id)
        self._session.delete(row)
        self._audit("removed", row.id, row.name, {})

    def forget(self, secret_ref: str) -> None:
        try:
            self._vault.delete_secret(self._principal.workspace_id, uuid.UUID(secret_ref))
        except SecretNotFoundError:
            logger.warning("the password of a removed database was already gone")

    def catalogue(self, database_id: uuid.UUID) -> Catalogue:
        """Every table and column that the login can read."""
        with self._reading(self._login(self.row(database_id, hold=True))) as connection:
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
        self._audit("linked", database_id, self.row(database_id).name, body.model_dump())
        return link

    def unlink(self, database_id: uuid.UUID, link_id: uuid.UUID, *, actor: str) -> None:
        row = self.row(database_id)
        link = unlink_table(self._world, row.workspace_id, row.id, link_id, actor=actor)
        self._audit(
            "unlinked", row.id, row.name, {"table": link.table_name, "type_key": link.type_key}
        )

    def about(
        self,
        link: WorldTableLink,
        thing: EntityProfile,
        question: str,
        *,
        asked_at: datetime,
        stop: Event,
    ) -> DatabaseAnswer | None:
        """The rows of a linked table with one of the thing's names, read now.

        ``None`` when an admin no longer ticks the table or the column with the name.
        """
        ticked = _names(_ticked(self.row(link.database_id))).get(link.table_name, [])
        if link.key_column not in ticked:
            return None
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
            asked_at=asked_at,
            stop=stop,
        )

    # --- a question -------------------------------------------------------- #

    def ask(
        self,
        database_id: uuid.UUID,
        question: str,
        query: DatabaseQuery,
        *,
        asked_at: datetime | None = None,
        stop: Event | None = None,
    ) -> DatabaseAnswer:
        """The rows for ``query``. The question, the query and how it went are recorded.

        ``asked_at`` is when a person asked, if that was before this call. Set ``stop`` to
        break it off.
        """
        began, started = asked_at or datetime.now(UTC), monotonic()
        lease = self._lease(database_id)
        # Held while its password is read, so that an edit of both can't come in between.
        row = self.row(database_id, hold=True)
        name, row_limit, ticked = row.name, row.row_limit, _ticked(row)
        details: dict[str, Any] = {}
        parameters: list[str] = []

        def record(error: Exception | None = None, rows: int | None = None) -> None:
            # Its class only: the words can repeat the question's.
            how = {"rows": rows} if error is None else {"error": type(error).__name__}
            asked = WorldDatabaseQuestion(
                id=uuid.uuid4(),
                workspace_id=self._principal.workspace_id,
                database_id=database_id,
                question=redact_secrets(UNSTORABLE.sub("\ufffd", question)),
                parameters=parameters,
                error=str(error) if isinstance(error, DatabaseRefusedError) else None,
            )
            self._record(asked, name, details | how | {"ms": _since(started)}, began, lease)

        try:
            if UNSTORABLE.search(question):
                raise DatabaseRefusedError("The question holds a character that can't be used.")
            if not ticked:
                raise DatabaseRefusedError("No table of this database may be read yet.")
            chosen = _names(ticked)
            with self._reading(self._login(row), stop) as connection:
                check_login(connection, chosen)
                tables, missing = tick(catalogue(connection, chosen).tables, chosen)
                # Another table can be written the same as the one that was ticked.
                own = {(table.schema_name, table.name) for table in ticked}
                tables = [table for table in tables if (table.schema_name, table.name) in own]
                compiled = _compiled(query, tables, missing, row_limit)
                text = shown_sql(compiled)
                parameters = [redact_secrets(value) for value in compiled.parameters]
                details |= {"sql": text, "columns": compiled.columns}
                found = fetch(
                    connection, compiled.statement, compiled.parameters, limit=compiled.limit
                )
        except Exception as exc:
            record(exc)
            raise
        record(rows=len(found.rows))
        return DatabaseAnswer(
            database_id=database_id,
            database=name,
            sql=text,
            parameters=parameters,
            columns=compiled.columns,
            rows=[[v and redact_secrets(v) for v in values] for values in found.rows],
            cut=found.cut,
            missing=missing,
        )

    def _lease(self, database_id: uuid.UUID) -> datetime:
        """Ask alone, until :meth:`_record` ends it: one question at a time."""
        now = datetime.now(UTC)
        until = now + _LEASE
        of = WorldDatabase
        taken = self._session.scalar(
            update(of)
            .where(
                of.id == self.row(database_id).id,
                or_(of.asking_until.is_(None), of.asking_until < now),
            )
            .values(asking_until=until, updated_at=of.updated_at)
            .returning(of.id)
        )
        self._session.commit()
        if taken is None:
            raise ConflictError("Someone else is asking this database. Try again shortly.")
        return until

    def _record(
        self,
        asked: WorldDatabaseQuestion,
        name: str,
        details: dict[str, Any],
        began: datetime,
        lease: datetime,
    ) -> None:
        """Keep the question, the audit entry that names it, and end the lease."""
        session = self._session
        session.rollback()  # It may have failed.
        # A removal for good and this go one after the other, so neither misses the other.
        self._world.repository.lock_names(asked.workspace_id)
        meanwhile = session.scalar(
            select(WorldRemoval.id)
            .where(
                WorldRemoval.workspace_id == asked.workspace_id, WorldRemoval.created_at >= began
            )
            .limit(1)
        )
        if meanwhile:
            asked.question, asked.parameters = REMOVED_TEXT, []
            asked.error = asked.error and REMOVED_TEXT
        session.add(asked)
        of = WorldDatabase
        session.execute(
            update(of)
            .where(of.id == asked.database_id, of.asking_until == lease)
            .values(asking_until=None, updated_at=of.updated_at)
            .execution_options(synchronize_session=False)
        )
        self._audit(
            "asked",
            asked.database_id,
            name,
            {"question_id": str(asked.id), **details},
            result="failure" if "error" in details else "success",
        )
        session.commit()

    # --- helpers ----------------------------------------------------------- #

    @contextmanager
    def _reading(
        self, login: Login, stop: Event | None = None
    ) -> Iterator[psycopg.Connection[Any]]:
        self._session.commit()  # No transaction stays open while the other server is waited for.
        with (
            connect(
                login,
                allowlist=self._settings.outbound_allowlist,
                allow_private=self._settings.ssrf_allow_private,
                stop=stop,
            ) as connection,
            reading(connection),
        ):
            yield connection

    def _login(
        self,
        row: WorldDatabase,
        password: str | None = None,
        changed: Mapping[str, Any] | None = None,
    ) -> Login:
        if password is None:
            try:
                password = self._vault.get_secret(row.workspace_id, uuid.UUID(row.secret_ref))
            except SecretNotFoundError as exc:
                raise DatabaseRefusedError(
                    "The password of this database is gone. An admin can set it again."
                ) from exc
        where = {field: getattr(row, field) for field in _WHERE} | {
            field: value for field, value in (changed or {}).items() if field in _WHERE
        }
        return Login(password=password, **where)

    def _free(self, name: str) -> None:
        if any(row.name == name for row in self.rows()):
            raise ConflictError(f"a database is already called {name!r}")

    def _audit(
        self,
        action: str,
        database_id: uuid.UUID,
        name: str,
        details: dict[str, Any],
        *,
        result: str = "success",
    ) -> None:
        SqlAuditWriter(self._session).emit(
            AuditEvent(
                workspace_id=self._principal.workspace_id,
                action=f"world.database_{action}",
                actor_id=self._principal.user_id,
                target_type="world_database",
                target_id=database_id,
                result=result,
                details={"name": name, **details},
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


def database_tool(question: str, asked_at: datetime, stop: Event) -> McpTool:
    """What chat asks a database with, for who put ``question`` at ``asked_at``. Not over MCP.

    Setting ``stop`` breaks a query off."""

    def handler(ctx: ToolContext, given: DatabaseToolIn) -> BaseModel:
        try:
            answer = for_chat(ctx).ask(
                given.database_id, question, given.query, asked_at=asked_at, stop=stop
            )
            return shortened(answer)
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
