"""Read a person's own Postgres database, behind three walls (#786, ADR-0014).

1. The login: :func:`check_login` refuses one that is a superuser or can write.
2. The form: a :class:`DatabaseQuery` names a table, columns and conditions. Each name is
   looked up among those an admin ticked, and :func:`compile_query` writes the one
   ``SELECT``. No SQL and no function comes from a model or a person.
3. The session: :func:`reading` and :func:`fetch` run it in a read-only transaction that is
   rolled back, for a few seconds and a number of rows at most.

Each wall holds without the other two; the tests try them one at a time.
"""

from __future__ import annotations

import re
import ssl
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal

import certifi
import psycopg
from psycopg import errors, sql
from pydantic import BaseModel, ConfigDict, Field

from scf_api.security.ssrf import SsrfBlockedError, approved_address
from scf_contracts.conditions import Condition, ConditionGroup, ConditionOp

__all__ = [
    "MAX_ROWS",
    "SECONDS",
    "Catalogue",
    "DatabaseQuery",
    "DatabaseRefusedError",
    "DatabaseTable",
    "Login",
    "Result",
    "catalogue",
    "check_login",
    "compile_query",
    "connect",
    "fetch",
    "reading",
    "shown_sql",
    "tick",
]

#: The longest that one question may keep the database busy.
SECONDS = 10.0
MAX_ROWS = 1_000
MAX_BYTES = 1_000_000
#: Characters of one value; a longer one is cut.
MAX_VALUE = 1_000
MAX_CATALOGUE_COLUMNS = 20_000
_BATCH = 100
_MAX_CONDITIONS, _MAX_DEPTH, _MAX_LIST = 50, 5, 200
#: No "/" (a socket on this machine) and no "," (libpq then tries several hosts).
_HOST = re.compile(r"[A-Za-z0-9:][A-Za-z0-9._:-]{0,254}")


class DatabaseRefusedError(Exception):
    """Why a database wasn't read. ``detail`` is its own words, which can hold values, so
    only an admin reads those."""

    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail


# --- the connection -------------------------------------------------------- #


@dataclass(frozen=True)
class Login:
    host: str
    port: int
    database: str
    username: str
    password: str
    tls: str

    def __repr__(self) -> str:
        return f"Login({self.username}@{self.host}:{self.port})"  # never the password


@contextmanager
def connect(
    login: Login, *, allowlist: Sequence[str] = (), allow_private: bool = False
) -> Iterator[psycopg.Connection[Any]]:
    """A connection to the address that was checked, with the certificate checked by name.

    shortcut: a database that accepts and then says nothing holds the caller's thread until
    TCP gives up; add a watchdog when one does.
    """
    host = login.host
    if not _HOST.fullmatch(host):
        raise DatabaseRefusedError("The host must be one name or one address.")
    try:
        address = approved_address(
            f"https://[{host}]" if ":" in host else f"https://{host}",
            allow_private=allow_private,
            allowlist=allowlist,
        )
    except (SsrfBlockedError, ValueError) as exc:
        raise DatabaseRefusedError(
            "SCF may not connect to this host: it has no public address. "
            "The operator can list it in SCF_OUTBOUND_ALLOWLIST.",
            str(exc),
        ) from exc
    if login.tls != "verify-full" and host.lower() not in {name.lower() for name in allowlist}:
        raise DatabaseRefusedError(
            "A connection without encryption is only for a host in SCF_OUTBOUND_ALLOWLIST."
        )
    # The system's authorities, or the operator's SSL_CERT_FILE.
    authorities = ssl.get_default_verify_paths().cafile or certifi.where()
    options: dict[str, Any] = {"hostaddr": str(address)} if address is not None else {}
    try:
        connection = psycopg.connect(
            host=host,
            port=login.port,
            dbname=login.database,
            user=login.username,
            password=login.password,
            sslmode=login.tls,
            sslrootcert=authorities,
            gssencmode="disable",
            connect_timeout=10,
            tcp_user_timeout=15_000,
            application_name="scf",
            **options,
        )
    except psycopg.Error as exc:
        raise DatabaseRefusedError("SCF could not connect to the database.", str(exc)) from exc
    try:
        yield connection
    except psycopg.Error as exc:
        raise _refusal(exc) from exc
    finally:
        connection.close()


def _refusal(exc: psycopg.Error) -> DatabaseRefusedError:
    if isinstance(exc, errors.QueryCanceled):
        return DatabaseRefusedError(f"The database took longer than {SECONDS:.0f} seconds.")
    if isinstance(exc, errors.LockNotAvailable):
        return DatabaseRefusedError("The table is locked by something else. Try again later.")
    if isinstance(exc, errors.InsufficientPrivilege):
        return DatabaseRefusedError("The login may not read this.", str(exc))
    # The name of the error holds no value of a row, and helps the model to ask better.
    return DatabaseRefusedError(
        f"The database did not answer this question ({type(exc).__name__}).", str(exc)
    )


# --- wall one: the login --------------------------------------------------- #

_POWERFUL = ["pg_execute_server_program", "pg_read_server_files", "pg_write_server_files"]


def check_login(connection: psycopg.Connection[Any], tables: Iterable[str] = ()) -> None:
    """Refuse a login that is more than a reader of ``tables``, or could become more."""
    [(strong,)] = connection.execute(
        "SELECT pg_catalog.bool_or(r.rolsuper OR r.rolname = ANY(%s)) "
        "FROM pg_catalog.pg_roles r "
        "WHERE pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER')",
        [_POWERFUL],
    ).fetchall()
    if strong:
        raise DatabaseRefusedError(
            "This login can do too much: it is a superuser, or reaches the server's files. "
            "Make one that can only read."
        )
    writable = connection.execute(
        "SELECT DISTINCT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_roles r ON pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER') "
        "WHERE n.nspname || '.' || c.relname = ANY(%s) AND ("
        "pg_catalog.has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') "
        "OR pg_catalog.has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')) ORDER BY 1",
        [list(tables)],
    ).fetchall()
    if writable:
        raise DatabaseRefusedError(
            f"This login can write to {', '.join(name for (name,) in writable[:5])}. "
            "Use one that can only read."
        )


# --- what is there --------------------------------------------------------- #


class DatabaseColumn(BaseModel):
    name: str
    type: str


class ForeignKey(BaseModel):
    columns: list[str]
    #: The table it points at, and its columns.
    table: str
    to_columns: list[str]


class DatabaseTable(BaseModel):
    #: ``schema.name``, as a question names it.
    table: str
    schema_name: str
    name: str
    #: A view runs whatever its owner put in it.
    view: bool = False
    columns: list[DatabaseColumn]
    links: list[ForeignKey] = Field(default_factory=list)


class Catalogue(BaseModel):
    tables: list[DatabaseTable]
    #: There are more columns than are listed.
    cut: bool = False


def catalogue(
    connection: psycopg.Connection[Any], tables: Iterable[str] | None = None
) -> Catalogue:
    """The tables and columns that the login can read, or those of ``tables``."""
    names = None if tables is None else list(tables)
    found = connection.execute(
        "SELECT c.oid, n.nspname::text, c.relname::text, c.relkind IN ('v', 'm'), "
        "a.attname::text, pg_catalog.format_type(a.atttypid, a.atttypmod) "
        "FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition "
        "AND a.attnum > 0 AND NOT a.attisdropped "
        "AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_' "
        "AND (%s::text[] IS NULL OR n.nspname || '.' || c.relname = ANY(%s::text[])) "
        "AND pg_catalog.has_schema_privilege(n.oid, 'USAGE') "
        "AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT') "
        "ORDER BY 2, 3, a.attnum LIMIT %s",
        [names, names, MAX_CATALOGUE_COLUMNS + 1],
    ).fetchall()
    by_id: dict[int, DatabaseTable] = {}
    for oid, schema, name, view, column, type_ in found[:MAX_CATALOGUE_COLUMNS]:
        table = by_id.setdefault(
            oid,
            DatabaseTable(
                table=f"{schema}.{name}", schema_name=schema, name=name, view=view, columns=[]
            ),
        )
        table.columns.append(DatabaseColumn(name=column, type=type_))
    links = connection.execute(
        "SELECT f.conrelid, f.confrelid, "
        "(SELECT pg_catalog.array_agg(a.attname::text ORDER BY k.n) "
        "FROM pg_catalog.unnest(f.conkey) WITH ORDINALITY k(num, n) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = f.conrelid AND a.attnum = k.num), "
        "(SELECT pg_catalog.array_agg(a.attname::text ORDER BY k.n) "
        "FROM pg_catalog.unnest(f.confkey) WITH ORDINALITY k(num, n) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = f.confrelid AND a.attnum = k.num) "
        "FROM pg_catalog.pg_constraint f "
        "WHERE f.contype = 'f' AND f.conrelid = ANY(%s::oid[]) AND f.confrelid = ANY(%s::oid[]) "
        "ORDER BY f.conname",
        [list(by_id), list(by_id)],
    ).fetchall()
    for of, to, columns, to_columns in links:
        by_id[of].links.append(
            ForeignKey(columns=columns, table=by_id[to].table, to_columns=to_columns)
        )
    return Catalogue(tables=list(by_id.values()), cut=len(found) > MAX_CATALOGUE_COLUMNS)


def tick(
    there: Iterable[DatabaseTable], chosen: Mapping[str, Iterable[str]]
) -> tuple[list[DatabaseTable], list[str]]:
    """The chosen part of what is there, and the names in it that are not there.

    A foreign key counts only when a person chose the columns at both its ends.
    """
    wanted = {table: set(columns) for table, columns in chosen.items()}
    tables = []
    for table in there:
        columns = [c for c in table.columns if c.name in wanted.get(table.table, ())]
        if columns:
            links = [
                link
                for link in table.links
                if wanted[table.table].issuperset(link.columns)
                and wanted.get(link.table, set()).issuperset(link.to_columns)
            ]
            tables.append(table.model_copy(update={"columns": columns, "links": links}))
    present = {f"{t.table}.{c.name}" for t in tables for c in t.columns}
    named = {f"{table}.{column}" for table, columns in wanted.items() for column in columns}
    return tables, sorted(named - present)


# --- wall two: the form ---------------------------------------------------- #


class DatabaseJoin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table: str = Field(description="A table with a foreign key to or from one already named.")
    along: str | None = Field(
        default=None,
        description="The column that holds the foreign key, when there is more than one.",
    )


class DatabaseTotal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    function: Literal["count", "sum", "avg", "min", "max"]
    column: str | None = Field(default=None, description="Left out, count counts the rows.")

    @property
    def label(self) -> str:
        return f"{self.function}({self.column or '*'})"


class DatabaseOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by: str = Field(description="A column, or a total written as sum(schema.table.column).")
    descending: bool = False


class DatabaseQuery(BaseModel):
    """What to read. Tables are written ``schema.table`` and columns ``schema.table.column``,
    exactly as they are listed."""

    model_config = ConfigDict(extra="forbid")

    table: str
    joins: list[DatabaseJoin] = Field(default_factory=list, max_length=4)
    columns: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="What to show; with totals, what to group them by.",
    )
    totals: list[DatabaseTotal] = Field(default_factory=list, max_length=5)
    where: ConditionGroup = Field(
        default_factory=ConditionGroup,
        description="Each field is a column. Dates are written YYYY-MM-DD. Operators: eq, ne, "
        "in, not_in, lt, lte, gt, gte, contains, not_contains, is_null, is_not_null.",
    )
    order: list[DatabaseOrder] = Field(default_factory=list, max_length=5)
    limit: int = Field(default=50, ge=1, le=MAX_ROWS)


@dataclass(frozen=True)
class Compiled:
    statement: sql.Composed
    parameters: list[str]
    #: What each column of the answer is.
    columns: list[str]
    limit: int


_COMPARE = {
    ConditionOp.EQ: "{} = %s",
    ConditionOp.NE: "{} IS DISTINCT FROM %s",
    ConditionOp.LT: "{} < %s",
    ConditionOp.LTE: "{} <= %s",
    ConditionOp.GT: "{} > %s",
    ConditionOp.GTE: "{} >= %s",
    ConditionOp.CONTAINS: "strpos(lower({}::text), lower(%s)) > 0",
    ConditionOp.NOT_CONTAINS: "(strpos(lower({}::text), lower(%s)) > 0) IS NOT TRUE",
}


def compile_query(
    query: DatabaseQuery, tables: Iterable[DatabaseTable], *, row_limit: int
) -> Compiled:
    """The one ``SELECT`` for ``query``. A name that isn't in ``tables`` is refused."""
    return _Compiler(query, tables).compile(row_limit)


class _Compiler:
    def __init__(self, query: DatabaseQuery, tables: Iterable[DatabaseTable]) -> None:
        self._query = query
        self._tables = {table.table: table for table in tables}
        self._columns: dict[str, sql.Composable] = {}
        self._used: list[str] = []
        self._parameters: list[str] = []
        self._conditions = 0

    def compile(self, row_limit: int) -> Compiled:
        query = self._query
        source = self._use(query.table)
        for join in query.joins:
            source += self._join(join)
        groups = {name: self._column(name) for name in query.columns}
        totals = {total.label: self._total(total) for total in query.totals}
        chosen = groups | totals
        if not chosen:
            raise DatabaseRefusedError("Choose at least one column or one total.")
        where = self._group(query.where, 1)
        # With totals, only what is shown can put the rows in order.
        order = [
            (chosen[one.by] if one.by in chosen else self._ordered(one.by, bool(totals)))
            + sql.SQL(" DESC NULLS LAST" if one.descending else " ASC NULLS LAST")
            for one in query.order
        ]
        limit = min(query.limit, row_limit)
        # As text, so that every type can be shown, and cut, so that no value is huge.
        values = [
            sql.SQL("left(({})::text, {})").format(expression, sql.SQL(str(MAX_VALUE + 1)))
            for expression in chosen.values()
        ]
        statement = sql.SQL("SELECT ") + sql.SQL(", ").join(values) + sql.SQL(" FROM ") + source
        if where is not None:
            statement += sql.SQL(" WHERE ") + where
        if groups and totals:
            statement += sql.SQL(" GROUP BY ") + sql.SQL(", ").join(groups.values())
        if order:
            statement += sql.SQL(" ORDER BY ") + sql.SQL(", ").join(order)
        # One more than is shown, to know that there are more.
        statement += sql.SQL(f" LIMIT {limit + 1}")
        return Compiled(statement, self._parameters, list(chosen), limit)

    def _use(self, name: str) -> sql.Composed:
        table = self._tables.get(name)
        if table is None:
            raise DatabaseRefusedError(f"{name[:200]!r} is not one of the tables SCF may read.")
        if name in self._used:
            raise DatabaseRefusedError(f"{name!r} can be used once in a question.")
        alias = f"t{len(self._used)}"
        self._used.append(name)
        for column in table.columns:
            ref = f"{name}.{column.name}"
            if ref in self._columns:
                raise DatabaseRefusedError(f"Two columns are written {ref!r}, so neither is read.")
            self._columns[ref] = _name(alias, column.name)
        return sql.SQL("{} AS {}").format(_name(table.schema_name, table.name), _name(alias))

    def _join(self, join: DatabaseJoin) -> sql.Composed:
        used = list(self._used)
        source = self._use(join.table)
        ways = [
            (of, link)
            for of in [*used, join.table]
            for link in self._tables[of].links
            if of != link.table and join.table in (of, link.table) and link.table in self._used
        ]
        if join.along is not None:
            ways = [
                (of, link)
                for of, link in ways
                if join.along in [f"{of}.{column}" for column in link.columns]
            ]
        if not ways:
            raise DatabaseRefusedError(f"No foreign key that SCF may read leads to {join.table!r}.")
        if len(ways) > 1:
            names = ", ".join(f"{of}.{link.columns[0]}" for of, link in ways)
            raise DatabaseRefusedError(
                f"There is more than one way to {join.table!r}. Say along which: {names}."
            )
        [(of, link)] = ways
        ends = [
            sql.SQL("{} = {}").format(
                self._column(f"{of}.{mine}"), self._column(f"{link.table}.{theirs}")
            )
            for mine, theirs in zip(link.columns, link.to_columns, strict=True)
        ]
        return sql.SQL(" JOIN {} ON {}").format(source, sql.SQL(" AND ").join(ends))

    def _column(self, name: str) -> sql.Composable:
        column = self._columns.get(name)
        if column is None:
            raise DatabaseRefusedError(
                f"{name[:200]!r} is not one of the columns SCF may read in the tables named."
            )
        return column

    def _total(self, total: DatabaseTotal) -> sql.Composable:
        if total.column is None:
            if total.function != "count":
                raise DatabaseRefusedError(f"Say of which column to take the {total.function}.")
            return sql.SQL("count(*)")
        return sql.SQL(f"{total.function}({{}})").format(self._column(total.column))

    def _ordered(self, name: str, totals: bool) -> sql.Composable:
        column = self._column(name)
        if totals:
            raise DatabaseRefusedError(f"Rows can't be put in order by {name!r}: show it as well.")
        return column

    def _group(self, group: ConditionGroup, depth: int) -> sql.Composable | None:
        if depth > _MAX_DEPTH:
            raise DatabaseRefusedError("The conditions are nested too deep.")
        parts = [self._condition(condition) for condition in group.conditions]
        parts += [part for one in group.groups if (part := self._group(one, depth + 1))]
        if not parts:
            return None
        word = sql.SQL(" AND " if group.match == "all" else " OR ")
        return sql.SQL("({})").format(word.join(parts))

    def _condition(self, condition: Condition) -> sql.Composable:
        self._conditions += 1
        if self._conditions > _MAX_CONDITIONS:
            raise DatabaseRefusedError("The question has too many conditions.")
        column, op = self._column(condition.field), condition.op
        if op in (ConditionOp.IS_NULL, ConditionOp.IS_NOT_NULL):
            word = "IS NULL" if op is ConditionOp.IS_NULL else "IS NOT NULL"
            return sql.SQL(f"{{}} {word}").format(column)
        if op in (ConditionOp.IN, ConditionOp.NOT_IN):
            values = condition.value
            if not isinstance(values, list) or not 1 <= len(values) <= _MAX_LIST:
                raise DatabaseRefusedError(f"{op.value} takes a list of 1 to {_MAX_LIST} values.")
            self._parameters += [_value(value) for value in values]
            places = sql.SQL(", ").join([sql.SQL("%s")] * len(values))
            found = sql.SQL("{} IN ({})").format(column, places)
            return found if op is ConditionOp.IN else sql.SQL("({}) IS NOT TRUE").format(found)
        if op not in _COMPARE:
            raise DatabaseRefusedError(f"A database can't be asked with {op.value!r}.")
        self._parameters.append(_value(condition.value))
        return sql.SQL(_COMPARE[op]).format(column)


def _name(*parts: str) -> sql.Identifier:
    # psycopg reads a % in a name as the start of a placeholder.
    return sql.Identifier(*(part.replace("%", "%%") for part in parts))


def _value(value: Any) -> str:
    """A value as text, which Postgres reads as the type of the column beside it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, (str, int, float)):
        raise DatabaseRefusedError("A condition needs one text, number or yes/no.")
    text = str(value)
    if len(text) > MAX_VALUE or "\0" in text:
        raise DatabaseRefusedError("A value in a condition is too long, or can't be used.")
    return text


def shown_sql(compiled: Compiled) -> str:
    """The query for a person, with ``$1`` where the first value goes."""
    numbers = iter(range(1, len(compiled.parameters) + 1))
    return re.sub(
        r"%[%s]",
        lambda match: "%" if match[0] == "%%" else f"${next(numbers)}",
        compiled.statement.as_string(None),
    )


# --- wall three: the session ----------------------------------------------- #


@dataclass(frozen=True)
class Result:
    rows: list[list[str | None]]
    #: There is more than is here.
    cut: bool


@contextmanager
def reading(connection: psycopg.Connection[Any]) -> Iterator[None]:
    """A read-only transaction with short limits, rolled back at the end."""
    connection.read_only = True
    with connection.transaction(force_rollback=True):
        connection.execute(f"SET LOCAL statement_timeout = '{SECONDS:.0f}s'")
        connection.execute("SET LOCAL lock_timeout = '1s'")
        connection.execute("SET LOCAL search_path = ''")
        yield


def fetch(
    connection: psycopg.Connection[Any],
    statement: sql.Composed | sql.SQL,
    parameters: Sequence[str] = (),
    *,
    limit: int,
) -> Result:
    """At most ``limit`` rows and 1 MB of ``statement``, within the time for one question."""
    ends = monotonic() + SECONDS
    rows: list[list[str | None]] = []
    size = 0
    # A cursor on the server: rows past the limit never leave it.
    with connection.cursor(name="scf_question") as cursor:
        cursor.execute(statement, list(parameters))
        while len(rows) <= limit:
            left = int((ends - monotonic()) * 1000)
            if left <= 0:
                raise errors.QueryCanceled
            connection.execute(f"SET LOCAL statement_timeout = {left}")
            wanted = min(_BATCH, limit + 1 - len(rows))
            batch = cursor.fetchmany(wanted)
            for row in batch:
                values = [None if value is None else _shorten(str(value)) for value in row]
                size += sum(len(value.encode()) for value in values if value is not None)
                if size > MAX_BYTES:
                    return Result(rows, cut=True)
                rows.append(values)
            if len(batch) < wanted:
                break
    return Result(rows[:limit], cut=len(rows) > limit)


def _shorten(value: str) -> str:
    return value if len(value) <= MAX_VALUE else f"{value[:MAX_VALUE]}…"
