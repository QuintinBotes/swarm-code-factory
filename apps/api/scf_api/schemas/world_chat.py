"""Request schemas and events of ``POST /world/chat`` (#773)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: The workspace setting that holds the daily number of questions.
CHAT_SETTING = "chat"
MAX_QUESTION_CHARS = 4_000
#: The earlier messages that go with a question.
MAX_HISTORY = 10


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=20_000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS, pattern=r"\S")
    #: What was said before, oldest first.
    history: list[ChatTurn] = Field(default_factory=list, max_length=MAX_HISTORY)
    #: World time, fixed by the person; left out, the question decides.
    at: datetime | None = None
    #: Record time, fixed by the person; left out, the question decides.
    as_of: datetime | None = None


class ChatSource(BaseModel):
    """What a number in an answer stands for, as it was shown."""

    number: int
    kind: Literal["fact", "passage"]
    #: The fact's id, or the passage's.
    id: str
    #: Where it is from: a document, or who said it.
    source: str
    #: The passage, or the fact in words.
    text: str
    #: The words a fact was read from.
    quote: str | None = None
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
    #: The moment it was read at; null is now.
    at: datetime | None = None
    as_of: datetime | None = None


class ChatSettings(BaseModel):
    """How many questions the workspace may ask in a day (UTC); 0 switches chat off."""

    model_config = ConfigDict(extra="forbid")

    questions_per_day: int = Field(default=200, ge=0, le=10_000)


__all__ = [
    "CHAT_SETTING",
    "MAX_HISTORY",
    "MAX_QUESTION_CHARS",
    "ChatIn",
    "ChatSettings",
    "ChatSource",
    "ChatTurn",
]
