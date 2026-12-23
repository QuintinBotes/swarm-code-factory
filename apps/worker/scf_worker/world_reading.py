"""Read the documents of switched-on knowledge sources for facts, in the background (#760).

Once a minute the sweep queues what each source's last sync brought in and starts the
next readings. It looks at the sources themselves rather than being called by a sync,
so every kind of sync is covered and none waits for a reading.

A document is untrusted (ADR-0014): the model gets no tools, and its reply can only
become facts and thrown-out items. A reading never changes a fact that is already
recorded, and withdraws one only when its words are in no document any more (#761).

A document of more than one page handed to ``POST /world/ingest`` is read here too (#932),
and stored as the request stores a short one.

The sweep also follows what the syncs found gone: a document that its source no longer
has takes its facts with it, and brings them back when it returns.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update

from scf_agent.providers import ModelClientConfig, build_model_client
from scf_agent.providers.router import ModelRouter
from scf_api.observability.redaction import redact_text
from scf_api.services.world_service import make_world_service, removal_key
from scf_contracts import ModelClient, ModelRequest, ModelResponse
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import KnowledgeSource
from scf_db.models.world import SYNC_ACTOR, WorldDocument
from scf_knowledge import KnowledgeService
from scf_knowledge.allowance import scan_pages, scans_used
from scf_knowledge.sync import embed_backlog, refresh_counts, scans_too_many
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger
from scf_reader.client import (
    FileRefusedError,
    FileWaitsError,
    ReaderLostError,
    ReaderUnavailableError,
    ask_reader,
)
from scf_reader.kinds import RECORDING_SECONDS
from scf_worker.beat import WORLD_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.indexer import build_knowledge_service
from scf_world.added import index_added, pending_added
from scf_world.documents import (
    LEASE,
    RETRY_AFTER,
    Claim,
    _due,
    claim_document,
    document_date_columns,
    due_documents,
    fail_document,
    prune_versions,
    queue_documents,
    sources_read,
    update_claimed,
    used_today,
    versions_kept,
)
from scf_world.reading import find_document_date, given_document_date, read_pages, split_pages
from scf_world.uploads import (
    forget_uploads,
    keep_text,
    lost_with_upload,
    recording_is_read,
    refuse_upload,
    renew_lease,
    take_upload,
    wait_with_upload,
)
from scf_world.versions import changed_by_syncs, follow_sync, forget_deleted

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

READ_DOCUMENT_TASK = "scf.world.read_document"
INDEX_DOCUMENTS_TASK = "scf.knowledge.index_documents"
READ_RECORDINGS_TASK = "scf.knowledge.read_recordings"
ACTOR = "scf:reading"
PHASE = "world_read"
#: How many documents are read at once, so that readings never fill the worker.
MAX_READINGS = 2
#: Seconds a reading may take; the lease on its document is five minutes longer.
TIME_LIMIT = 1_800
MAX_TOKENS = 4_096
#: Seconds one run reads uploaded files for; the next one, a minute later, goes on.
FILES_FOR = 300
#: How often a file that is still being read has its lease renewed.
RENEW_EVERY = 300
#: When a scan that needs more pages than today has left is tried again.
SCANS_AGAIN = timedelta(hours=1)

#: A model client, its cheap tier model and its provider.
Reader = tuple[ModelClient, str, str]


@dataclass(frozen=True)
class HandedClaim(Claim):
    """A claimed document that was handed in, with what came with it."""

    handed: dict[str, Any]


class _NoLongerHeldError(Exception):
    """The document was taken away from this reading while it read."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def default_reader() -> Reader | None:  # pragma: no cover - prod seam
    config = ModelClientConfig.from_env()
    if config is None:
        return None
    model = ModelRouter(provider=config.provider, default_model=config.model).resolve("junior")
    client = build_model_client(replace(config, effort="low"), redactor=redact_text)
    return client, model, config.provider.value


def sweep(
    factory: sessionmaker[Session],
    start: Callable[[str], object],
    *,
    reader_configured: bool,
    now: datetime,
) -> list[str]:
    """Queue what was synced, then ``start`` the next readings; the ids started."""
    _follow_syncs(factory, now)
    with factory() as session:
        sources = sources_read(session)
    for source_id in sources:
        try:
            with factory() as session:
                queue_documents(session, source_id, now=now, removal_key=removal_key)
                session.commit()
        except Exception:  # one source's trouble leaves the others alone
            logger.exception("could not queue the documents of knowledge source %s", source_id)
    if not reader_configured:
        return []
    with factory() as session:
        open_today = [
            source_id
            for source_id, limit in sources.items()
            if used_today(session, source_id, now=now) < limit
        ]
        due = _due_handed(session, now)  # first: a person waits for these
        due += due_documents(session, open_today, now=now, limit=MAX_READINGS - len(due))
    for document_id in due:
        start(str(document_id))
    return [str(document_id) for document_id in due]


def _due_handed(session: Session, now: datetime) -> list[uuid.UUID]:
    running = session.scalar(
        select(func.count()).where(
            WorldDocument.status == "running", WorldDocument.lease_until >= now
        )
    )
    return list(
        session.scalars(
            select(WorldDocument.id)
            .where(WorldDocument.handed.is_not(None), _due(now))
            .order_by(WorldDocument.created_at, WorldDocument.id)
            .limit(max(0, MAX_READINGS - (running or 0)))
        )
    )


def _claim_handed(session: Session, document_id: uuid.UUID, *, now: datetime) -> Claim | None:
    """Claim a due document that was handed in: it has no source, so no daily limit either."""
    row = session.scalar(
        select(WorldDocument)
        .where(WorldDocument.id == document_id, WorldDocument.handed.is_not(None), _due(now))
        .with_for_update(skip_locked=True)
    )
    if row is None or row.text is None or row.handed is None:
        return None
    row.attempts += 1
    if row.attempts > len(RETRY_AFTER) + 1:
        row.status, row.lease_until, row.handed = "failed", None, None
        row.error = "the reading was interrupted every time it was tried"
        return None
    row.status, row.lease_until, row.next_attempt_at, row.error = "running", now + LEASE, None, None
    pages = tuple(split_pages(row.source_ref, row.text))
    row.pages = len(pages)
    removals = make_world_service(session).repository.removals(row.workspace_id)
    session.flush()
    return HandedClaim(
        document_id,
        row.workspace_id,
        row.source_ref,
        removals.mask(str(row.handed["title"])),
        row.text,
        pages,
        row.attempts,
        row.lease_until,
        row.handed,
    )


def _follow_syncs(factory: sessionmaker[Session], now: datetime) -> None:
    """Follow what syncs found gone, or back, also in the sources that are switched off."""
    with factory() as session:
        forget_deleted(session, now=now)
        session.commit()
        changed = changed_by_syncs(session)
    for document_id in changed:
        try:
            with factory() as session:
                document = session.get_one(WorldDocument, document_id)
                followed = follow_sync(make_world_service(session, clock=lambda: now), document)
                if followed is not None:
                    what, facts = followed
                    SqlAuditWriter(session).emit(
                        AuditEvent(
                            workspace_id=document.workspace_id,
                            action=f"world.document_{what}",
                            actor_type="system",
                            target_type="world_document",
                            target_id=document.id,
                            details={"facts": len(facts), "by": SYNC_ACTOR},
                        )
                    )
                session.commit()
        except Exception:  # one document's trouble leaves the others alone
            logger.exception("could not follow what a sync did to document %s", document_id)


def read_document(
    factory: sessionmaker[Session],
    document_id: uuid.UUID,
    reader: Reader,
    *,
    meter: UsageMeter | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> str:
    """Read one document: ``not_due``, ``done``, ``failed`` or ``dropped``; never raises.

    Nothing is stored until every page is read: one transaction then writes all the facts
    and marks the document done.
    """
    with factory() as session:
        now = clock()
        claim = _claim_handed(session, document_id, now=now) or claim_document(
            session, document_id, now=now
        )
        session.commit()
    if claim is None:
        return "not_due"
    try:
        _read(factory, claim, reader, meter, clock)
    except _NoLongerHeldError:
        return "dropped"
    except Exception as exc:  # the soft time limit too
        logger.warning("reading document %s failed", document_id, exc_info=True)
        with factory() as session:
            fail_document(session, claim, f"{type(exc).__name__}: {exc}", now=clock())
            session.execute(
                update(WorldDocument)
                .where(WorldDocument.id == document_id, WorldDocument.status == "failed")
                .values(handed=None)
            )
            session.commit()
        return "failed"
    return "done"


def _read(
    factory: sessionmaker[Session],
    claim: Claim,
    reader: Reader,
    meter: UsageMeter | None,
    clock: Callable[[], datetime],
) -> None:
    client, model, provider = reader
    meter = meter or UsageMeter(ledger=SqlCostLedger(factory), price_book=DbPriceBook(factory))
    # Not the attempt: those start again when a person has a failed document retried.
    started, calls = int(clock().timestamp()), 0

    def complete(request: ModelRequest) -> ModelResponse:
        nonlocal calls
        calls += 1
        response = client.complete(request.model_copy(update={"max_tokens": MAX_TOKENS}))
        usage = response.usage
        tokens_in = usage.input_tokens if usage else 0
        tokens_out = usage.output_tokens if usage else 0
        cost = meter.record(
            ModelUsage(
                workspace_id=claim.workspace_id,
                request_id=f"{PHASE}:{claim.document_id}:{started}:{calls}",
                provider=provider,
                model=model,
                prompt_tokens=tokens_in,
                completion_tokens=tokens_out,
                cache_read_tokens=usage.cache_read_tokens if usage else 0,
                cache_write_tokens=usage.cache_write_tokens if usage else 0,
                occurred_at=clock(),
                phase=PHASE,
            )
        ).cost_usd
        with factory() as session:
            held = update_claimed(
                session,
                claim,
                model=model,
                input_tokens=WorldDocument.input_tokens + tokens_in,
                output_tokens=WorldDocument.output_tokens + tokens_out,
                cost_usd=WorldDocument.cost_usd + cost,
            )
            session.commit()
        if not held:
            raise _NoLongerHeldError
        return response

    handed = claim.handed if isinstance(claim, HandedClaim) else {}
    dated = (
        given_document_date(datetime.fromisoformat(handed["doc_time"]))
        if handed.get("doc_time")
        else find_document_date(claim.text)
    )
    reading = read_pages(
        claim.pages,
        title=claim.path,
        doc_head=claim.text[:1500],
        complete=complete,
        model=model,
        strict=True,
        document_date=dated,
    )
    with factory() as session:
        world = make_world_service(session, clock=clock)
        # Before the document's row, as everything that changes both does: no deadlock.
        world.repository.lock_names(claim.workspace_id)
        # First, so that a reading started again in the meantime stores nothing.
        if not update_claimed(
            session,
            claim,
            status="done",
            handed=None,
            lease_until=None,
            facts=len(reading.statements),
            drops=len(reading.drops),
            **document_date_columns(dated),
        ):
            raise _NoLongerHeldError
        result = world.store_reading(
            claim.workspace_id,
            reading,
            source_ref=claim.source_ref,
            actor=handed.get("actor", ACTOR),
            document_id=claim.document_id,
        )
        _prune(session, claim)
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=claim.workspace_id,
                action="world.document_read",
                actor_type="system",
                target_type="world_document",
                target_id=claim.document_id,
                details={
                    "pages": reading.pages,
                    "facts_created": result.facts_created,
                    "duplicates": result.duplicates,
                    "facts_withdrawn": result.facts_withdrawn,
                    "drops_by_reason": result.drops_by_reason,
                },
            )
        )
        session.commit()


def _prune(session: Session, claim: Claim) -> None:
    source = session.scalar(
        select(KnowledgeSource)
        .join(WorldDocument, WorldDocument.knowledge_source_id == KnowledgeSource.id)
        .where(WorldDocument.id == claim.document_id)
    )
    prune_versions(
        session,
        WorldDocument.workspace_id == claim.workspace_id,
        WorldDocument.source_ref == claim.source_ref,
        keep=versions_kept(source.config if source else None),
    )


def index_documents(service: KnowledgeService, *, recordings: bool = False) -> int:
    """Put the added documents that wait for it in search, and embed them; how many (#777).

    One that fails keeps waiting, with the reason; the next sweep tries it again. The
    ``recordings`` are read by a task of their own, for each can take hours (#785).
    """
    factory = service.session_factory
    with factory() as session:
        forget_uploads(session, now=utc_now())
        session.commit()
        if recordings and recording_is_read(session, now=utc_now()):
            return 0
        waiting = pending_added(session, recordings=recordings)
    indexed, sources = 0, set()
    reader_there = True
    until = time.monotonic() + FILES_FOR
    for document_id in waiting:
        try:
            if reader_there and time.monotonic() < until:
                reader_there = _read_file(factory, document_id, recording=recordings)
            with factory() as session:
                source_id = index_added(make_world_service(session), document_id)
                session.commit()
        except Exception as exc:  # one document's trouble leaves the others alone
            logger.warning("could not index document %s", document_id, exc_info=True)
            with factory() as session:
                session.get_one(WorldDocument, document_id).index_error = type(exc).__name__
                session.commit()
            continue
        if source_id is not None:
            indexed += 1
            sources.add(source_id)
    for source_id in sources:
        # Its vectors, made outside any transaction; those that fail wait for the next one.
        embed_backlog(service, str(source_id))
        refresh_counts(service, str(source_id))
        with factory() as session:
            source = session.get(KnowledgeSource, source_id)
            if source is not None:
                source.last_synced_at = utc_now()
                session.commit()
    return indexed


@contextlib.contextmanager
def _leased(factory: Callable[[], Session], document_id: uuid.UUID) -> Iterator[None]:
    """Renew the lease on a file for as long as it is being read."""
    done = threading.Event()

    def renew() -> None:
        while not done.wait(RENEW_EVERY):
            try:
                with factory() as session:
                    renew_lease(session, document_id, now=utc_now())
                    session.commit()
            except Exception:  # the next one may succeed, well within the lease
                logger.warning("could not renew a lease", exc_info=True)

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def _read_file(
    factory: Callable[[], Session], document_id: uuid.UUID, *, recording: bool = False
) -> bool:
    """Read an uploaded file that waits for it, outside any transaction (#784).

    ``False`` when there is no file reader to ask: the files wait for it. A scan that needs
    more pages than are left of today is tried again every hour (#785).
    """
    with factory() as session:
        taken = take_upload(session, document_id, now=utc_now())
        source = _source_of(session, document_id)
        pages = scan_pages(session, source, now=utc_now(), recording=recording) if source else None
        session.commit()
    if taken is None:
        return True
    there, scanned, again, lost = True, 0, None, False
    try:
        with _leased(factory, document_id):
            found = ask_reader(*taken, scans=pages[0] if pages else None)
        text, refused, waits = str(found["text"]), None, None
        scanned = int(found.get("scanned", 0))
    except FileWaitsError as exc:
        text, refused, waits, scanned = "", None, str(exc), exc.scanned
        again = utc_now() + SCANS_AGAIN
        if pages and exc.pages > pages[1]:
            refused, waits = scans_too_many(exc.pages, pages[1], recording=recording), None
    except FileRefusedError as exc:
        text, refused, waits, scanned = "", str(exc), None, exc.scanned
    except ReaderUnavailableError as exc:
        text, refused, waits, there = "", None, str(exc), False
        lost = isinstance(exc, ReaderLostError)
    with factory() as session:
        source = _source_of(session, document_id)
        if source is not None:
            scans_used(session, source, scanned, now=utc_now())
        if waits is not None:
            if lost:
                lost_with_upload(session, document_id, waits)
            else:
                wait_with_upload(session, document_id, waits, until=again)
        elif refused is not None:
            refuse_upload(session, document_id, refused)
        else:
            keep_text(make_world_service(session), document_id, text)
        session.commit()
    return there


def _source_of(session: Session, document_id: uuid.UUID) -> KnowledgeSource | None:
    return session.scalar(
        select(KnowledgeSource)
        .join(WorldDocument, WorldDocument.knowledge_source_id == KnowledgeSource.id)
        .where(WorldDocument.id == document_id)
    )


def _sweep_task() -> list[str]:  # pragma: no cover - prod seam
    from scf_api.settings import get_settings
    from scf_worker.spec_approvals import follow_spec_approvals
    from scf_worker.tasks.pm_dispatch import _session_factory
    from scf_worker.world_upkeep import RUN_JOB_TASK, sweep_jobs

    factory, now = _session_factory(), utc_now()
    configured = ModelClientConfig.from_env() is not None
    follow_spec_approvals(factory, get_settings().spec_root, now=now)
    with factory() as session:
        if pending_added(session):
            celery_app.send_task(INDEX_DOCUMENTS_TASK, expires=600)
        if pending_added(session, recordings=True) and not recording_is_read(session, now=now):
            celery_app.send_task(READ_RECORDINGS_TASK, expires=600)

    # A worker too busy to start one in ten minutes is asked again by a later sweep.
    def start(task: str) -> Callable[[str], object]:
        return lambda row_id: celery_app.send_task(task, args=[row_id], expires=600)

    return [
        *sweep(factory, start(READ_DOCUMENT_TASK), reader_configured=configured, now=now),
        *sweep_jobs(factory, start(RUN_JOB_TASK), model_configured=configured, now=now),
    ]


def _read_document_task(document_id: str) -> str:  # pragma: no cover - prod seam
    from scf_worker.tasks.pm_dispatch import _session_factory

    reader = default_reader()
    if reader is None:
        return "no_model"
    return read_document(_session_factory(), uuid.UUID(document_id), reader)


def _index_documents_task() -> int:  # pragma: no cover - prod seam
    return index_documents(build_knowledge_service())


def _read_recordings_task() -> int:  # pragma: no cover - prod seam
    return index_documents(build_knowledge_service(), recordings=True)


celery_app.task(name=WORLD_SWEEP_TASK)(_sweep_task)
# The longest that one file takes, a scan of 200 pages, comes on top of FILES_FOR.
celery_app.task(name=INDEX_DOCUMENTS_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)(
    _index_documents_task
)
# Never delivered twice: after a crash the sweep starts it again once the lease is over.
celery_app.task(
    name=READ_RECORDINGS_TASK,
    acks_late=False,
    soft_time_limit=RECORDING_SECONDS + TIME_LIMIT,
    time_limit=RECORDING_SECONDS + TIME_LIMIT + 60,
)(_read_recordings_task)
celery_app.task(name=READ_DOCUMENT_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)(
    _read_document_task
)
