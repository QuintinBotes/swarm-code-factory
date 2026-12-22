"""SCF's own guides, searched and read inside the app (#753).

* ``GET /help/search`` — the passages that match a query (MCP: ``help_search``);
* ``GET /help/guide`` — one whole guide.

The guides are public and the same for every workspace, so any role may read them.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from scf_api.deps import CurrentPrincipal
from scf_api.schemas.help import HelpGuide, HelpSearchResponse
from scf_api.services.help_service import GuideNotFoundError, read_guide, search_help

#: Most passages one help search returns.
MAX_HELP_RESULTS = 20

router = APIRouter(prefix="/help", tags=["help"])


@router.get("/search", response_model=HelpSearchResponse)
def search(
    principal: CurrentPrincipal,
    q: Annotated[str, Query(min_length=1, max_length=500, description="What to look up")],
    limit: Annotated[int, Query(ge=1, le=MAX_HELP_RESULTS)] = 5,
) -> HelpSearchResponse:
    return search_help(q, limit)


@router.get("/guide", response_model=HelpGuide)
def guide(
    principal: CurrentPrincipal,
    page: Annotated[str, Query(min_length=1, max_length=200, description="A result's page")],
) -> HelpGuide:
    try:
        return read_guide(page)
    except GuideNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
