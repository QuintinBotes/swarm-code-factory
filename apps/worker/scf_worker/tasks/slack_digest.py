"""Post each workspace's daily Slack digest once per local day (#395).

``slack.post_daily_digests`` runs on the beat every few minutes. For each enabled
workspace whose local time has passed its set time, it claims the day in
``slack_digest_delivery`` and posts only if the claim is its own:

* no row for the day: insert one as ``sending``. The unique key on (workspace,
  local day) lets exactly one inserter win, however many beat processes or
  workers run the tick.
* a ``failed`` row: move it back to ``sending`` with one conditional update; only
  the process whose update changed the row posts.
* ``sending`` or ``sent``: someone else has it. A worker that dies mid-post leaves
  ``sending`` behind and the day is not posted again: at most once, never twice.

Slack failures are retried inside :class:`SlackNotifier` under its rules; one that
still fails is recorded as ``failed`` and tried again on a later tick that day.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.redaction import redact_text
from scf_api.services.slack_digest import build_digest, collect_snapshot, due_local_date
from scf_contracts import SlackMessage
from scf_db.models import SlackDigestDelivery, SlackDigestSetting
from scf_db.models.slack_digest import DIGEST_FAILED, DIGEST_SENDING, DIGEST_SENT
from scf_db.session import create_session_factory
from scf_integrations import SlackNotifier
from scf_worker.celery_app import celery_app

__all__ = ["SLACK_DIGEST_TASK", "post_daily_digests", "run_digest_tick"]

logger = logging.getLogger("forge.slack_digest")

SLACK_DIGEST_TASK = "slack.post_daily_digests"


def _claim(session: Session, workspace_id: uuid.UUID, day: date) -> bool:
    """Take the day's digest for this process; ``False`` when another has it or it is done."""
    try:
        session.add(
            SlackDigestDelivery(workspace_id=workspace_id, local_date=day, status=DIGEST_SENDING)
        )
        session.commit()
        return True
    except IntegrityError:
        session.rollback()
    result = cast(
        "CursorResult[Any]",
        session.execute(
            update(SlackDigestDelivery)
            .where(
                SlackDigestDelivery.workspace_id == workspace_id,
                SlackDigestDelivery.local_date == day,
                SlackDigestDelivery.status == DIGEST_FAILED,
            )
            .values(status=DIGEST_SENDING, attempts=SlackDigestDelivery.attempts + 1)
        ),
    )
    taken = result.rowcount
    session.commit()
    return taken == 1


def _finish(
    session: Session,
    workspace_id: uuid.UUID,
    day: date,
    *,
    now: datetime,
    error: str | None = None,
    ts: str | None = None,
) -> None:
    values: dict[str, Any] = (
        {"status": DIGEST_FAILED, "last_error": redact_text(error)[:500]}
        if error is not None
        else {"status": DIGEST_SENT, "sent_at": now, "slack_ts": ts, "last_error": None}
    )
    session.execute(
        update(SlackDigestDelivery)
        .where(
            SlackDigestDelivery.workspace_id == workspace_id,
            SlackDigestDelivery.local_date == day,
            SlackDigestDelivery.status == DIGEST_SENDING,
        )
        .values(**values)
    )
    session.commit()


def run_digest_tick(
    session_factory: sessionmaker[Session], notifier: SlackNotifier, *, now: datetime
) -> dict[str, str]:
    """Post every due digest this process can claim; returns ``{workspace: outcome}``."""
    with session_factory() as session:
        settings = session.scalars(
            select(SlackDigestSetting).where(SlackDigestSetting.enabled.is_(True))
        ).all()
        session.expunge_all()
    outcomes: dict[str, str] = {}
    for setting in settings:
        workspace = str(setting.workspace_id)
        day = due_local_date(local_time=setting.local_time, timezone=setting.timezone, now=now)
        if day is None:
            continue
        with session_factory() as session:
            if not _claim(session, setting.workspace_id, day):
                continue
        try:
            text = build_digest(
                collect_snapshot(session_factory, workspace_id=setting.workspace_id, until=now)
            )
            result = notifier.notify(SlackMessage(channel=setting.channel, text=text))
            error = None if result.ok else (result.error or "slack refused the message")
        except Exception as exc:  # a failed read or post is retried on a later tick
            logger.warning("slack digest failed for workspace %s", workspace, exc_info=True)
            result, error = None, f"{type(exc).__name__}: {exc}"
        with session_factory() as session:
            _finish(
                session,
                setting.workspace_id,
                day,
                now=now,
                error=error,
                ts=result.ts if result is not None else None,
            )
        outcomes[workspace] = DIGEST_SENT if error is None else DIGEST_FAILED
    return outcomes


@celery_app.task(name=SLACK_DIGEST_TASK)
def post_daily_digests() -> dict[str, str]:
    """Beat entrypoint: post the digests that are due and not yet posted today."""
    from scf_api.routers.integration import get_slack_notifier

    return run_digest_tick(create_session_factory(), get_slack_notifier(), now=datetime.now(UTC))
