"""Responses of the search over SCF's own guides (#753)."""

from __future__ import annotations

from pydantic import BaseModel


class HelpPassage(BaseModel):
    """A passage of a guide: its ``page`` under ``docs/``, section and first line."""

    page: str
    title: str
    heading: str
    line: int
    text: str


class HelpSearchResponse(BaseModel):
    """The best passages first, from the guides of the running ``version``."""

    version: str
    results: list[HelpPassage]


class HelpGuide(BaseModel):
    """One whole guide as Markdown text."""

    version: str
    page: str
    title: str
    text: str
