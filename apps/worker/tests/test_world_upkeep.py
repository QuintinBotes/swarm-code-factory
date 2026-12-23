"""Asking a model what documents' words mean, in the background (#762)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.world_service import make_world_service
from scf_contracts import EmbeddingClient, ModelRequest, ModelResponse, ModelStreamEvent, TokenUsage
from scf_db.models import CostEvent, Workspace
from scf_db.models.cost import ModelPrice
from scf_db.models.world import (
    WorldAutoAccept,
    WorldFact,
    WorldJob,
    WorldOpinion,
    WorldPhraseLink,
    WorldProposal,
)
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_worker.world_upkeep import run_job, sweep_jobs
from scf_world import RelationKind, SourceKind, StatementInput, WorldModelService, auto_accept
from scf_world.documents import RETRY_AFTER
from scf_world.jobs import note_change, set_upkeep_limit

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
    embedder: EmbeddingClient | None = None,
    opinions: bool = False,
) -> dict[str, str]:
    """One sweep, then every job it started; the one for opinions only when asked."""
    if not opinions:
        with factory() as s:
            s.execute(update(WorldJob).where(WorldJob.kind == "opinion").values(dirty_at=None))
            s.commit()
    started: list[str] = []
    sweep_jobs(factory, started.append, model_configured=client is not None, now=at)
    with factory() as s:
        kinds = {str(job.id): job.kind for job in s.scalars(select(WorldJob))}
    reader = (client, "cheap-model", "anthropic") if client else None
    return {
        kinds[job_id]: run_job(
            factory, uuid.UUID(job_id), reader, embedder=embedder, clock=lambda: at
        )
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
    assert _run(factory, client) == {
        "refresh": "done",
        "link": "done",
        "fact_check": "done",
        "duplicates": "done",
    }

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
    assert _run(factory, client, later) == {
        "refresh": "done",
        "link": "done",
        "fact_check": "done",
        "duplicates": "done",
    }
    assert len(client.requests) == 1


def _doubt(factory: sessionmaker[Session], *values: str) -> None:
    """Facts recorded with little confidence, each with a quote."""
    with factory() as s:
        world = make_world_service(s)
        for value in values:
            fact = world.assert_input(
                WS,
                StatementInput(phrase="likes", subject_name="Acme", value=value, confidence=0.4),
                source_kind=SourceKind.PERSON,
                actor="u",
            ).fact
            world.repository.insert_evidence(
                WS,
                fact_id=fact.id,
                source_ref="a.md",
                chunk_index=0,
                quote=f"Acme may like {value}",
                start_offset=0,
                end_offset=9,
                doc_time=None,
                now=fact.recorded_at,
            )
        s.commit()


def test_doubtful_facts_are_read_again_once_and_only_suggested_to_withdraw(
    factory: sessionmaker[Session],
) -> None:
    _doubt(factory, *(f"v{n}" for n in range(12)))
    client = ScriptedClient(factory, _verdicts(10, wrong=3), _verdicts(2))
    assert "fact_check" not in _run(factory, client), "off until an admin sets a limit"
    _limit(factory, 50)
    with factory() as s:  # words are the other job's
        s.execute(update(WorldJob).where(WorldJob.kind == "link").values(dirty_at=None))
        s.commit()
    assert _run(factory, client) == {"fact_check": "done", "duplicates": "done"}
    assert [len(request.tools) for request in client.requests] == [0, 0]
    with factory() as s:
        [proposal] = s.scalars(select(WorldProposal)).all()
        assert (proposal.kind, proposal.proposer) == ("withdraw", "scf:fact_check")
        wrong = s.get_one(WorldFact, proposal.fact_id)
        assert wrong.invalidated_at is None, "it changes nothing itself"
        s.execute(update(WorldJob).values(dirty_at=LATER))
        s.commit()
    _run(factory, client, LATER + timedelta(days=1))
    assert len([r for r in client.requests if "check facts" in (r.system or "")]) == 2


def _verdicts(facts: int, *, wrong: int | None = None) -> str:
    return json.dumps(
        {
            "answers": [
                {"n": n, "supported": n != wrong, "why": "It says may."}
                for n in range(1, facts + 1)
            ]
        }
    )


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


# --- which things are one (#765) ----------------------------------------- #


def _things(factory: sessionmaker[Session], **facts: str) -> None:
    """Things with a fact each, and only the job that compares them due."""
    with factory() as s:
        world = make_world_service(s)
        for name, value in facts.items():
            world.assert_input(
                WS,
                StatementInput(phrase="is in", subject_name=name.replace("_", " "), value=value),
                source_kind=SourceKind.PERSON,
                actor="u",
            )
        s.commit()
        s.execute(update(WorldJob).where(WorldJob.kind != "duplicates").values(dirty_at=None))
        s.commit()


def _same(*verdicts: str) -> str:
    return json.dumps(
        {
            "answers": [
                {"n": n, "verdict": verdict, "why": "The same place."}
                for n, verdict in enumerate(verdicts, 1)
            ]
        }
    )


def _merges(factory: sessionmaker[Session]) -> list[WorldProposal]:
    with factory() as s:
        return list(s.scalars(select(WorldProposal).where(WorldProposal.kind == "merge")))


def test_pairs_are_asked_about_once_and_same_or_unsure_is_suggested(
    factory: sessionmaker[Session],
) -> None:
    _limit(factory, 50)
    _things(factory, Northwind_Health="Oslo", NH="Oslo", Globex_Lab="Rome", GL="Rome")
    client = ScriptedClient(factory, _same("same", "different"))
    embedder = DeterministicEmbeddingClient(1536)
    assert _run(factory, client, embedder=embedder) == {"duplicates": "done"}
    [request] = client.requests
    assert request.tools == []
    [proposal] = _merges(factory)
    assert (proposal.status, proposal.proposer, proposal.rationale) == (
        "proposed",
        "scf:duplicates",
        "The same place.",
    )
    assert proposal.payload["embedded"] is True

    # The other two of another kind of place: nothing new about the first pairs.
    later = LATER + timedelta(days=1)
    _things(factory, Canteen="the cellar")
    with factory() as s:
        s.execute(update(WorldJob).where(WorldJob.kind == "duplicates").values(dirty_at=later))
        s.commit()
    assert _run(factory, client, later, embedder) == {"duplicates": "done"}
    assert len(client.requests) == 1


class _Broken(DeterministicEmbeddingClient):
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("down")


@pytest.mark.parametrize("embedder", [None, _Broken()])
def test_without_an_embedder_or_an_answer_names_alone_count_and_it_says_so(
    factory: sessionmaker[Session], embedder: EmbeddingClient | None
) -> None:
    _limit(factory, 50)
    _things(factory, Northwind_Health="Oslo", NH="Oslo", Northwind_Clinic="Oslo")
    client = ScriptedClient(factory, RuntimeError("down"), _same("same"))
    assert _run(factory, client, embedder=embedder) == {"duplicates": "failed"}
    [proposal] = _merges(factory)
    assert (proposal.payload["verdict"], proposal.payload["embedded"]) == ("unchecked", False)
    assert "No model checked this" in proposal.rationale
    # Tried again, it has nothing more to ask.
    assert _run(factory, client, LATER + timedelta(minutes=2), embedder) == {"duplicates": "done"}
    assert (len(client.requests), len(_merges(factory))) == (1, 1)


# --- a second opinion (#766) ----------------------------------------------- #


def _suggest(factory: sessionmaker[Session], *values: str) -> None:
    """Suggestions, and only the job that asks for opinions on them due."""
    with factory() as s:
        world = make_world_service(s)
        for value in values:
            world.create_proposal(
                WS,
                StatementInput(phrase="is in", subject_name="Acme", value=value),
                proposer_kind=SourceKind.AGENT,
                proposer="agent",
            )
        s.commit()
        s.execute(update(WorldJob).where(WorldJob.kind != "opinion").values(dirty_at=None))
        s.commit()


def _opinions(factory: sessionmaker[Session]) -> list[str]:
    with factory() as s:
        [*rows] = s.scalars(select(WorldOpinion).order_by(WorldOpinion.reason))
        assert s.scalars(select(WorldFact)).all() == [], "it accepts nothing"
        assert {p.status for p in s.scalars(select(WorldProposal))} == {"proposed"}
        return [row.verdict for row in rows]


def _thinks(verdict: str, reason: str) -> str:
    return json.dumps({"verdict": verdict, "confidence": 0.9, "reason": reason})


def test_each_suggestion_gets_an_opinion_in_a_call_of_its_own(
    factory: sessionmaker[Session],
) -> None:
    _suggest(factory, "Berlin", "Oslo", "Rome")
    client = ScriptedClient(factory, _thinks("accept", "a"), _thinks("reject", "b"), "no idea")
    assert _run(factory, client, opinions=True) == {}, "off until an admin sets a limit"
    _limit(factory, 50)
    assert _run(factory, client, opinions=True) == {"opinion": "done"}
    shown = [str(request.messages[0].content) for request in client.requests]
    assert [sum(v in s for v in ("Berlin", "Oslo", "Rome")) for s in shown] == [1, 1, 1]
    assert [request.tools for request in client.requests] == [[], [], []]
    assert _opinions(factory) == ["none", "accept", "reject"]
    _run(factory, client, LATER + timedelta(days=1), opinions=True)
    assert len(client.requests) == 3


def test_an_easy_suggestion_is_accepted_once_an_admin_switched_that_on(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#767: and one that a person checks is not."""
    checked: set[uuid.UUID] = set()
    monkeypatch.setattr(auto_accept, "is_sampled", lambda proposal_id: proposal_id in checked)
    with factory() as s:
        s.add(WorldAutoAccept(workspace_id=WS, kind="fact", enabled=True, set_by="u", set_at=LATER))
        for _ in range(73):
            row = WorldProposal(
                workspace_id=WS,
                kind="fact",
                status="accepted",
                proposer_kind="agent",
                proposer="agent",
                gate={"decision": "auto"},
                decided_by="u",
                decided_at=LATER,
            )
            s.add(row)
            s.flush()
            s.add(WorldOpinion(workspace_id=WS, proposal_id=row.id, verdict="accept", model="m"))
        s.commit()
    _limit(factory, 50)
    _suggest(factory, "Berlin", "Oslo", "Rome")
    waiting = select(WorldProposal).where(WorldProposal.status == "proposed")
    with factory() as s:
        checked |= {p.id for p in s.scalars(waiting) if "Rome" in str(p.payload)}
    client = ScriptedClient(factory, *[_thinks("accept", "a")] * 3)
    assert _run(factory, client, opinions=True) == {"opinion": "done"}
    with factory() as s:
        assert {p.id for p in s.scalars(waiting)} == checked
        assert {f.value for f in s.scalars(select(WorldFact))} >= {"Berlin", "Oslo"}
        assert "Rome" not in {f.value for f in s.scalars(select(WorldFact))}


def test_a_suggestion_without_words_does_not_hold_up_the_others(
    factory: sessionmaker[Session],
) -> None:
    """Whoever suggests something writes the reason, also "[removed]"."""
    _limit(factory, 50)
    _suggest(factory, "Berlin", "Oslo", "Rome")
    with factory() as s:
        for row in s.scalars(select(WorldProposal)):
            value = row.payload["statement"]["value"]
            if value == "Berlin":
                row.rationale = "[removed]"
            if value == "Oslo":
                row.payload = {}
        s.commit()
    client = ScriptedClient(factory, *[_thinks("accept", value) for value in "ab"])
    assert _run(factory, client, opinions=True) == {"opinion": "done"}
    assert len(client.requests) == 2, "there is nothing to ask about the one without words"
    assert _opinions(factory) == ["none", "accept", "accept"]


def test_a_model_that_keeps_failing_leaves_no_opinion(factory: sessionmaker[Session]) -> None:
    _limit(factory, 50)
    _suggest(factory, "Berlin")
    client = ScriptedClient(factory, *[RuntimeError("down")] * (len(RETRY_AFTER) + 1))
    at = LATER
    for _ in RETRY_AFTER:
        assert _run(factory, client, at, opinions=True) == {"opinion": "failed"}
        assert _opinions(factory) == []
        at += timedelta(days=1)
    ticks = count()
    clock = lambda: at + timedelta(seconds=next(ticks))  # noqa: E731
    job = _job(factory, "opinion")
    assert run_job(factory, job.id, (client, "m", "anthropic"), clock=clock) == "failed"
    assert _opinions(factory) == ["none"]
    job = _job(factory, "opinion")
    assert job.dirty_at and job.ran_at and job.dirty_at > job.ran_at, "the others get their turn"
    with factory() as s:
        world = make_world_service(s)
        [proposal] = world.list_proposals(WS)
        assert world.decide_proposal(WS, proposal.id, decider="user:a", accept=True).fact


def test_a_refresh_lets_others_write_before_it_works_out_the_rules(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[bool] = []
    derive = WorldModelService.derive

    def noted(self: WorldModelService, *args: Any, **more: Any) -> Any:
        waited.append(self.session.in_transaction())
        return derive(self, *args, **more)

    monkeypatch.setattr(WorldModelService, "derive", noted)
    with factory() as s:
        note_change(s, WS)
        s.commit()
    _run(factory, None)
    assert waited == [False], "what the links and ends changed is committed"
