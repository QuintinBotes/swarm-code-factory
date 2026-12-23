"""``world_remember``: suggestions made from one sentence, each quoting it (#777).

One model call without tools reads the sentence. What it states becomes suggestions that a
person decides (ADR-0005): no fact is recorded, and the sentence is kept as a document that
search does not hold.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.world_service import make_world_service
from scf_contracts import PROVIDER_FAILURE_STOP_REASONS, ModelClient, ModelResponse
from scf_contracts.redaction import redact_secrets
from scf_db.models import Workspace, WorldDocument
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger
from scf_world import RemovedError, SourceKind, StatementInput
from scf_world.added import storable
from scf_world.documents import content_hash
from scf_world.extraction import RawStatement, build_request, parse_reply, verify
from scf_world.jobs import reserve_call, upkeep_limit
from scf_world.ledger import ProposalData, WorldValidationError

PHASE = "world_remember"
#: The most suggestions one sentence makes.
MAX_SUGGESTIONS = 10
_MAX_TOKENS = 2_048


class UpkeepLimitError(Exception):
    """Upkeep may make no (more) model calls today."""


#: A model client, its cheap tier model and its provider.
Reader = tuple[ModelClient, str, str]


def resolve_upkeep_reader(workspace_id: uuid.UUID) -> Reader:
    """The workspace's cheap model; raises ``ModelClientError`` when none is configured."""
    from scf_agent.providers import ModelClientConfig, ModelClientError
    from scf_agent.providers.router import ModelRouter
    from scf_api.auth.service import get_auth_service

    config = ModelClientConfig.from_env()
    if config is None:
        raise ModelClientError("no model is configured, so nothing can be read")
    model = ModelRouter(provider=config.provider, default_model=config.model).resolve("junior")
    client = get_auth_service().resolve_model_client(workspace_id, model=model)
    return client, model, config.provider.value


def remember(
    session: Session,
    reader: Reader,
    *,
    workspace_id: uuid.UUID,
    sentence: str,
    proposer: str,
    proposer_kind: SourceKind,
) -> tuple[uuid.UUID, list[ProposalData]]:
    """The document that keeps ``sentence``, and the suggestions made from it.

    Commits. A sentence that is here already makes no new suggestions and costs nothing.
    """
    if not storable(sentence):
        raise WorldValidationError("this is not text")
    world = make_world_service(session)
    text = world.repository.removals(workspace_id).mask(redact_secrets(sentence)).strip()
    if not text:
        raise WorldValidationError("there is no text in it")
    digest, ref = _named(text)
    known = _known(session, workspace_id, ref)
    if known is not None:
        return known, []

    now = datetime.now(UTC)
    if not upkeep_limit(session.get_one(Workspace, workspace_id).settings):
        raise UpkeepLimitError(
            "this is off: an admin sets how many model calls a day SCF's upkeep may make"
        )
    if not reserve_call(session, workspace_id, now=now):
        raise UpkeepLimitError("today's limit of upkeep's model calls is reached")
    session.commit()  # no transaction is open while the model answers

    client, model, provider = reader
    title = f"Said by {proposer}"[:255]
    request = build_request(
        title=title, doc_head=text, known_names=[], chunk_text=text, model=model
    )
    response = client.complete(request.model_copy(update={"max_tokens": _MAX_TOKENS}))
    document_id = uuid.uuid4()
    cost = _record_cost(session, response, workspace_id, document_id, model, provider, now)
    if response.stop_reason in PROVIDER_FAILURE_STOP_REASONS and not response.content.strip():
        raise WorldValidationError("the model gave no answer")
    items, _ = parse_reply(response.content)

    world.repository.lock_names(workspace_id)
    # Again: something may have been removed for good while the model answered.
    text = world.repository.removals(workspace_id).mask(text)
    digest, ref = _named(text)
    known = _known(session, workspace_id, ref)
    if known is not None:  # said twice at once
        session.commit()
        return known, []
    usage = response.usage
    session.add(
        WorldDocument(
            id=document_id,
            workspace_id=workspace_id,
            source_ref=ref,
            title=title,
            added_by=proposer,
            version=1,
            content_hash=digest,
            text=text,
            status="done",
            attempts=1,
            pages=1,
            model=model,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            cost_usd=cost,
        )
    )
    session.flush()
    proposals: list[ProposalData] = []
    for item in items:
        for statement, evidence in _verified(text, item):
            if len(proposals) == MAX_SUGGESTIONS:
                break
            try:
                proposals.append(
                    world.create_proposal(
                        workspace_id,
                        statement,
                        proposer_kind=proposer_kind,
                        proposer=proposer,
                        rationale=f"“{evidence['quote']}”",
                        evidence={**evidence, "source_ref": ref, "document_id": str(document_id)},
                    )
                )
            except RemovedError:
                continue
    return document_id, proposals


def _named(text: str) -> tuple[str, str]:
    """The hash of a sentence, and the name of the document that keeps it."""
    digest = content_hash(text)
    return digest, f"remembered:{hashlib.sha256(digest.encode()).hexdigest()[:32]}"


def _known(session: Session, workspace_id: uuid.UUID, ref: str) -> uuid.UUID | None:
    return session.scalar(
        select(WorldDocument.id).where(
            WorldDocument.workspace_id == workspace_id, WorldDocument.source_ref == ref
        )
    )


def _verified(text: str, item: RawStatement) -> list[tuple[StatementInput, dict[str, Any]]]:
    accepted, _ = verify(text, text, [item])
    if not all(storable(part) for one in accepted for part in (one.phrase, one.value or "")):
        return []
    time = item.time
    return [
        (
            StatementInput(
                phrase=one.phrase,
                subject_name=one.subject,
                object_name=one.object_name,
                value=one.value,
                mood=one.mood,
                # Only a date that the check could read, given as it was stated.
                valid_from_text=time.from_text if time and one.valid_from.instant else None,
                valid_to_text=time.to_text if time and one.valid_to.instant else None,
            ),
            {
                "quote": one.quote,
                "start_offset": one.start_offset,
                "end_offset": one.end_offset,
            },
        )
        for one in accepted
    ]


def _record_cost(
    session: Session,
    response: ModelResponse,
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
    model: str,
    provider: str,
    now: datetime,
) -> Any:
    factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    usage = response.usage
    meter = UsageMeter(ledger=SqlCostLedger(factory), price_book=DbPriceBook(factory))
    return meter.record(
        ModelUsage(
            workspace_id=workspace_id,
            request_id=f"{PHASE}:{document_id}",
            provider=provider,
            model=model,
            prompt_tokens=usage.input_tokens if usage else 0,
            completion_tokens=usage.output_tokens if usage else 0,
            cache_read_tokens=usage.cache_read_tokens if usage else 0,
            cache_write_tokens=usage.cache_write_tokens if usage else 0,
            occurred_at=now,
            phase=PHASE,
        )
    ).cost_usd


__all__ = ["Reader", "UpkeepLimitError", "remember", "resolve_upkeep_reader"]
