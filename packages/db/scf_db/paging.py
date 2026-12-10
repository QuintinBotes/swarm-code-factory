"""Raise a page: the one function anything that must wake a person calls (#625).

It only queues the page, in the caller's transaction, so a change that rolls back pages
no one. The worker's ``paging.deliver`` task sends it, to the Slack channel a workspace
admin set; a workspace without one keeps the page in its inbox alone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models.paging import Page

__all__ = ["raise_page"]


def raise_page(
    session: Session, workspace_id: uuid.UUID, reason: ExceptionReason, *, key: str, link: str
) -> None:
    """Queue one page for ``reason``; the same ``key`` pages once. The caller commits.

    ``key`` and ``link`` are SCF's own identifiers, never a repository's content.
    """
    if not reason.pages:
        raise ValueError(f"{reason.value} waits in the inbox; it does not page")
    try:
        with session.begin_nested():
            session.add(
                Page(
                    workspace_id=workspace_id,
                    reason=reason.value,
                    key=key,
                    link=link,
                    next_at=datetime.now(UTC),
                )
            )
    except IntegrityError:
        return  # already raised
