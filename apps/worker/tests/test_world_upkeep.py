"""Asking a model what documents' words mean, in the background (#762)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.world_service import make_world_service
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, TokenUsage
from scf_db.models import CostEvent, Workspace
from scf_db.models.cost import ModelPrice
from scf_db.models.world import WorldFact, WorldJob, WorldPhraseLink, WorldProposal
from scf_worker.world_upkeep import run_job, sweep_jobs
from scf_world import RelationKind
from scf_world.jobs import set_upkeep_limit

WS = uuid.UUID("00000000-0000-0000-0000-000000007621")
#: After every change below, which the ledger stamps with the real time.
LATER = datetime(2100, 1, 1, 9, tzinfo=UTC)


class ScriptedClient:
    """A canned model (ADR-0007 allows it only in tests); it answers ``based_in``."""

    def __init__(self, factory: sessionmaker[Session], *replies: str | Exception) -> None:
        self._factory = factory
        self._replies = list(replies)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        reply = self._replies.pop(0) if self._replies else _matches("based_in")
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(
            content=reply, usage=TokenUsage(input_tokens=3_000, output_tokens=1_000)
        )

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        yield ModelStreamEvent(type="text", text=self.complete(request).content)


def _matches(*targets: str | None) -> str:
    return json.dumps(
        {"answers": [{"n": n, "target": key, "why": "Same."} for n, key in enumerate(targets, 1)]}
    )


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws"))
        s.commit()
        make_world_service(s).create_relation(
            WS,
            key="based_in",
            label="based in",
            kind=RelationKind.STATE,
            range_class="value",
            functional=True,
        )
        s.commit()
    return sf


def _limit(factory: sessionmaker[Session], calls: int) -> None:
    with factory() as s:
        set_upkeep_limit(s.get_one(Workspace, WS), calls)
        s.commit()


def _read(factory: sessionmaker[Session], *phrases: str) -> None:
    quotes = [f"Acme {phrase} Berlin" for phrase in phrases]
    reply = json.dumps(
        {
            "statements": [
                {
                    "quote": quote,
                    "subject": "Acme",
                    "phrase": phrase,
                    "value": "Berlin",
                    "object_kind": "value",
                }
                for quote, phrase in zip(quotes, phrases, strict=True)
            ]
        }
    )
    with factory() as s:
        make_world_service(s, model_client=ScriptedClient(factory, reply)).ingest(
            WS, source_ref="a.md", title="a.md", text=". ".join(quotes), actor="u"
        )
        s.commit()


def _run(
    factory: sessionmaker[Session],
    client: ScriptedClient | None,
    at: datetime = LATER,
) -> dict[str, str]:
    """One sweep, then every job it started."""
    started: list[str] = []
    sweep_jobs(factory, started.append, model_configured=client is not None, now=at)
    with factory() as s:
        kinds = {str(job.id): job.kind for job in s.scalars(select(WorldJob))}
    reader = (client, "cheap-model", "anthropic") if client else None
    return {
        kinds[job_id]: run_job(factory, uuid.UUID(job_id), reader, clock=lambda: at)
        for job_id in started
    }


def _job(factory: sessionmaker[Session], kind: str = "link") -> WorldJob:
    with factory() as s:
        return s.scalars(select(WorldJob).where(WorldJob.kind == kind)).one()


@pytest.mark.parametrize("limit", [None, 0])
def test_no_model_is_asked_until_an_admin_sets_a_limit(
    factory: sessionmaker[Session], limit: int | None
) -> None:
    if limit is not None:
        _limit(factory, limit)
    _read(factory, "sits in")
    client = ScriptedClient(factory)
    assert _run(factory, client) == {"refresh": "done"}
    assert client.requests == []


def test_words_are_asked_about_once_and_become_suggestions(
    factory: sessionmaker[Session],
) -> None:
    _limit(factory, 50)
    _read(factory, "sits in", "dreams of")
    client = ScriptedClient(factory, _matches(None, "based_in"))
    assert _run(factory, client) == {"refresh": "done", "link": "done"}

    [request] = client.requests
    assert (request.tools, request.model, request.temperature) == ([], "cheap-model", 0.0)
    with factory() as s:
        [proposal] = s.scalars(select(WorldProposal)).all()
        assert (proposal.kind, proposal.status, proposal.proposer) == (
            "link",
            "proposed",
            "scf:link",
        )
        assert s.scalars(select(WorldPhraseLink)).all() == [], "a model's answer links nothing"
        assert {f.phrase for f in s.scalars(select(WorldFact)) if f.value == "Berlin"} == {
            "sits in",
            "dreams of",
        }

    # Another document that says it the same way costs no call.
    _read(factory, "sits in", "dreams of")
    later = LATER + timedelta(days=1)
    with factory() as s:
        s.execute(update(WorldJob).values(dirty_at=later))
        s.commit()
    assert _run(factory, client, later) == {"refresh": "done", "link": "done"}
    assert len(client.requests) == 1


def test_a_run_stops_at_the_daily_limit_and_goes_on_the_next_day(
    factory: sessionmaker[Session],
) -> None:
    _limit(factory, 1)
    _read(factory, *(f"sits {n} in" for n in range(40)))
    client = ScriptedClient(factory)
    assert _run(factory, client)["link"] == "waiting"
    assert len(client.requests) == 1
    assert "link" not in _run(factory, client, LATER + timedelta(hours=5))
    assert _run(factory, client, LATER + timedelta(days=1))["link"] == "done"
    assert len(client.requests) == 2


@pytest.mark.parametrize("reply", ["no idea", RuntimeError("down, key sk-ant-" + "a" * 40)])
def test_a_failed_call_is_tried_again_and_links_nothing(
    factory: sessionmaker[Session], reply: str | Exception
) -> None:
    _limit(factory, 50)
    _read(factory, "sits in")
    client = ScriptedClient(factory, reply)
    assert _run(factory, client)["link"] == "failed"
    job = _job(factory)
    assert job.error and "sk-ant" not in job.error
    assert "link" not in _run(factory, client)
    assert _run(factory, client, LATER + timedelta(minutes=2))["link"] == "done"
    assert (_job(factory).error, len(client.requests)) == (None, 2)


def test_a_job_records_its_model_tokens_and_cost(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add(
            ModelPrice(
                provider="anthropic",
                model="cheap-model",
                prompt_usd_per_1k=Decimal("0.0001"),
                completion_usd_per_1k=Decimal("0.0005"),
                effective_from=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )
        s.commit()
    _limit(factory, 50)
    _read(factory, "sits in")
    _run(factory, ScriptedClient(factory))
    job = _job(factory)
    assert (job.input_tokens, job.output_tokens, job.cost_usd) == (3_000, 1_000, Decimal("0.0008"))
    with factory() as s:
        [event] = s.scalars(select(CostEvent)).all()
        assert (event.phase, event.cost_usd) == ("world_link", Decimal("0.0008"))


def test_a_job_two_workers_were_given_runs_once(factory: sessionmaker[Session]) -> None:
    _limit(factory, 50)
    _read(factory, "sits in")
    client = ScriptedClient(factory)
    job = _job(factory)

    class Twice(ScriptedClient):
        def complete(self, request: ModelRequest) -> ModelResponse:
            again = run_job(factory, job.id, (client, "m", "anthropic"), clock=lambda: LATER)
            assert again == "not_due"
            return super().complete(request)

    first = Twice(factory)
    assert run_job(factory, job.id, (first, "m", "anthropic"), clock=lambda: LATER) == "done"
    assert (len(first.requests), client.requests) == (1, [])
