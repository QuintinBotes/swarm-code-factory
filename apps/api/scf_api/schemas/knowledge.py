"""Knowledge search response schemas (spec J §2.5, ADR-0018).

The search envelope makes retrieval degradation *visible* instead of silent:
every response names the legs that actually ran (``legs``), whether the vector
leg is configured (``vector_leg``), and the rerank state (``rerank`` —
``"off"`` when no reranker is configured, the provider name when this call
was cross-encoded, or ``"fallback"`` when a configured reranker's call
degraded to weighted-RRF order). A fresh
install therefore searches honestly by BM25 alone, and no response ever
implies semantic ranking that did not happen.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field

from scf_api.schemas.world import DocumentOut
from scf_contracts import RetrievedChunk
from scf_world.added import MAX_STATEMENTS

__all__ = [
    "DocumentAdded",
    "DocumentIn",
    "KnowledgeDocumentResponse",
    "KnowledgeHistoryStart",
    "KnowledgePassage",
    "KnowledgeReading",
    "KnowledgeReadingIn",
    "KnowledgeSearchResponse",
    "KnowledgeSourceSummary",
    "KnowledgeSyncEnqueued",
    "KnowledgeSyncRunStatus",
    "StatementResult",
    "StatementsIn",
    "StatementsOut",
]


class KnowledgePassage(RetrievedChunk):
    """A retrieved chunk with its label ``"{source kind}:{source uri}:{path}"`` (ADR-0014)."""

    source: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def url(self) -> str | None:
        """Where a GitHub issue or pull request of a tracker source can be opened (#757)."""
        item = _TRACKER_ITEM.fullmatch(self.path or "")
        repo = (self.source_uri or "").removesuffix(".git").rstrip("/")
        if item is None or not repo.startswith("https://github.com/"):
            return None
        return f"{repo}/{'pull' if item[1] == 'pulls' else 'issues'}/{item[2]}"


#: A tracker item's path (:mod:`scf_knowledge.tracker`).
_TRACKER_ITEM = re.compile(r"(issues|pulls)/([0-9]+)")


class KnowledgeHistoryStart(BaseModel):
    """A source that can't say what it held at the moment asked for (#781)."""

    source_id: str
    name: str
    #: The first moment it can be searched at.
    starts_at: datetime


class KnowledgeSearchResponse(BaseModel):
    """Envelope for ``POST /knowledge/search``."""

    results: list[KnowledgePassage] = Field(default_factory=list)
    legs: list[str] = Field(default_factory=lambda: ["bm25"])
    vector_leg: str = "unconfigured"
    rerank: str = "off"
    #: The moment that was searched, null for now; and the sources whose history begins
    #: only after it, of which nothing is in ``results``.
    at: datetime | None = None
    history_starts: list[KnowledgeHistoryStart] = Field(default_factory=list)
    #: The ``offset`` of the next page; ``None`` after the last one.
    next_offset: int | None = None


class KnowledgeDocumentResponse(BaseModel):
    """Envelope for ``GET /knowledge/document``: one document's chunks in order.

    ``passages`` are whole chunks in document order, each labelled with its
    source (ADR-0014), until the next would pass ``max_tokens``
    (``ceil(len / 4)`` of each serialized passage, metadata included);
    ``truncated`` says the rest was left out, and ``next_cursor`` reads on from there.
    A part without passages means the next one alone is larger than ``max_tokens``.
    """

    source_id: str
    source: str
    path: str
    passages: list[KnowledgePassage] = Field(default_factory=list)
    tokens: int = 0
    total_chunks: int = 0
    truncated: bool = False
    next_cursor: str | None = None


class KnowledgeSyncEnqueued(BaseModel):
    """``POST /knowledge/sync`` of a tracker source or a checked-out tree: the worker runs it.

    ``sync_run_id`` names the run ``GET /knowledge/sources/{id}/sync`` reports
    (a tree's sync; a tracker sync has none).
    """

    status: Literal["enqueued"] = "enqueued"
    source_id: str
    sync_run_id: str | None = None


class KnowledgeSyncRunStatus(BaseModel):
    """A source's latest background sync: ``pending``, ``running``, ``succeeded`` or ``failed``.

    While it runs, ``resources_seen`` (files read and written) and the chunk
    counts grow batch by batch; ``resources_skipped`` (files left out) is set
    when it ends, with ``files_skipped`` counting them per reason and
    ``files_skipped_sample`` naming a bounded sample as ``"<path> (<reason>)"``.
    """

    id: str
    mode: str
    status: str
    resources_seen: int
    resources_skipped: int
    files_skipped: dict[str, int] = Field(default_factory=dict)
    files_skipped_sample: list[str] = Field(default_factory=list)
    chunks_indexed: int
    chunks_skipped: int
    chunks_deleted: int
    error: str | None
    created_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None


class KnowledgeSourceSummary(BaseModel):
    """One ``GET /knowledge/sources`` row: never the source's config or a uri credential.

    ``stale`` is true past ``freshness_sla_minutes`` (or when never synced): an
    MCP source without its own SLA is held to 30 minutes, any other source only
    to an explicit one. ``syncable`` says ``POST /knowledge/sync`` can sync it
    from its id alone (a GitHub tracker or a local checkout source). ``embedded_chunk_count`` of
    ``chunk_count`` is the embedding coverage (ADR-0018: chunks without vectors
    are shown, not hidden); ``file_count`` is their distinct paths. The counts
    are those of the end of the source's last sync. ``sync_status`` and ``sync_error``
    are those of its newest sync run: ``failed`` says why.
    """

    id: str
    name: str
    kind: str
    uri: str
    tracker: str | None = None
    #: Which shared drive or cloud storage it is.
    drive: str | None = None
    syncable: bool = False
    sync_mode: str
    sync_status: str | None = None
    sync_error: str | None = None
    #: ``page``, ``feed`` or ``json_feed`` for what is read from the web.
    web_format: str | None = None
    #: How often it is read again, null for only by hand; when next; and how many syncs in a
    #: row have failed, each of which doubles the wait.
    refresh_minutes: int | None = None
    next_refresh_at: datetime | None = None
    failures: int = 0
    last_synced_at: datetime | None = None
    #: The commit the index matches, ``None`` when that is not known.
    last_synced_commit: str | None = None
    freshness_sla_minutes: int | None = None
    stale: bool = False
    chunk_count: int = 0
    embedded_chunk_count: int = 0
    file_count: int = 0
    newest_chunk_at: datetime | None = None


class KnowledgeReadingIn(BaseModel):
    """``PUT /knowledge/sources/{id}/reading``: how many pages a day are read for facts; 0 is off.

    A page is one model call over at most 6,000 characters. ``versions_kept`` is how many
    versions of each document keep their text. With ``read_scans``, scans and pictures are
    read too, and each of their pages counts as one. With ``read_recordings``, only for the
    documents added by hand, what is said in a recording is written out, and ten minutes count
    as a page. Left out, each stays as it is.
    """

    pages_per_day: int = Field(ge=0, le=10_000)
    versions_kept: int | None = Field(default=None, ge=1, le=50)
    read_scans: bool | None = None
    read_recordings: bool | None = None


class KnowledgeReading(KnowledgeReadingIn):
    """Reading a source's documents for facts: its limit, today's use and the cost so far.

    ``documents`` counts them by status. The day is UTC.
    """

    versions_kept: int
    read_scans: bool
    read_recordings: bool
    pages_today: int
    cost_usd: float
    documents: dict[str, int]
    #: Whether there is a model to read with; without one nothing is read.
    model_configured: bool


class DocumentIn(BaseModel):
    """``POST /knowledge/documents``: a document given as text."""

    text: str = Field(min_length=1)
    #: Of the text; HTML is turned into its readable text.
    format: Literal["text", "markdown", "html"] = "markdown"
    #: Left out, the first line.
    title: str | None = Field(default=None, max_length=255)
    #: What the caller calls it: other text under the same name is a new version.
    client_ref: str | None = Field(default=None, min_length=1, max_length=512)


class DocumentAdded(BaseModel):
    """A document that was added, or was here already (``created`` is false)."""

    created: bool
    document: DocumentOut


class StatementsIn(BaseModel):
    """``POST /knowledge/documents/{id}/statements``; any item's form is checked by itself."""

    statements: list[Any] = Field(min_length=1, max_length=MAX_STATEMENTS)


class StatementResult(BaseModel):
    status: Literal["recorded", "known", "refused"]
    fact_id: uuid.UUID | None = None
    #: Why it was refused.
    reason: str | None = None


class StatementsOut(BaseModel):
    """One result for each statement, in the order they were sent."""

    items: list[StatementResult]
