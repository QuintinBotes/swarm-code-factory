"""What chat takes and gives: ``POST /world/chat`` (#773) and saved conversations (#774)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The workspace setting that holds the daily number of questions.
CHAT_SETTING = "chat"
MAX_QUESTION_CHARS = 4_000
#: The earlier messages that go with a question.
MAX_HISTORY = 10
MAX_TITLE = 200


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=20_000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str | None = Field(
        default=None, min_length=1, max_length=MAX_QUESTION_CHARS, pattern=r"\S"
    )
    #: What was said before, oldest first.
    history: list[ChatTurn] = Field(default_factory=list, max_length=MAX_HISTORY)
    #: World time, fixed by the person; left out, the question decides.
    at: datetime | None = None
    #: Record time, fixed by the person; left out, the question decides.
    as_of: datetime | None = None
    #: The person's own conversation: the question and its answer are kept in it, and what
    #: was said before is read from it.
    conversation_id: uuid.UUID | None = None
    #: An answer in that conversation whose question is asked again.
    retry_of: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_question(self) -> Self:
        if (self.question is None) == (self.retry_of is None):
            raise ValueError("give either a question or the answer to retry")
        if self.retry_of is not None and self.conversation_id is None:
            raise ValueError("an answer is retried in its conversation")
        if self.history and self.conversation_id is not None:
            raise ValueError("a conversation has its own history")
        return self


class ChatSource(BaseModel):
    """What a number in an answer stands for, as it was shown."""

    number: int
    kind: Literal["fact", "passage", "rows"]
    #: The fact's id, or the passage's; for rows, the database's and a hash of the query.
    id: str
    #: Where it is from: a document, or who said it.
    source: str
    #: The passage, the fact in words, or how many rows there are.
    text: str
    #: The words a fact was read from.
    quote: str | None = None
    #: The document SCF read those words in, if it was read as one.
    document_id: str | None = None
    #: "plan", "disputed: 2 values", "worked out by a rule (transitive)", …
    labels: list[str] = Field(default_factory=list)
    #: The thing a fact is about.
    subject_id: str | None = None
    #: When a fact is true, as precisely as it is known.
    valid_from: str | None = None
    valid_to: str | None = None
    recorded_at: datetime | None = None
    path: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    #: What a database was asked, and answered (#786).
    sql: str | None = None
    parameters: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    rows: list[list[str | None]] = Field(default_factory=list)
    #: The moment it was read at; null is now.
    at: datetime | None = None
    as_of: datetime | None = None


class ChatSettings(BaseModel):
    """How many questions the workspace may ask in a day (UTC); 0 switches chat off."""

    model_config = ConfigDict(extra="forbid")

    questions_per_day: int = Field(default=200, ge=0, le=10_000)


class ConversationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    #: Left out, the first question gives it one.
    title: str = Field(default="", max_length=MAX_TITLE)


class ConversationEditIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=MAX_TITLE)


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    created_at: datetime
    last_asked_at: datetime


class ConversationListOut(BaseModel):
    items: list[ConversationOut]
    total: int


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: Literal["user", "assistant"]
    text: str
    sources: list[ChatSource]
    at: datetime | None
    as_of: datetime | None
    #: What the person set of that moment; null is what the model chose.
    set_at: datetime | None
    set_as_of: datetime | None
    status: Literal["running", "done", "stopped", "failed"]
    error: str | None
    retry_of: uuid.UUID | None
    cost_usd: Decimal
    created_at: datetime


class ConversationDetailOut(ConversationOut):
    #: Oldest first.
    messages: list[MessageOut]


__all__ = [
    "CHAT_SETTING",
    "MAX_HISTORY",
    "MAX_QUESTION_CHARS",
    "MAX_TITLE",
    "ChatIn",
    "ChatSettings",
    "ChatSource",
    "ChatTurn",
    "ConversationDetailOut",
    "ConversationEditIn",
    "ConversationIn",
    "ConversationListOut",
    "ConversationOut",
    "MessageOut",
]
