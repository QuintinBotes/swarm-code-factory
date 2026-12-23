"""How many pages of a source may be read in a day, and how many were.

A page is one model call that reads for facts (#760), one page of a scan, or ten
minutes of a recording (#785).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_db.models import KnowledgeSource
from scf_db.models.world import WorldAllowance

__all__ = [
    "pages_per_day",
    "reads_recordings",
    "reads_scans",
    "reserve",
    "scan_pages",
    "scans_used",
    "used_today",
]


def pages_per_day(config: Mapping[str, Any] | None) -> int:
    """A source's daily limit in pages; 0, the default, means it is not read."""
    world = (config or {}).get("world")
    pages = world.get("pages_per_day") if isinstance(world, Mapping) else None
    return pages if type(pages) is int and pages > 0 else 0


def reads_scans(config: Mapping[str, Any] | None) -> bool:
    """Whether an admin has switched on reading a source's scans and pictures."""
    return bool(pages_per_day(config)) and (config or {})["world"].get("read_scans") is True


def reads_recordings(config: Mapping[str, Any] | None) -> bool:
    """Whether an admin has switched on writing out a source's recordings."""
    return bool(pages_per_day(config)) and (config or {})["world"].get("read_recordings") is True


def reserve(
    session: Session, workspace_id: uuid.UUID, bucket: str, pages: int, *, limit: int, now: datetime
) -> bool:
    """Take ``pages`` from today's ``limit`` of ``bucket``, all of them or none."""
    row = (
        WorldAllowance.workspace_id == workspace_id,
        WorldAllowance.bucket == bucket,
        WorldAllowance.day == now.date(),
    )
    if session.scalar(select(WorldAllowance.id).where(*row)) is None:
        try:
            with session.begin_nested():
                session.add(
                    WorldAllowance(workspace_id=workspace_id, bucket=bucket, day=now.date(), used=0)
                )
        except IntegrityError:
            pass  # another worker just added it
    taken = session.execute(
        update(WorldAllowance)
        .where(*row, WorldAllowance.used + pages <= limit)
        .values(used=WorldAllowance.used + pages)
        .execution_options(synchronize_session=False)
    )
    return bool(cast("CursorResult[Any]", taken).rowcount)


def used_today(session: Session, source_id: uuid.UUID, *, now: datetime) -> int:
    """The pages of today's limit a source has used."""
    used = session.scalar(
        select(WorldAllowance.used).where(
            WorldAllowance.bucket == f"source:{source_id}", WorldAllowance.day == now.date()
        )
    )
    return used or 0


def scan_pages(
    session: Session, source: KnowledgeSource, *, now: datetime, recording: bool = False
) -> tuple[int, int] | None:
    """How many pages of scans may be read, today still and in a day; ``None`` for a source
    whose scans are not read. The same for a ``recording``."""
    if not (reads_recordings if recording else reads_scans)(source.config):
        return None
    limit = pages_per_day(source.config)
    return max(0, limit - used_today(session, source.id, now=now)), limit


def scans_used(session: Session, source: KnowledgeSource, pages: int, *, now: datetime) -> None:
    """Count ``pages`` of scans that were read, also when that went over the limit meanwhile."""
    if pages:
        bucket = f"source:{source.id}"
        most = pages + used_today(session, source.id, now=now) + pages_per_day(source.config)
        reserve(session, source.workspace_id, bucket, pages, limit=most, now=now)
