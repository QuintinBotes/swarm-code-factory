"""Keep the world model up to date after it changes, in the background (#762).

The world sweep starts each job that is due, at most once a minute: ``refresh`` rebuilds
what follows from the facts, without a model (#768); ``link`` asks a model what the words
that have no link mean; ``fact_check`` asks it whether the quotes of doubtful facts support
them. What the model answers is only ever a suggestion (ADR-0005), it gets no tools
(ADR-0014), and no call is made inside a database transaction. The jobs that ask a model
are off until an admin sets a daily limit of calls.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING

from scf_api.services.world_service import make_world_service
from scf_contracts import ModelRequest, ModelResponse
from scf_db.models.world import WorldJob
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger
from scf_worker.celery_app import celery_app
from scf_worker.world_reading import MAX_TOKENS, TIME_LIMIT, Reader, default_reader, utc_now
from scf_world.checking import (
    FACTS_PER_CALL,
    build_check_request,
    doubtful_facts,
    parse_check_reply,
    record_verdicts,
)
from scf_world.jobs import (
    JobClaim,
    claim_job,
    due_jobs,
    fail_job,
    finish_job,
    pause_job,
    reserve_call,
    update_job,
)
from scf_world.linking import suggest_links, suggest_vocabulary, words_to_ask
from scf_world.links import WORDS_PER_CALL, build_link_request, parse_link_reply

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

RUN_JOB_TASK = "scf.world.run_job"
#: How many jobs one sweep starts.
MAX_JOBS = 10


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
            _ASKING[claim.kind](factory, claim, ask, reader[1], clock)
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
        world = make_world_service(session, clock=clock)
        world.refresh(claim.workspace_id)
        suggest_vocabulary(world, claim.workspace_id)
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


#: The jobs that ask a model, by kind.
_ASKING = {"link": _link, "fact_check": _fact_check}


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
    from scf_worker.tasks.pm_dispatch import _session_factory

    return run_job(_session_factory(), uuid.UUID(job_id), default_reader())


celery_app.task(name=RUN_JOB_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)(
    _run_job_task
)
