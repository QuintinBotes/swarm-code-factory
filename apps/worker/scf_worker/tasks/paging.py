"""Send the pages a workspace raised to its Slack channel (#625).

``paging.deliver`` runs on the beat every minute. It claims each due page with one
conditional update that also sets when the page is tried again, so two beats never send
the same try twice. A page Slack refused, or whose worker died while sending, is tried
again until :data:`MAX_ATTEMPTS`: a page may arrive twice, never silently not at all.

A workspace whose admin has not turned paging on is sent nothing, and a page raised then
is not sent later. The message is fixed text: the reason, the workspace's name and the
time, never anything of a repository or a run.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.redaction import redact_text
from scf_contracts import SlackMessage
from scf_db.models import Page, PagingSetting, Workspace
from scf_db.session import create_session_factory
from scf_integrations import SlackNotifier
from scf_worker.celery_app import celery_app

__all__ = ["MAX_ATTEMPTS", "PAGING_TASK", "deliver_pages", "run_paging_tick"]

logger = logging.getLogger("scf.paging")

PAGING_TASK = "paging.deliver"
#: An hour of tries, at one each ``RETRY_AFTER``.
MAX_ATTEMPTS = 12
RETRY_AFTER = timedelta(minutes=5)


def _claim(session: Session, page_id: uuid.UUID, now: datetime) -> Page | None:
    """Take this try of a due page; ``None`` when another process has it."""
    result = cast(
        "CursorResult[Any]",
        session.execute(
            update(Page)
            .where(Page.id == page_id, Page.next_at <= now)
            .values(attempts=Page.attempts + 1, next_at=now + RETRY_AFTER)
            .execution_options(synchronize_session=False)
        ),
    )
    session.commit()
    return session.get_one(Page, page_id) if result.rowcount == 1 else None


def _text(page: Page, workspace: str) -> str:
    reason = page.reason.replace("_", " ")
    at = page.created_at.strftime("%Y-%m-%d %H:%M")
    # Slack reads <, > and & as its own markup.
    name = workspace.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"SCF needs a person now: *{reason}*, in {name} since {at} UTC. Open the SCF inbox."


def run_paging_tick(
    session_factory: sessionmaker[Session], notifier: SlackNotifier, *, now: datetime
) -> dict[str, str]:
    """Send every due page this process can claim; returns ``{page: outcome}``."""
    with session_factory() as session:
        due = session.scalars(
            select(Page.id).where(Page.next_at <= now).order_by(Page.next_at).limit(100)
        ).all()
    outcomes: dict[str, str] = {}
    for page_id in due:
        with session_factory() as session:
            page = _claim(session, page_id, now)
            if page is None:
                continue
            channel = session.scalar(
                select(PagingSetting.channel).where(
                    PagingSetting.workspace_id == page.workspace_id,
                    PagingSetting.enabled.is_(True),
                )
            )
            if channel is None:
                page.next_at, page.last_error = None, "paging was not turned on"
            else:
                error = _send(notifier, channel, _text(page, _name(session, page)))
                if error is None:
                    page.next_at, page.sent_at, page.last_error = None, now, None
                else:
                    page.last_error = redact_text(error)[:500]
                    if page.attempts >= MAX_ATTEMPTS:
                        page.next_at = None
                    logger.error("page %s was not sent: %s", page.id, page.last_error)
            outcomes[str(page_id)] = page.last_error or "sent"
            session.commit()
    return outcomes


def _name(session: Session, page: Page) -> str:
    return session.scalar(select(Workspace.name).where(Workspace.id == page.workspace_id)) or ""


def _send(notifier: SlackNotifier, channel: str, text: str) -> str | None:
    """Post the page; returns why it was not sent."""
    try:
        result = notifier.notify(SlackMessage(channel=channel, text=text))
    except Exception as exc:  # tried again on a later tick
        return f"{type(exc).__name__}: {exc}"
    return None if result.ok else (result.error or "slack refused the message")


@celery_app.task(name=PAGING_TASK)
def deliver_pages() -> dict[str, str]:
    """Beat entrypoint: send the pages that are due."""
    from scf_api.routers.integration import get_slack_notifier

    return run_paging_tick(create_session_factory(), get_slack_notifier(), now=datetime.now(UTC))
