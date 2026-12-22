"""How far back the documents can be searched, and forgetting what is older (#781)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from scf_contracts.dtos import KnowledgeScope
from scf_db.models import KnowledgeSource, RetrievalChunkPast, Workspace
from scf_knowledge.stores import HISTORY_FROM, source_filter

__all__ = ["HISTORY_SETTING", "HistorySettings", "HistoryStart", "forget_past", "history_starts"]

#: Where :class:`HistorySettings` lives in ``workspace.settings``.
HISTORY_SETTING = "knowledge_history"


class HistorySettings(BaseModel):
    """How long a passage that changed or went can still be searched at a past date."""

    days: int = Field(default=365, ge=1, le=3650)


class HistoryStart(NamedTuple):
    """A source that has nothing for the moment that was asked for."""

    source_id: str
    name: str
    starts_at: datetime


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def history_starts(session: Session, scope: KnowledgeScope) -> list[HistoryStart]:
    """The sources in ``scope`` whose history begins only after ``scope.at``."""
    if scope.at is None:
        return []
    stmt = (
        select(KnowledgeSource.id, KnowledgeSource.name, HISTORY_FROM)
        .where(scope.at < HISTORY_FROM, *source_filter(scope))
        .order_by(KnowledgeSource.name, KnowledgeSource.id)
    )
    if scope.workspace_id is not None:
        stmt = stmt.where(KnowledgeSource.workspace_id == scope.workspace_id)
    return [
        HistoryStart(str(source_id), name, _utc(starts_at))
        for source_id, name, starts_at in session.execute(stmt)
    ]


def forget_past(session: Session, *, now: datetime) -> int:
    """Delete the past passages each workspace keeps no longer; how many. The caller commits."""
    forgotten = 0
    for workspace_id, settings in session.execute(select(Workspace.id, Workspace.settings)):
        kept = HistorySettings.model_validate((settings or {}).get(HISTORY_SETTING) or {})
        limit = now - timedelta(days=kept.days)
        forgotten += len(
            session.execute(
                delete(RetrievalChunkPast)
                .where(
                    RetrievalChunkPast.workspace_id == workspace_id,
                    RetrievalChunkPast.gone_at < limit,
                )
                .returning(RetrievalChunkPast.id)
                .execution_options(synchronize_session=False)
            ).all()
        )
        # Before that moment some of what was there is missing, so no search answers for it.
        session.execute(
            update(KnowledgeSource)
            .where(KnowledgeSource.workspace_id == workspace_id, limit > HISTORY_FROM)
            .values(history_from=limit, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
    return forgotten
