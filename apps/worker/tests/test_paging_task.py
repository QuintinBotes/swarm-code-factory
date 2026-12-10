"""``paging.deliver``: what is urgent goes out through Slack (#625, criterion 2)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.exception_reasons import ExceptionReason
from scf_db.base import Base
from scf_db.models import Page, PagingSetting, Workspace
from scf_db.paging import raise_page
from scf_integrations import SlackNotifier
from scf_worker.beat import BEAT_SCHEDULE
from scf_worker.celery_app import celery_app
from scf_worker.tasks.paging import MAX_ATTEMPTS, PAGING_TASK, run_paging_tick

WS = uuid.UUID("00000000-0000-0000-0000-0000000625b1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000625b2")
URGENT = [r for r in ExceptionReason if r.pages]


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="Acme <a>", slug="a"), Workspace(id=WS2, name="B", slug="b")]
        )
        session.add(PagingSetting(workspace_id=WS, enabled=True, channel="#oncall"))
        session.commit()
    yield sf
    engine.dispose()


class FakePager:
    """A Slack Web API double: answers each post from a script, then with success."""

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
            max_retries=0,
            sleep=lambda _: None,
        )


def _raise(
    factory: sessionmaker[Session],
    reason: ExceptionReason = ExceptionReason.KILL_SWITCH,
    key: str = "k",
    workspace_id: uuid.UUID = WS,
) -> None:
    with factory() as session:
        raise_page(session, workspace_id, reason, key=key, link="/inbox")
        session.commit()


def _now() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=1)


def _pages(factory: sessionmaker[Session]) -> list[Page]:
    with factory() as session:
        return list(session.scalars(select(Page)))


def test_the_beat_delivers_pages_every_minute() -> None:
    assert BEAT_SCHEDULE["paging-deliver"] == {"task": PAGING_TASK, "schedule": 60.0}
    assert PAGING_TASK in celery_app.tasks


@pytest.mark.parametrize("reason", URGENT)
def test_each_urgent_reason_is_paged_once(
    factory: sessionmaker[Session], reason: ExceptionReason
) -> None:
    pager = FakePager()
    _raise(factory, reason)
    _raise(factory, reason)  # the same thing again

    assert list(run_paging_tick(factory, pager.notifier(), now=_now()).values()) == ["sent"]
    assert run_paging_tick(factory, pager.notifier(), now=_now() + timedelta(days=1)) == {}

    [post] = pager.posts
    assert post["channel"] == "#oncall"
    assert f"*{reason.value.replace('_', ' ')}*, in Acme &lt;a&gt; since " in post["text"]
    assert [p.sent_at is not None for p in _pages(factory)] == [True]


@pytest.mark.parametrize("reason", [r for r in ExceptionReason if not r.pages])
def test_anything_else_cannot_be_paged(
    factory: sessionmaker[Session], reason: ExceptionReason
) -> None:
    with pytest.raises(ValueError, match="waits in the inbox"):
        _raise(factory, reason)
    assert _pages(factory) == []


def test_nothing_is_sent_for_a_workspace_that_did_not_turn_paging_on(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        session.add(PagingSetting(workspace_id=WS2, enabled=False, channel="#b"))
        session.commit()
    _raise(factory, workspace_id=WS2)
    other = uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=other, name="C", slug="c"))
        session.commit()
    _raise(factory, workspace_id=other)
    pager = FakePager()

    run_paging_tick(factory, pager.notifier(), now=_now())
    with factory() as session:  # turning it on later sends no old page
        setting = session.scalars(select(PagingSetting).filter_by(workspace_id=WS2)).one()
        setting.enabled = True
        session.commit()
    run_paging_tick(factory, pager.notifier(), now=_now() + timedelta(hours=2))

    assert pager.posts == []
    assert {p.last_error for p in _pages(factory)} == {"paging was not turned on"}


def test_a_page_slack_refused_is_tried_again(factory: sessionmaker[Session]) -> None:
    pager = FakePager(
        httpx.Response(200, json={"ok": False, "error": "channel_not_found"}),
        httpx.Response(200, text="not json"),
    )
    _raise(factory)
    now = _now()

    assert list(run_paging_tick(factory, pager.notifier(), now=now).values()) == [
        "channel_not_found"
    ]
    # Not at once, and a worker that died while sending is retried the same way.
    assert run_paging_tick(factory, pager.notifier(), now=now + timedelta(minutes=1)) == {}
    [failed] = run_paging_tick(factory, pager.notifier(), now=now + timedelta(minutes=6)).values()
    assert failed != "sent"
    assert list(
        run_paging_tick(factory, pager.notifier(), now=now + timedelta(minutes=12)).values()
    ) == ["sent"]
    assert len(pager.posts) == 3


def test_a_page_is_given_up_on_after_its_tries(factory: sessionmaker[Session]) -> None:
    refused = httpx.Response(200, json={"ok": False, "error": "not_authed"})
    pager = FakePager(*[refused] * (MAX_ATTEMPTS + 5))
    _raise(factory)
    now = _now()

    for hour in range(MAX_ATTEMPTS + 5):
        run_paging_tick(factory, pager.notifier(), now=now + timedelta(hours=hour))

    assert len(pager.posts) == MAX_ATTEMPTS
    [page] = _pages(factory)
    assert (page.next_at, page.sent_at, page.last_error) == (None, None, "not_authed")
