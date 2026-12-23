"""What ``/world/databases`` takes and gives (#786)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from scf_api.schemas.world_chat import MAX_QUESTION_CHARS
from scf_api.services.database_query import MAX_ROWS, DatabaseQuery, DatabaseTable

Tls = Literal["verify-full", "disable"]


class _Connection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class DatabaseIn(_Connection):
    name: str = Field(min_length=1, max_length=80)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = Field(min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=1000)
    tls: Tls = "verify-full"


class TickedTable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: ``schema.name``, as the catalogue lists it.
    table: str
    columns: list[str] = Field(min_length=1, max_length=1600)


class DatabaseEditIn(_Connection):
    """What to change. A change of where to connect, or as whom, needs the password again, so
    that a saved one is never sent anywhere else."""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    database: str | None = Field(default=None, min_length=1, max_length=255)
    username: str | None = Field(default=None, min_length=1, max_length=255)
    password: SecretStr | None = Field(default=None, min_length=1, max_length=1000)
    tls: Tls | None = None
    row_limit: int | None = Field(default=None, ge=1, le=MAX_ROWS)
    #: All that may be read from now on.
    tables: list[TickedTable] | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _password_goes_with_the_place(self) -> Self:
        if self.moves and self.password is None:
            raise ValueError("give the password again to change where or how SCF connects")
        return self

    @property
    def moves(self) -> set[str]:
        return self.model_fields_set & {"host", "port", "database", "username", "tls"}


class DatabaseOut(BaseModel):
    """A connection. Only an admin gets the fields that can be null."""

    id: uuid.UUID
    name: str
    #: What may be read.
    tables: list[DatabaseTable]
    row_limit: int
    created_at: datetime
    host: str | None = None
    port: int | None = None
    database: str | None = None
    username: str | None = None
    tls: str | None = None


class TableLinkIn(BaseModel):
    """What a table means: a kind, the name of the thing, and relations."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(max_length=255)
    type_key: str = Field(max_length=40)
    key_column: str = Field(max_length=255)
    #: The key of a relation, by the name of the column that gives it.
    columns: dict[str, str] = Field(default_factory=dict)


class TableLinkOut(BaseModel):
    id: uuid.UUID
    table: str
    type_key: str
    key_column: str
    columns: dict[str, str]
    decided_by: str
    decided_by_name: str | None = None


class TableLinkSuggestionOut(BaseModel):
    """A suggestion for a table, or for one ``column`` of a linked table. It is accepted or
    rejected as any other: ``POST /world/proposals/{proposal_id}/decision``."""

    proposal_id: uuid.UUID
    table: str
    column: str | None = None
    #: The kind, or for a column the relation.
    target_key: str
    key_column: str | None = None
    why: str


class TableLinksOut(BaseModel):
    items: list[TableLinkOut]
    suggestions: list[TableLinkSuggestionOut]


class DatabasesOut(BaseModel):
    items: list[DatabaseOut]


class DatabaseAskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The question in words, for the audit record.
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    query: DatabaseQuery


class DatabaseAnswer(BaseModel):
    """The rows, and the query they are from. Every value is text, or null."""

    database_id: uuid.UUID
    database: str
    sql: str
    #: What stands for ``$1``, ``$2`` and so on in ``sql``.
    parameters: list[str]
    columns: list[str]
    rows: list[list[str | None]]
    #: There are more rows than these.
    cut: bool
    #: Ticked columns that are no longer in the database.
    missing: list[str]


__all__ = [
    "DatabaseAnswer",
    "DatabaseAskIn",
    "DatabaseEditIn",
    "DatabaseIn",
    "DatabaseOut",
    "DatabasesOut",
    "TableLinkIn",
    "TableLinkOut",
    "TableLinkSuggestionOut",
    "TableLinksOut",
    "TickedTable",
]
