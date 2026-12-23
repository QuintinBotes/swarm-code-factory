"""Keep the world model up to date after it changes, in the background (#762).

The world sweep starts each job that is due, at most once a minute: ``refresh`` rebuilds
what follows from the facts, without a model (#768); ``link`` asks a model what the words
that have no link mean; ``fact_check`` asks it whether the quotes of doubtful facts support
them; ``duplicates`` asks it which things are one (#765); ``opinion`` asks it what a person
should do with each suggestion (#766), and accepts the easy ones only where an admin switched
that on (#767). Otherwise what the model answers is only ever a suggestion (ADR-0005). It gets
no tools (ADR-0014), and no call is made inside a database transaction. The jobs that ask a
model are off until an admin sets a daily limit of calls.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING

from scf_api.services.world_service import make_world_service
from scf_contracts import EmbeddingClient, ModelRequest, ModelResponse
from scf_db.models.world import WorldJob
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger
from scf_worker.celery_app import celery_app
from scf_worker.world_reading import MAX_TOKENS, TIME_LIMIT, Reader, default_reader, utc_now
from scf_world.auto_accept import accept_if_easy
from scf_world.checking import (
    FACTS_PER_CALL,
    build_check_request,
    doubtful_facts,
    parse_check_reply,
    record_verdicts,
)
from scf_world.documents import RETRY_AFTER
from scf_world.duplicates import (
    PAIRS_PER_CALL,
    Answer,
    Thing,
    build_pair_request,
    changed_things,
    mark_compared,
    pairs_to_ask,
    parse_pair_reply,
    past_decisions,
    record_answers,
    save_vectors,
)
from scf_world.jobs import (
    JobClaim,
    claim_job,
    due_jobs,
    fail_job,
    finish_job,
    mark_due,
    pause_job,
    reserve_call,
    update_job,
)
from scf_world.linking import suggest_links, suggest_vocabulary, words_to_ask
from scf_world.links import WORDS_PER_CALL, build_link_request, parse_link_reply
from scf_world.opinions import (
    NO_OPINION,
    build_opinion_request,
    next_question,
    parse_opinion,
    record_opinion,
)
from scf_world.service import REFRESH_ACTOR
from scf_world.table_links import suggest_table_links

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

RUN_JOB_TASK = "scf.world.run_job"
#: How many jobs one sweep starts.
MAX_JOBS = 10
#: How many things are embedded and compared at a time.
_THINGS_AT_ONCE = 50


class _NoLongerHeldError(Exception):
    """Another worker has the job now."""


class _LimitReachedError(Exception):
    """Today's model calls are used up."""


def sweep_jobs(
    factory: sessionmaker[Session],
    start: Callable[[str], object],
    *,
    model_configured: bool,
    now: datetime,
) -> list[str]:
    """``start`` the jobs that are due; the ids started."""
    with factory() as session:
        due = due_jobs(session, now=now, model_configured=model_configured, limit=MAX_JOBS)
    for job_id in due:
        start(str(job_id))
    return [str(job_id) for job_id in due]


def run_job(
    factory: sessionmaker[Session],
    job_id: uuid.UUID,
    reader: Reader | None,
    *,
    embedder: EmbeddingClient | None = None,
    meter: UsageMeter | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> str:
    """Run one job: ``not_due``, ``done``, ``waiting``, ``failed`` or ``dropped``."""
    with factory() as session:
        claim = claim_job(session, job_id, now=clock())
        session.commit()
    if claim is None:
        return "not_due"
    outcome = "done"
    try:
        if claim.kind == "refresh":
            _refresh(factory, claim, clock)
        else:
            if reader is None:
                raise RuntimeError("no model is configured")
            ask = _metered(factory, claim, reader, meter, clock)
            asking: dict[str, Callable[..., None]] = {
                "link": _link,
                "fact_check": _fact_check,
                "duplicates": partial(_duplicates, embedder=embedder),
                "opinion": _opinion,
            }
            asking[claim.kind](factory, claim, ask, reader[1], clock)
    except _NoLongerHeldError:
        return "dropped"
    except _LimitReachedError:
        outcome = "waiting"
    except Exception as exc:  # the soft time limit too
        logger.warning("world job %s of %s failed", claim.kind, claim.workspace_id, exc_info=True)
        with factory() as session:
            fail_job(session, claim, f"{type(exc).__name__}: {exc}", now=clock())
            session.commit()
        return "failed"
    # In a transaction of its own: a job's row is never locked while the ledger changes,
    # as every change to the ledger ends by marking the rows.
    with factory() as session:
        held = (
            finish_job(session, claim)
            if outcome == "done"
            else pause_job(session, claim, now=clock())
        )
        session.commit()
    return outcome if held else "dropped"


def _refresh(
    factory: sessionmaker[Session], claim: JobClaim, clock: Callable[[], datetime]
) -> None:
    with factory() as session:
        make_world_service(session, clock=clock).settle(claim.workspace_id)
        session.commit()  # working out the rules can take long, and nobody waits for that
    with factory() as session:
        world = make_world_service(session, clock=clock)
        world.derive(claim.workspace_id, actor=REFRESH_ACTOR)
        suggest_vocabulary(world, claim.workspace_id)
        suggest_table_links(world, claim.workspace_id)
        session.commit()


def _link(
    factory: sessionmaker[Session],
    claim: JobClaim,
    complete: Callable[[ModelRequest], ModelResponse],
    model: str,
    clock: Callable[[], datetime],
) -> None:
    """Ask what the words without a link mean, a call for every ``WORDS_PER_CALL``."""
    while True:
        with factory() as session:
            world = make_world_service(session, clock=clock)
            words = words_to_ask(world, claim.workspace_id, limit=WORDS_PER_CALL)
            relations = {r.key: r for r in world.repository.list_relations(claim.workspace_id)}
            classes = {c.key: c for c in world.list_classes(claim.workspace_id)}
        if not words:
            return
        response = complete(build_link_request(words, relations, classes, model=model))
        answers = parse_link_reply(response.content, words, relations, classes)
        with factory() as session:
            suggest_links(make_world_service(session, clock=clock), claim.workspace_id, answers)
            session.commit()


def _fact_check(
    factory: sessionmaker[Session],
    claim: JobClaim,
    complete: Callable[[ModelRequest], ModelResponse],
    model: str,
    clock: Callable[[], datetime],
) -> None:
    """Ask whether the quotes of doubtful facts support them."""
    with factory() as session:
        doubtful = doubtful_facts(make_world_service(session, clock=clock), claim.workspace_id)
    for facts in batched(doubtful, FACTS_PER_CALL):
        verdicts = parse_check_reply(
            complete(build_check_request(facts, model=model)).content, facts
        )
        with factory() as session:
            record_verdicts(make_world_service(session, clock=clock), claim.workspace_id, verdicts)
            session.commit()


def _duplicates(
    factory: sessionmaker[Session],
    claim: JobClaim,
    complete: Callable[[ModelRequest], ModelResponse],
    model: str,
    clock: Callable[[], datetime],
    *,
    embedder: EmbeddingClient | None,
) -> None:
    """Ask which of the things that changed are one with another."""
    workspace_id = claim.workspace_id
    with factory() as session:
        world = make_world_service(session, clock=clock)
        changed = changed_things(world, workspace_id, embedded=embedder is not None)
    for things in batched(changed, _THINGS_AT_ONCE):
        vectors = _embed(embedder, things)
        with factory() as session:
            world = make_world_service(session, clock=clock)
            save_vectors(world, workspace_id, things, vectors)
            pairs = pairs_to_ask(world, workspace_id, things)
            session.commit()
        for asked in batched(pairs, PAIRS_PER_CALL):
            with factory() as session:
                past = past_decisions(make_world_service(session, clock=clock), workspace_id, asked)
            failure: Exception | None = None
            try:
                reply = complete(build_pair_request(asked, past, model=model))
                answers = parse_pair_reply(reply.content, asked)
            except (_NoLongerHeldError, _LimitReachedError):
                raise
            except Exception as exc:  # those with one name are offered all the same
                failure = exc
                answers = [Answer(pair, "unchecked") for pair in asked if pair.found_by == "names"]
            with factory() as session:
                record_answers(
                    make_world_service(session, clock=clock),
                    workspace_id,
                    answers,
                    embedded=vectors is not None,
                )
                session.commit()
            if failure is not None:
                raise failure
        with factory() as session:
            mark_compared(make_world_service(session, clock=clock), workspace_id, things)
            session.commit()


def _opinion(
    factory: sessionmaker[Session],
    claim: JobClaim,
    complete: Callable[[ModelRequest], ModelResponse],
    model: str,
    clock: Callable[[], datetime],
) -> None:
    """Ask what a person should do with each suggestion, one at a time and unseen by them."""
    while True:
        with factory() as session:
            question = next_question(make_world_service(session, clock=clock), claim.workspace_id)
        if question is None:
            return
        opinion, failure = NO_OPINION, None
        try:
            if question.suggestion:
                reply = complete(build_opinion_request(question, model=model))
                opinion = parse_opinion(reply.content)
        except (_NoLongerHeldError, _LimitReachedError):
            raise
        except Exception as exc:
            if claim.attempt <= len(RETRY_AFTER):
                raise
            failure = exc  # so that it doesn't hold up the others
        with factory() as session:
            world = make_world_service(session, clock=clock)
            if record_opinion(world, claim.workspace_id, question, opinion, model=model):
                accept_if_easy(world, claim.workspace_id, question)
            if failure is not None:  # the others are asked about in a run of their own
                mark_due(session, claim.workspace_id, now=clock(), kinds=["opinion"])
            session.commit()
        if failure is not None:
            raise failure


def _embed(embedder: EmbeddingClient | None, things: Sequence[Thing]) -> list[list[float]] | None:
    """What the things are like; ``None``, to go by names only, when that can't be had."""
    if embedder is None:
        return None
    try:
        return embedder.embed([thing.text for thing in things])
    except Exception:
        logger.warning("world duplicates: embedding failed, going by names", exc_info=True)
        return None


def _metered(
    factory: sessionmaker[Session],
    claim: JobClaim,
    reader: Reader,
    meter: UsageMeter | None,
    clock: Callable[[], datetime],
) -> Callable[[ModelRequest], ModelResponse]:
    """The model, each call taken from the daily limit and its cost recorded."""
    client, model, provider = reader
    meter = meter or UsageMeter(ledger=SqlCostLedger(factory), price_book=DbPriceBook(factory))
    phase = f"world_{claim.kind}"
    # Not the attempt: those start again after a run that worked.
    started, calls = int(claim.lease_until.timestamp()), 0

    def complete(request: ModelRequest) -> ModelResponse:
        nonlocal calls
        calls += 1
        with factory() as session:
            allowed = reserve_call(session, claim.workspace_id, now=clock())
            session.commit()
        if not allowed:
            raise _LimitReachedError
        response = client.complete(request.model_copy(update={"max_tokens": MAX_TOKENS}))
        usage = response.usage
        tokens_in = usage.input_tokens if usage else 0
        tokens_out = usage.output_tokens if usage else 0
        cost = meter.record(
            ModelUsage(
                workspace_id=claim.workspace_id,
                request_id=f"{phase}:{claim.job_id}:{started}:{calls}",
                provider=provider,
                model=model,
                prompt_tokens=tokens_in,
                completion_tokens=tokens_out,
                cache_read_tokens=usage.cache_read_tokens if usage else 0,
                cache_write_tokens=usage.cache_write_tokens if usage else 0,
                occurred_at=clock(),
                phase=phase,
            )
        ).cost_usd
        with factory() as session:
            held = update_job(
                session,
                claim,
                input_tokens=WorldJob.input_tokens + tokens_in,
                output_tokens=WorldJob.output_tokens + tokens_out,
                cost_usd=WorldJob.cost_usd + cost,
            )
            session.commit()
        if not held:
            raise _NoLongerHeldError
        return response

    return complete


def _run_job_task(job_id: str) -> str:  # pragma: no cover - prod seam
    from scf_worker.indexer import get_configured_embedder
    from scf_worker.tasks.pm_dispatch import _session_factory

    return run_job(
        _session_factory(),
        uuid.UUID(job_id),
        default_reader(),
        embedder=get_configured_embedder(),
    )


celery_app.task(name=RUN_JOB_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)(
    _run_job_task
)
