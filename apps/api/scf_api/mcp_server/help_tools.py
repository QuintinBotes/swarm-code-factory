"""``help_search``: SCF's own guides for an agent (#753), the read ``GET /help/search`` makes."""

from __future__ import annotations

from pydantic import BaseModel, Field

from scf_api.mcp_server.registry import McpTool, ToolContext
from scf_api.routers.help import MAX_HELP_RESULTS
from scf_api.schemas.help import HelpSearchResponse
from scf_api.services.help_service import search_help


class HelpSearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    k: int = Field(default=5, ge=1, le=MAX_HELP_RESULTS)


def _search(_ctx: ToolContext, args: HelpSearchIn) -> HelpSearchResponse:
    return search_help(args.query, args.k)


HELP_TOOLS: tuple[McpTool, ...] = (
    McpTool(
        "help_search",
        "Search SCF's own guides (setup, concepts, integrations, self-hosting, security), as "
        "shipped with the running version: passages with their page, section and line. For how "
        "SCF works or is configured, not for this workspace's knowledge.",
        HelpSearchIn,
        _search,
    ),
)

__all__ = ["HELP_TOOLS"]
