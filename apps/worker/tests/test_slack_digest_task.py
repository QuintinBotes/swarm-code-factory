"""``slack.post_daily_digests``: once per workspace and local day (#395, criteria 3 and 5)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import SlackDigestDelivery, SlackDigestSetting, Workspace
from scf_integrations import SlackNotifier
from scf_worker.beat import BEAT_SCHEDULE, SLACK_DIGEST_TASK
from scf_worker.tasks.slack_digest import run_digest_tick

WS = uuid.UUID("00000000-0000-0000-0000-0000000395b1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000395b2")
# 11:00 in Amsterdam (summer time): after a 10:00 digest, before an 18:00 one.
NOW = datetime(2026, 6, 12, 9, 0, tzinfo=UTC)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="A", slug="a"), Workspace(id=WS2, name="B", slug="b")]
        )
        session.add(
            SlackDigestSetting(
                workspace_id=WS,
                enabled=True,
                channel="#factory",
                local_time="10:00",
                timezone="Europe/Amsterdam",
            )
        )
        session.commit()
    yield sf
    engine.dispose()


class Slack:
    """A Slack Web API double: answers each ``chat.postMessage`` from a script."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.posts: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(json.loads(request.content))
        if self.answers:
            return self.answers.pop(0)
        return httpx.Response(200, json={"ok": True, "channel": "C1", "ts": "1.2"})

    def notifier(self) -> SlackNotifier:
        return SlackNotifier(
            token="xoxb-test",
            transport=httpx.MockTransport(self.handler),
            max_retries=2,
            sleep=lambda _: None,
        )


def _deliveries(factory: sessionmaker[Session]) -> list[SlackDigestDelivery]:
    with factory() as session:
        return list(session.scalars(select(SlackDigestDelivery)))


def test_the_beat_runs_the_digest_every_few_minutes() -> None:
    entry = BEAT_SCHEDULE["slack-post-daily-digests"]
    assert entry["task"] == SLACK_DIGEST_TASK
    assert float(entry["schedule"]) <= 600  # type: ignore[arg-type]


def test_it_posts_once_after_the_set_time_and_never_again_that_day(factory) -> None:
    slack = Slack()

    assert run_digest_tick(factory, slack.notifier(), now=NOW) == {str(WS): "sent"}
    # A later tick, a restarted worker and a second beat process all find the day taken.
    for later in (NOW + timedelta(minutes=5), NOW + timedelta(hours=8)):
        assert run_digest_tick(factory, slack.notifier(), now=later) == {}

    assert len(slack.posts) == 1
    assert slack.posts[0]["channel"] == "#factory"
    assert slack.posts[0]["text"].startswith("SCF daily digest")
    [row] = _deliveries(factory)
    assert (row.workspace_id, row.local_date, row.status) == (WS, date(2026, 6, 12), "sent")
    assert row.slack_ts == "1.2"


def test_nothing_posts_before_the_set_time_or_for_a_disabled_workspace(factory) -> None:
    with factory() as session:
        session.add(
            SlackDigestSetting(
                workspace_id=WS2, enabled=False, channel="#b", local_time="00:00", timezone="UTC"
            )
        )
        session.commit()
    slack = Slack()

    assert run_digest_tick(factory, slack.notifier(), now=NOW - timedelta(hours=2)) == {}
    assert slack.posts == []
    assert _deliveries(factory) == []


def test_the_next_local_day_posts_again(factory) -> None:
    slack = Slack()
    run_digest_tick(factory, slack.notifier(), now=NOW)
    run_digest_tick(factory, slack.notifier(), now=NOW + timedelta(days=1))

    assert len(slack.posts) == 2
    assert sorted(r.local_date for r in _deliveries(factory)) == [
        date(2026, 6, 12),
        date(2026, 6, 13),
    ]


def test_a_day_another_process_is_posting_is_left_alone(factory) -> None:
    # The other process claimed the day and has not finished: posting now could post twice.
    with factory() as session:
        session.add(
            SlackDigestDelivery(workspace_id=WS, local_date=date(2026, 6, 12), status="sending")
        )
        session.commit()
    slack = Slack()

    assert run_digest_tick(factory, slack.notifier(), now=NOW) == {}
    assert slack.posts == []


def test_a_slack_failure_is_retried_then_recorded_and_tried_again_on_a_later_tick(factory) -> None:
    unavailable = httpx.Response(503)
    slack = Slack(unavailable, unavailable, unavailable)

    # SlackNotifier retries a 5xx twice (max_retries=2), then gives up.
    assert run_digest_tick(factory, slack.notifier(), now=NOW) == {str(WS): "failed"}
    assert len(slack.posts) == 3
    [row] = _deliveries(factory)
    assert (row.status, row.attempts, row.last_error) == ("failed", 1, "http 503")

    assert run_digest_tick(factory, slack.notifier(), now=NOW + timedelta(minutes=5)) == {
        str(WS): "sent"
    }
    assert len(slack.posts) == 4
    [row] = _deliveries(factory)
    assert (row.status, row.attempts, row.last_error) == ("sent", 2, None)

    run_digest_tick(factory, slack.notifier(), now=NOW + timedelta(minutes=10))
    assert len(slack.posts) == 4


def test_a_refusal_from_slack_is_recorded_as_a_failure(factory) -> None:
    slack = Slack(httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))

    assert run_digest_tick(factory, slack.notifier(), now=NOW) == {str(WS): "failed"}
    [row] = _deliveries(factory)
    assert (row.status, row.last_error) == ("failed", "channel_not_found")


def test_a_digest_that_cannot_be_built_is_recorded_and_retried(factory, monkeypatch) -> None:
    import scf_worker.tasks.slack_digest as task

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(task, "collect_snapshot", broken)
    slack = Slack()

    assert run_digest_tick(factory, slack.notifier(), now=NOW) == {str(WS): "failed"}
    assert slack.posts == []
    [row] = _deliveries(factory)
    assert row.status == "failed" and "database went away" in (row.last_error or "")


def test_two_processes_claiming_the_same_day_at_once_post_it_once(pg_engine) -> None:
    """On Postgres, the unique (workspace, day) key decides a real race."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from scf_worker.tasks.slack_digest import _claim

    Base.metadata.create_all(pg_engine)
    try:
        sf: sessionmaker[Session] = sessionmaker(bind=pg_engine, expire_on_commit=False)
        with sf() as session:
            session.add(Workspace(id=WS, name="A", slug="a-395-race"))
            session.commit()
        barrier = Barrier(4)

        def claim() -> bool:
            barrier.wait()
            with sf() as session:
                return _claim(session, WS, date(2026, 6, 12))

        with ThreadPoolExecutor(4) as pool:
            won = list(pool.map(lambda _: claim(), range(4)))
        assert won.count(True) == 1
    finally:
        Base.metadata.drop_all(pg_engine)
