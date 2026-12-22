"""Direct knowledge reads over MCP (spec J §2.4.1, D-e).

One ``assemble_context`` call per question leaves an agent no way to follow
up, so two read-only tools sit next to it. Each calls the REST handler of the
same read (``POST /knowledge/search``, ``GET /knowledge/document``), so MCP and
REST cannot drift: the search envelope's ``legs``/``vector_leg``/``rerank``
come back as-is, both are workspace-scoped, and every passage carries its
source label (ADR-0014).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from scf_api.mcp_server.registry import McpTool, ToolContext
from scf_api.mcp_server.world_tools import _call
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.knowledge import MAX_DOCUMENT_TOKENS, MAX_SEARCH_K, get_knowledge_service
from scf_api.schemas.knowledge import KnowledgeDocumentResponse, KnowledgeSearchResponse
from scf_contracts import KnowledgeScope
from scf_contracts.enums import KnowledgeSourceKind


class KnowledgeSearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=4_000)
    k: int = Field(default=10, ge=1, le=MAX_SEARCH_K)
    kinds: list[KnowledgeSourceKind] | None = Field(
        default=None, description="Only these source kinds (repo, mcp, document, url)"
    )
    at: datetime | None = Field(
        default=None, description="Search what the documents said at this moment (default now)"
    )
    source: str | None = Field(
        default=None, min_length=1, description="Only this knowledge source, by id, name or uri"
    )
    path: str | None = Field(
        default=None,
        min_length=1,
        max_length=1024,
        description="Only this path and what is under it, or a pattern: * is any text, ? one "
        "character (docs/, *.md, */tests/*)",
    )
    indexed_after: datetime | None = Field(
        default=None,
        description="Only passages indexed as new or changed since this time (ISO 8601, UTC "
        "without a zone)",
    )
    indexed_before: datetime | None = Field(
        default=None, description="Only passages indexed before this time"
    )
    offset: int = Field(
        default=0, ge=0, le=1_000, description="next_offset of the page before, for the next page"
    )


class KnowledgeDocumentIn(BaseModel):
    source: str = Field(
        min_length=1,
        description="Knowledge source id, or its name or uri as GET /knowledge/sources lists them",
    )
    path: str = Field(min_length=1, description="Document path, as search results show it")
    max_tokens: int = Field(default=8_000, ge=1, le=MAX_DOCUMENT_TOKENS)
    at: datetime | None = Field(
        default=None, description="The document as it was at this moment (default now)"
    )
    cursor: str | None = Field(
        default=None, max_length=64, description="next_cursor of the part before, to read on"
    )


def _search(ctx: ToolContext, args: KnowledgeSearchIn) -> KnowledgeSearchResponse:
    def run() -> KnowledgeSearchResponse:
        source_ids = []
        if args.source is not None:
            workspace_id = ctx.principal.workspace_id
            source = knowledge_router.workspace_source(ctx.session, workspace_id, args.source)
            source_ids = [source.id]
        return knowledge_router.search(
            svc=ctx.provide(get_knowledge_service),
            principal=ctx.principal,
            request=knowledge_router.SearchRequest(
                query=args.query,
                k=args.k,
                offset=args.offset,
                at=args.at,
                scope=KnowledgeScope(
                    source_types=[kind.value for kind in args.kinds or ()],
                    source_ids=source_ids,
                    path_globs=[args.path] if args.path is not None else [],
                    indexed_after=args.indexed_after,
                    indexed_before=args.indexed_before,
                ),
            ),
        )

    return _call(run)


def _document(ctx: ToolContext, args: KnowledgeDocumentIn) -> KnowledgeDocumentResponse:
    return _call(
        lambda: knowledge_router.document(
            principal=ctx.principal,
            session=ctx.session,
            source=args.source,
            path=args.path,
            max_tokens=args.max_tokens,
            at=args.at,
            cursor=args.cursor,
        )
    )


KNOWLEDGE_TOOLS: tuple[McpTool, ...] = (
    McpTool(
        "knowledge_search",
        "Hybrid search over this workspace's knowledge index (code, docs, issues, PRs, "
        "commits): up to 50 source-labelled passages, one per file (a file's other hits are "
        "listed in metadata.related), with the honest legs/vector_leg/rerank envelope. Filter by "
        "source, path or date, and pass next_offset as offset for the next page. Use it to "
        "follow up after assemble_context. `at` searches the documents as they were at a past "
        "moment; code only as far as it did not change since. `history_starts` names the "
        "sources that don't go back so far.",
        KnowledgeSearchIn,
        _search,
    ),
    McpTool(
        "knowledge_document",
        "One whole document (a file, issue or PR) from a knowledge source, its chunks in "
        "order, capped at max_tokens (ceil(chars / 4) of each passage as serialized, metadata "
        "included); `truncated` says the rest was left out: pass next_cursor as cursor to read "
        "on. A part without passages needs a larger max_tokens.",
        KnowledgeDocumentIn,
        _document,
        # Already capped at max_tokens with whole passages; never cut again.
        max_text_chars=None,
    ),
)

__all__ = ["KNOWLEDGE_TOOLS", "MAX_SEARCH_K"]
