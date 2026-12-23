"""World-model REST surface, mounted at ``/world``.

Every route requires an authenticated principal and scopes by
``principal.workspace_id``; cross-workspace ids are 404. Reads need READ;
writes need WRITE, except proposing and decision-recording, which also
admit RUN_AGENT (agents propose; only people with WRITE, signed in on the web
and never the proposer, decide), correcting, withdrawing, renaming and merging, which
need a person signed in on the web too, and the workspace's run-lessons setting, which
needs ADMIN. A personal access token or an agent's token never records a decision,
which would be stored as its owner's own. Ingest resolves the workspace model
client and refuses with 503 when none is configured. Every mutation emits
exactly one audit event (``world.<verb>``) in the same transaction, with ids and no
fact's words. Removing a fact's content for good needs an admin signed in on the web.
Domain rules live in ``scf_world``; this module only maps HTTP <-> service and translates
domain errors (404/403/409/422/503).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.rbac import Permission, can
from scf_api.db import get_session_factory
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.world import (
    RUN_LESSONS_SETTING,
    AgreementListOut,
    AgreementOut,
    AutoAcceptIn,
    AutoAcceptListOut,
    AutoAcceptOut,
    ChangeOut,
    ChangesOut,
    ClassEditIn,
    ClassesOut,
    ClassIn,
    ClassOut,
    ConflictOut,
    ConflictsOut,
    DecisionIn,
    DecisionOut,
    DeriveOut,
    DocumentChangeOut,
    DocumentFactOut,
    DocumentListOut,
    DocumentOut,
    DocumentPageOut,
    DriftItemOut,
    DriftOut,
    DropListOut,
    DropOut,
    EntityEditIn,
    EntityListOut,
    EntityOut,
    EntityProfileOut,
    EvidenceOut,
    FactListOut,
    FactOut,
    FactTextOut,
    FactWriteOut,
    FeedbackListOut,
    FeedbackOut,
    IngestIn,
    IngestOut,
    IngestQueuedOut,
    MergeIn,
    MergeListOut,
    MergeOut,
    NeighbourOut,
    OpinionOut,
    PhraseLinkOut,
    PhraseLinksOut,
    PhraseLinkUndoneOut,
    ProposalDecisionIn,
    ProposalDecisionOut,
    ProposalIn,
    ProposalListOut,
    ProposalOut,
    ProposalThingFactOut,
    ProposalThingOut,
    RelationEditIn,
    RelationIn,
    RelationOut,
    RelationsOut,
    RemovalFactOut,
    RemovalIn,
    RemovalOut,
    RemovalPreviewOut,
    RetractIn,
    RevertIn,
    RuleEditIn,
    RuleIn,
    RuleListOut,
    RuleMatchesOut,
    RuleMatchOut,
    RuleOut,
    RulePreviewIn,
    RunLessonsSettings,
    SpeakerIn,
    StatementIn,
    UpkeepSettings,
    ViolationOut,
    VocabularyCheckOut,
    VocabularyProblemOut,
    WhyOut,
)
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.context_service import refuse_workspace_document
from scf_api.services.world_service import (
    get_world_service,
    make_world_service,
    resolve_world_model_client,
)
from scf_contracts import ModelClient, UserRole
from scf_contracts.audit import AuditEvent
from scf_contracts.redaction import redact_secrets
from scf_db.models import User, Workspace, WorldDocument, WorldOpinion, WorldPhraseLink, WorldRule
from scf_db.models.enums import KnowledgeSourceKind
from scf_world import (
    ChangeEvent,
    ClassDef,
    ConflictError,
    DecisionData,
    DropData,
    EntityData,
    EvidenceData,
    FactData,
    ForbiddenError,
    Layer,
    MergeData,
    ModelNotConfiguredError,
    NotFoundError,
    ProposalData,
    ProposalDecisionOutcome,
    ProposalStatus,
    RelationDef,
    SourceKind,
    VocabularyRemoval,
    WorldModelService,
    WorldValidationError,
    rules,
    show_value,
)
from scf_world.auto_accept import auto_accept, set_auto_accept
from scf_world.documents import content_hash, documents_of, latest_version, text_shared
from scf_world.duplicates import describe
from scf_world.export import Counts, ExportFormat, export_facts, export_vocabulary
from scf_world.governance import by_policy
from scf_world.jobs import mark_due, set_upkeep_limit, upkeep_limit
from scf_world.linking import most_used_first, undo_link, uses_of, words_behind
from scf_world.opinions import agreement, opinions_on
from scf_world.reading import split_pages
from scf_world.removal import (
    MAX_OPTIONAL,
    RemovalChangedError,
    RemovalPlan,
    plan_removal,
    remove_fact,
)
from scf_world.speakers import name_speaker, speakers_of
from scf_world.time import ensure_utc
from scf_world.versions import can_restore, delete_document, restore_document, versions_of

router = APIRouter(
    prefix="/world",
    tags=["world"],
    dependencies=[Depends(get_current_principal)],
)

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
ServiceDep = Annotated[WorldModelService, Depends(get_world_service)]
ModelClientDep = Annotated[ModelClient, Depends(resolve_world_model_client)]


def _require_write_or_run_agent(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> Principal:
    """WRITE or RUN_AGENT (propose / record): agents may accountable-propose."""
    if can(principal.role, Permission.WRITE) or can(principal.role, Permission.RUN_AGENT):
        return principal
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"role '{principal.role.value}' lacks permission 'write' or 'run_agent'",
    )


ProposerDep = Annotated[Principal, Depends(_require_write_or_run_agent)]


def _require_decision_recorder(principal: ProposerDep) -> Principal:
    """A narrowed key or an agent's token may not record a decision: it would be
    stored as its owner's own."""
    if principal.narrowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a personal access token cannot record a decision",
        )
    if principal.agent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="an agent's token cannot record a decision",
        )
    return principal


RecorderDep = Annotated[Principal, Depends(_require_decision_recorder)]


def _require_signed_in_person(principal: WriterDep) -> Principal:
    """WRITE, and a person signed in on the web: no key and no agent decides."""
    if not principal.web_session:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="only a signed-in person decides"
        )
    return principal


PersonDep = Annotated[Principal, Depends(_require_signed_in_person)]


def _require_signed_in_admin(principal: AdminDep) -> Principal:
    if not principal.web_session:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only an admin signed in on the web may do this",
        )
    return principal


SignedInAdminDep = Annotated[Principal, Depends(_require_signed_in_admin)]


@contextmanager
def _world_errors() -> Iterator[None]:
    """Translate world-model domain errors into HTTP responses."""
    try:
        yield
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except WorldValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except ModelNotConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


def _audit(
    service: WorldModelService,
    principal: Principal,
    action: str,
    *,
    target_type: str,
    target_id: uuid.UUID | None,
    details: dict[str, Any] | None = None,
) -> None:
    """Record a change by its ids. The log is never edited, so no fact's words go in it (#759)."""
    SqlAuditWriter(service.session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action=f"world.{action}",
            actor_id=principal.user_id,
            target_type=target_type,
            target_id=target_id,
            result="success",
            details=details or {},
        )
    )


def _actor(principal: Principal) -> str:
    return str(principal.user_id)


def _proposer_kind(principal: Principal, *, person: SourceKind = SourceKind.PERSON) -> SourceKind:
    """Whose suggestion this is, told from the credential and never from the request (ADR-0005).

    An agent's token or any agent-runner key is an agent, whoever it works for. Any other
    caller is the person (``person`` says how they came), so a key bound to nobody is refused:
    its suggestion could not be told from its decider's own.
    """
    if principal.agent or principal.role is UserRole.AGENT_RUNNER:
        return SourceKind.AGENT
    if principal.auth_method == "api_key" and principal.user_id == principal.credential_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a suggestion is a person's or an agent's: use a key bound to a person, "
            "or an agent-runner key",
        )
    return person


def _evidence_out(evidence: EvidenceData) -> EvidenceOut:
    return EvidenceOut(
        id=evidence.id,
        source_ref=evidence.source_ref,
        chunk_index=evidence.chunk_index,
        quote=evidence.quote,
        start_offset=evidence.start_offset,
        end_offset=evidence.end_offset,
        doc_time=evidence.doc_time,
        document_id=evidence.document_id,
    )


def _effective(
    service: WorldModelService, workspace_id: uuid.UUID, facts: Sequence[FactData]
) -> Mapping[uuid.UUID, float]:
    """Effective confidences for a batch of facts (spec J §2.5)."""
    return service.effective_confidences(workspace_id, facts)


def _fact_out(
    fact: FactData,
    evidence: Mapping[uuid.UUID, Sequence[EvidenceData]] | None = None,
    *,
    effective_confidence: float,
    unit: str | None,
    removed_reason: str | None = None,
    words: Sequence[str] = (),
    why: WhyOut | None = None,
) -> FactOut:
    return FactOut(
        id=fact.id,
        subject_id=fact.subject_id,
        phrase=fact.phrase,
        predicate_key=fact.predicate_key,
        object_id=fact.object_id,
        value=fact.value,
        value_norm=dict(fact.value_norm) if fact.value_norm is not None else None,
        value_shown=show_value(fact.value_norm, unit),
        layer=fact.layer.value,
        mood=fact.mood.value if fact.mood is not None else None,
        qualifiers=dict(fact.qualifiers),
        confidence=fact.confidence,
        effective_confidence=effective_confidence,
        valid_from=fact.valid_from,
        valid_from_precision=fact.valid_from_precision.value,
        valid_to=fact.valid_to,
        valid_to_precision=fact.valid_to_precision.value,
        known_on=fact.known_on,
        known_on_precision=fact.known_on_precision.value,
        end_derived=fact.end_derived,
        end_after_period=fact.end_after_period,
        source_kind=fact.source_kind.value,
        actor=fact.actor,
        proposal_id=fact.proposal_id,
        supersedes_id=fact.supersedes_id,
        recorded_at=fact.recorded_at,
        invalidated_at=fact.invalidated_at,
        invalidated_reason=(
            fact.invalidated_reason.value if fact.invalidated_reason is not None else None
        ),
        removed_at=fact.removed_at,
        removed_reason=removed_reason,
        evidence=[_evidence_out(item) for item in (evidence or {}).get(fact.id, [])],
        words=list(words),
        why=why,
    )


def _value(fact: FactData, things: Mapping[uuid.UUID, EntityData]) -> str | None:
    """What a fact says of its subject; a thing by its name."""
    return things[fact.object_id].label if fact.object_id is not None else fact.value


def _fact_text(fact: FactData, things: Mapping[uuid.UUID, EntityData]) -> FactTextOut:
    subject = things[fact.subject_id].label
    return FactTextOut(
        fact_id=fact.id,
        subject_id=fact.subject_id,
        text=f"{subject} {fact.phrase} {_value(fact, things)}",
    )


def _whys_out(
    service: WorldModelService, workspace_id: uuid.UUID, facts: Sequence[FactData]
) -> dict[uuid.UUID, WhyOut]:
    whys = service.why(workspace_id, facts)
    things = service.things_in(
        workspace_id, [premise for why in whys.values() for premise in why.premises]
    )
    return {
        fact_id: WhyOut(
            rule=why.rule,
            premises=[_fact_text(premise, things) for premise in why.premises],
        )
        for fact_id, why in whys.items()
    }


def _unit_of(service: WorldModelService, workspace_id: uuid.UUID, fact: FactData) -> str | None:
    """The unit the amounts of a fact's relation are shown in."""
    if fact.predicate_key is None:
        return None
    relation = service.get_relation(workspace_id, fact.predicate_key)
    return relation.value_unit if relation is not None else None


def _facts_out(
    service: WorldModelService, workspace_id: uuid.UUID, facts: Sequence[FactData]
) -> dict[uuid.UUID, FactOut]:
    """Facts by id, with their quotes, how they were worked out, and why removed ones went."""
    evidence = service.evidence_for(workspace_id, [fact.id for fact in facts])
    effective = _effective(service, workspace_id, facts)
    whys = _whys_out(service, workspace_id, facts)
    words = words_behind(service, workspace_id, [fact.id for fact in facts])
    units = {row.key: row.value_unit for row in service.list_relations(workspace_id)}
    reasons = service.repository.removal_reasons(
        workspace_id, [fact.id for fact in facts if fact.removed_at is not None]
    )
    return {
        fact.id: _fact_out(
            fact,
            evidence,
            effective_confidence=effective[fact.id],
            unit=units.get(fact.predicate_key or ""),
            removed_reason=reasons.get(fact.id),
            words=list(dict.fromkeys(said.phrase for said in words.get(fact.id, ()))),
            why=whys.get(fact.id),
        )
        for fact in facts
    }


def _things_out(things: Mapping[uuid.UUID, EntityData]) -> dict[uuid.UUID, NeighbourOut]:
    return {entity_id: _neighbour_out(entity) for entity_id, entity in things.items()}


def _changes_out(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    events: Sequence[ChangeEvent],
    *,
    next_cursor: int | None = None,
) -> ChangesOut:
    things = service.things_in(
        workspace_id, [fact for event in events for fact in (event.old, event.new) if fact]
    )
    facts = _facts_out(service, workspace_id, [event.fact for event in events])
    return ChangesOut(
        items=[
            ChangeOut(
                kind=event.kind,
                fact_id=event.fact.id,
                occurred_at=event.occurred_at,
                reason=event.reason,
                old_value=_value(event.old, things) if event.old is not None else None,
                new_value=_value(event.new, things) if event.new is not None else None,
                fact=facts[event.fact.id],
            )
            for event in events
        ],
        things=_things_out(things),
        next_cursor=next_cursor,
    )


def _fact_write_out(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    fact: FactData,
    *,
    created: bool,
) -> FactWriteOut:
    effective = _effective(service, workspace_id, [fact])[fact.id]
    return FactWriteOut(
        **_fact_out(
            fact, effective_confidence=effective, unit=_unit_of(service, workspace_id, fact)
        ).model_dump(),
        created=created,
    )


def _entity_out(entity: EntityData) -> EntityOut:
    return EntityOut(
        id=entity.id,
        label=entity.label,
        type_key=entity.type_key,
        type_source=entity.type_source,
        described=entity.described,
        described_in=entity.described_in,
        created_at=entity.created_at,
    )


def _people(
    service: WorldModelService, workspace_id: uuid.UUID, refs: Iterable[str | None]
) -> dict[str, str]:
    """The names of the people among ``refs``."""
    ids: set[uuid.UUID] = set()
    for ref in refs:
        try:
            ids.add(uuid.UUID(ref or ""))
        except ValueError:  # a job's name, or nobody yet
            continue
    return {
        str(user_id): name or email
        for user_id, name, email in service.session.execute(
            select(User.id, User.name, User.email).where(
                User.workspace_id == workspace_id, User.id.in_(ids)
            )
        )
    }


def _proposals_out(
    service: WorldModelService, workspace_id: uuid.UUID, proposals: Sequence[ProposalData]
) -> list[ProposalOut]:
    """Proposals with the names of the people who made and decided them."""
    names = _people(
        service,
        workspace_id,
        [ref for item in proposals for ref in (item.proposer, item.decided_by)],
    )
    opinions = opinions_on(service, workspace_id, [item.id for item in proposals])
    return [_proposal_out(item, names, opinions.get(item.id)) for item in proposals]


def _proposal_out(
    proposal: ProposalData, names: Mapping[str, str], opinion: WorldOpinion | None
) -> ProposalOut:
    decided = proposal.status is not ProposalStatus.PROPOSED
    shown = None
    if opinion is not None:
        shown = OpinionOut()
        if decided:
            shown = OpinionOut(
                verdict=opinion.verdict, confidence=opinion.confidence, reason=opinion.reason
            )
    return ProposalOut(
        id=proposal.id,
        kind=proposal.kind,
        payload=dict(proposal.payload),
        status=proposal.status.value,
        proposer_kind=proposal.proposer_kind.value,
        proposer=proposal.proposer,
        proposer_name=names.get(proposal.proposer),
        rationale=proposal.rationale,
        gate=dict(proposal.gate) if decided else {},
        opinion=shown,
        decided_by=proposal.decided_by,
        decided_by_name=names.get(proposal.decided_by or ""),
        decided_at=proposal.decided_at,
        decision_reason=proposal.decision_reason,
        fact_id=proposal.fact_id,
        created_at=proposal.created_at,
        automatic=by_policy(proposal.decided_by),
        reversed_at=proposal.reversed_at,
    )


def _neighbour_out(entity: EntityData) -> NeighbourOut:
    return NeighbourOut(id=entity.id, label=entity.label, type_key=entity.type_key)


def _merges_out(
    service: WorldModelService, workspace_id: uuid.UUID, merges: Sequence[MergeData]
) -> list[MergeOut]:
    """Merges with the names of the things and the people."""
    names = _people(
        service, workspace_id, [ref for merge in merges for ref in (merge.actor, merge.reverted_by)]
    )
    things = service.repository.entities_by_ids(
        workspace_id, [id_ for merge in merges for id_ in (merge.survivor_id, merge.merged_id)]
    )
    return [
        MergeOut(
            id=merge.id,
            survivor_id=merge.survivor_id,
            survivor_label=things[merge.survivor_id].label,
            merged_id=merge.merged_id,
            merged_label=things[merge.merged_id].label,
            actor=merge.actor,
            actor_name=names.get(merge.actor),
            reason=merge.reason,
            created_at=merge.created_at,
            reverted_at=merge.reverted_at,
            reverted_by=merge.reverted_by,
            reverted_by_name=names.get(merge.reverted_by or ""),
            revert_reason=merge.revert_reason,
        )
        for merge in merges
    ]


def _class_out(definition: ClassDef) -> ClassOut:
    return ClassOut(
        id=definition.id,
        key=definition.key,
        label=definition.label,
        parent_keys=list(definition.parent_keys),
        parent_key=definition.parent_keys[0] if definition.parent_keys else None,
        disjoint_with=list(definition.disjoint_with),
        iri=definition.iri,
    )


def _relation_out(definition: RelationDef) -> RelationOut:
    return RelationOut(
        id=definition.id,
        key=definition.key,
        label=definition.label,
        kind=definition.kind.value,
        domain_class=definition.domain_class,
        range_class=definition.range_class,
        functional=definition.functional,
        inverse_functional=definition.inverse_functional,
        transitive=definition.transitive,
        symmetric=definition.symmetric,
        asymmetric=definition.asymmetric,
        irreflexive=definition.irreflexive,
        value_type=definition.value_type,
        value_unit=definition.value_unit,
        value_choices=list(definition.value_choices),
        inverse_of=definition.inverse_of,
        sub_property_of=definition.sub_property_of,
        iri=definition.iri,
    )


def _entry_json(entry: ClassDef | RelationDef) -> dict[str, Any]:
    out = _class_out(entry) if isinstance(entry, ClassDef) else _relation_out(entry)
    return out.model_dump(mode="json")


def _removal_json(removal: VocabularyRemoval) -> dict[str, Any]:
    return {
        "key": removal.old.key,
        "old": _entry_json(removal.old),
        "replaced_by": removal.replaced_by,
        "moved": removal.moved,
        "also_changed": [
            {"old": _entry_json(change.old), "new": _entry_json(change.new)}
            for change in removal.changes
        ],
    }


def _decision_out(decision: DecisionData) -> DecisionOut:
    return DecisionOut(
        id=decision.id,
        title=decision.title,
        outcome=decision.outcome,
        actor=decision.actor,
        as_of=decision.as_of,
        at=decision.at,
        fact_ids=list(decision.fact_ids),
        links=dict(decision.links),
        created_at=decision.created_at,
    )


# --------------------------------------------------------------------------- #
# Entities and facts (reads)                                                  #
# --------------------------------------------------------------------------- #

#: How many facts of each of two things a suggested merge shows.
_FACTS_OF_A_THING = 5
# Keeps OFFSET inside a 32-bit signed integer, which every backend binds.
_MAX_OFFSET = 2**31 - 1


@router.get("/entities", response_model=EntityListOut)
def search_entities(
    principal: ReaderDep,
    service: ServiceDep,
    q: Annotated[str | None, Query()] = None,
    type: Annotated[str | None, Query(alias="type")] = None,
    at: Annotated[datetime | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> EntityListOut:
    """Search entities by name (``known_as`` values and labels)."""
    with _world_errors():
        entities = service.search_entities(
            principal.workspace_id,
            q=q,
            type_key=type,
            at=at,
            as_of=as_of,
            limit=limit,
            offset=offset,
        )
    return EntityListOut(
        items=[_entity_out(entity) for entity in entities], limit=limit, offset=offset
    )


@router.get("/entities/{entity_id}", response_model=EntityProfileOut)
def get_entity(
    principal: ReaderDep,
    service: ServiceDep,
    entity_id: uuid.UUID,
    at: Annotated[datetime | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
) -> EntityProfileOut:
    """One entity profile: resolved id, names, and facts on both clocks."""
    with _world_errors():
        profile = service.get_entity_profile(principal.workspace_id, entity_id, at=at, as_of=as_of)
    facts = _facts_out(
        service, principal.workspace_id, [*profile.facts, *profile.object_of, *profile.unknown]
    )
    return EntityProfileOut(
        entity=_entity_out(profile.entity),
        resolved_id=profile.resolved_id,
        names=list(profile.names),
        facts=[facts[fact.id] for fact in profile.facts],
        object_of=[facts[fact.id] for fact in profile.object_of],
        neighbours=_things_out(profile.neighbours),
        unknown=[facts[fact.id] for fact in profile.unknown],
    )


@router.patch("/entities/{entity_id}", response_model=EntityOut)
def change_entity(
    principal: PersonDep, service: ServiceDep, entity_id: uuid.UUID, body: EntityEditIn
) -> EntityOut:
    """Rename a thing or change its kind. Its old name still finds it."""
    with _world_errors():
        old, new = service.change_entity(
            principal.workspace_id,
            entity_id,
            label=body.label,
            type_key=body.type_key,
            actor=_actor(principal),
        )
    _audit(
        service,
        principal,
        "entity_changed",
        target_type="world_entity",
        target_id=new.id,
        # Names stay out of the audit log, which a removal for good cannot reach (#759).
        details={
            "renamed": old.label != new.label,
            "type_key": {"old": old.type_key, "new": new.type_key},
        },
    )
    service.session.commit()
    return _entity_out(new)


@router.get("/entities/{entity_id}/changes", response_model=ChangesOut)
def get_entity_changes(
    principal: ReaderDep,
    service: ServiceDep,
    entity_id: uuid.UUID,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
) -> ChangesOut:
    """Facts about an entity recorded or invalidated, newest first."""
    with _world_errors():
        events = service.changes(principal.workspace_id, entity_id, since=since, until=until)
    return _changes_out(service, principal.workspace_id, events)


@router.get("/facts", response_model=FactListOut)
def query_facts(
    principal: ReaderDep,
    service: ServiceDep,
    subject: Annotated[uuid.UUID | None, Query()] = None,
    predicate: Annotated[str | None, Query()] = None,
    object_id: Annotated[uuid.UUID | None, Query(alias="object")] = None,
    layer: Annotated[Layer | None, Query()] = None,
    doubtful: Annotated[bool, Query()] = False,
    at: Annotated[datetime | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> FactListOut:
    """Facts holding at ``at`` as known at ``as_of``, with evidence, oldest first.

    With ``doubtful``, those stated with a confidence under 0.6 that no person confirmed.
    """
    with _world_errors():
        facts = service.query_facts(
            principal.workspace_id,
            subject=subject,
            predicate=predicate,
            object_id=object_id,
            layer=layer,
            doubtful=doubtful,
            at=at,
            as_of=as_of,
            limit=limit + 1,
            offset=offset,
        )
    page = _facts_out(service, principal.workspace_id, facts[:limit])
    return FactListOut(
        items=list(page.values()),
        things=_things_out(service.things_in(principal.workspace_id, facts[:limit])),
        next_cursor=offset + limit if len(facts) > limit else None,
    )


@router.get("/facts/{fact_id}/why", response_model=WhyOut)
def get_fact_why(principal: ReaderDep, service: ServiceDep, fact_id: uuid.UUID) -> WhyOut:
    """Which rule worked a fact out, and from which facts."""
    with _world_errors():
        fact = service.get_fact(principal.workspace_id, fact_id)
    whys = _whys_out(service, principal.workspace_id, [fact])
    return whys.get(fact_id, WhyOut(rule=None, premises=[]))


@router.get("/facts/{fact_id}/feedback", response_model=FeedbackListOut)
def list_fact_feedback(
    principal: ReaderDep,
    service: ServiceDep,
    fact_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=500)] = 500,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> FeedbackListOut:
    """Run outcomes recorded against one fact, oldest first."""
    with _world_errors():
        service.get_fact(principal.workspace_id, fact_id)
        rows = service.list_feedback(
            principal.workspace_id, fact_id=fact_id, limit=limit, offset=offset
        )
    return FeedbackListOut(
        items=[FeedbackOut(run_id=row.run_id, outcome=row.outcome) for row in rows]
    )


# --------------------------------------------------------------------------- #
# Fact writes                                                                 #
# --------------------------------------------------------------------------- #


@router.post("/facts", response_model=FactWriteOut, status_code=status.HTTP_201_CREATED)
def assert_fact(principal: WriterDep, service: ServiceDep, body: StatementIn) -> FactWriteOut:
    """Assert a fact as a person (a duplicate returns the live fact)."""
    with _world_errors():
        result = service.assert_input(
            principal.workspace_id,
            body.to_input(),
            source_kind=SourceKind.PERSON,
            actor=_actor(principal),
        )
    _audit(
        service,
        principal,
        "fact_asserted",
        target_type="world_fact",
        target_id=result.fact.id,
        details={
            "subject_id": str(result.fact.subject_id),
            "object_id": str(result.fact.object_id) if result.fact.object_id else None,
            "predicate_key": result.fact.predicate_key,
            "layer": result.fact.layer.value,
            "created": result.created,
            "created_entity_ids": [str(item) for item in result.created_entity_ids],
            "typed_entity_ids": [str(item) for item in result.typed_entity_ids],
        },
    )
    service.session.commit()
    return _fact_write_out(service, principal.workspace_id, result.fact, created=result.created)


@router.post(
    "/facts/{fact_id}/supersede",
    response_model=FactWriteOut,
    status_code=status.HTTP_201_CREATED,
)
def supersede_fact(
    principal: PersonDep, service: ServiceDep, fact_id: uuid.UUID, body: StatementIn
) -> FactWriteOut:
    """Correct a fact: invalidate the old row and assert its successor."""
    with _world_errors():
        result = service.supersede(
            principal.workspace_id,
            fact_id,
            body.to_input(),
            source_kind=SourceKind.PERSON,
            actor=_actor(principal),
        )
    _audit(
        service,
        principal,
        "fact_superseded",
        target_type="world_fact",
        target_id=result.fact.id,
        details={
            "supersedes_id": str(fact_id),
            "created": result.created,
            "object_id": str(result.fact.object_id) if result.fact.object_id else None,
            "created_entity_ids": [str(item) for item in result.created_entity_ids],
            "typed_entity_ids": [str(item) for item in result.typed_entity_ids],
        },
    )
    service.session.commit()
    return _fact_write_out(service, principal.workspace_id, result.fact, created=result.created)


@router.post("/facts/{fact_id}/retract", response_model=FactOut)
def retract_fact(
    principal: PersonDep, service: ServiceDep, fact_id: uuid.UUID, body: RetractIn
) -> FactOut:
    """Withdraw a fact: it is invalidated with reason ``retracted``."""
    with _world_errors():
        fact = service.retract(principal.workspace_id, fact_id, actor=_actor(principal))
    _audit(
        service,
        principal,
        "fact_retracted",
        target_type="world_fact",
        target_id=fact.id,
        details={"reason": body.reason},
    )
    service.session.commit()
    effective = _effective(service, principal.workspace_id, [fact])
    return _fact_out(
        fact,
        effective_confidence=effective[fact.id],
        unit=_unit_of(service, principal.workspace_id, fact),
    )


@router.post("/facts/{fact_id}/confirm", status_code=status.HTTP_204_NO_CONTENT)
def confirm_fact(principal: PersonDep, service: ServiceDep, fact_id: uuid.UUID) -> None:
    """Say that a fact is right, so that it no longer waits among the low-confidence ones."""
    with _world_errors():
        service.confirm(principal.workspace_id, fact_id, actor=_actor(principal))
    _audit(service, principal, "fact_confirmed", target_type="world_fact", target_id=fact_id)
    service.session.commit()


def _shown(
    service: WorldModelService, workspace_id: uuid.UUID, facts: Sequence[FactData]
) -> list[DocumentFactOut]:
    """Facts as a person reads them."""
    things = {end for f in facts for end in (f.subject_id, f.object_id) if end is not None}
    named = service.repository.entities_by_ids(workspace_id, things)
    return [
        DocumentFactOut(
            id=fact.id,
            subject=named[fact.subject_id].label,
            subject_id=fact.subject_id,
            phrase=fact.phrase,
            target=(fact.value or "") if fact.object_id is None else named[fact.object_id].label,
        )
        for fact in facts
    ]


def _removal_preview(
    service: WorldModelService, workspace_id: uuid.UUID, plan: RemovalPlan
) -> RemovalPreviewOut:
    def shown(facts: Sequence[FactData]) -> list[RemovalFactOut]:
        return [
            RemovalFactOut(**line.model_dump(exclude={"subject_id"}))
            for line in _shown(service, workspace_id, facts)
        ]

    return RemovalPreviewOut(
        facts=shown(plan.facts),
        optional=shown(plan.optional),
        counts=plan.counts,
        digest=plan.digest,
    )


@router.get("/facts/{fact_id}/removal", response_model=RemovalPreviewOut)
def preview_removal(
    principal: SignedInAdminDep,
    service: ServiceDep,
    fact_id: uuid.UUID,
    also_fact_ids: Annotated[list[uuid.UUID] | None, Query(max_length=MAX_OPTIONAL)] = None,
) -> RemovalPreviewOut:
    """What removing a fact for good takes with it (an admin signed in on the web)."""
    with _world_errors():
        plan = plan_removal(service, principal.workspace_id, fact_id, also=also_fact_ids or ())
    return _removal_preview(service, principal.workspace_id, plan)


@router.post("/facts/{fact_id}/removal", response_model=RemovalOut)
def remove_fact_for_good(
    principal: SignedInAdminDep, service: ServiceDep, fact_id: uuid.UUID, body: RemovalIn
) -> RemovalOut:
    """Remove a fact's content for good (an admin signed in on the web).

    409 with a new preview when what would go is no longer what ``digest`` stands for.
    """
    with _world_errors():
        try:
            request_id, plan = remove_fact(
                service,
                principal.workspace_id,
                fact_id,
                also=body.also_fact_ids,
                digest=body.digest,
                reason_kind=body.reason_kind,
                actor=_actor(principal),
            )
        except RemovalChangedError as exc:
            preview = _removal_preview(service, principal.workspace_id, exc.plan)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": str(exc), "preview": preview.model_dump(mode="json")},
            ) from exc
    fact_ids = plan.rows["world_fact"]
    _audit(
        service,
        principal,
        "fact_removed",
        target_type="world_fact",
        target_id=fact_id,
        details={
            "removal_id": str(request_id),
            "reason_kind": body.reason_kind,
            "fact_ids": [str(item) for item in fact_ids],
            "counts": plan.counts,
        },
    )
    service.session.commit()
    return RemovalOut(id=request_id, fact_ids=list(fact_ids), counts=plan.counts)


#: Pages read in the request: a page is one model call, which can take a minute, about what a
#: reverse proxy waits (#932).
MAX_PAGES_IN_REQUEST = 1


@router.post("/ingest", response_model=IngestOut | IngestQueuedOut)
def ingest(
    principal: WriterDep,
    session: DbSession,
    client: ModelClientDep,
    body: IngestIn,
    response: Response,
) -> IngestOut | IngestQueuedOut:
    """Extract facts from a document (503 when no model is configured).

    One of more than a page is queued for the worker (202), to be followed at
    ``GET /world/documents/{document_id}``.
    """
    service = make_world_service(session, model_client=client)
    removals = service.repository.removals(principal.workspace_id)
    text = removals.mask(redact_secrets(body.text))
    pages = len(split_pages(body.source_ref, text))
    if pages > MAX_PAGES_IN_REQUEST:
        response.status_code = status.HTTP_202_ACCEPTED
        return _queue_ingest(service, principal, body, text=text, pages=pages)
    with _world_errors():
        result = service.ingest(
            principal.workspace_id,
            source_ref=body.source_ref,
            title=body.title,
            text=body.text,
            doc_time=body.doc_time,
            actor=_actor(principal),
        )
    _audit(
        service,
        principal,
        "document_ingested",
        target_type="world_source",
        target_id=None,
        details={
            "document_id": str(result.document_id),
            "chunks": result.chunks,
            "facts_created": result.facts_created,
            "duplicates": result.duplicates,
            "entities_created": result.entities_created,
            "drops": result.drops,
            "drops_by_reason": result.drops_by_reason,
            "facts_withdrawn": result.facts_withdrawn,
        },
    )
    service.session.commit()
    return IngestOut(
        source_ref=body.source_ref,
        chunks=result.chunks,
        facts_created=result.facts_created,
        duplicates=result.duplicates,
        entities_created=result.entities_created,
        drops=result.drops,
        drops_by_reason=result.drops_by_reason,
        fact_ids=list(result.fact_ids),
        facts_withdrawn=result.facts_withdrawn,
    )


def _queue_ingest(
    service: WorldModelService, principal: Principal, body: IngestIn, *, text: str, pages: int
) -> IngestQueuedOut:
    """Leave a document for the worker, whose sweep starts it within a minute."""
    session, digest = service.session, content_hash(text)
    service.repository.lock_names(principal.workspace_id)  # one version number at a time
    of_document = (
        WorldDocument.workspace_id == principal.workspace_id,
        WorldDocument.source_ref == body.source_ref,
        WorldDocument.handed.is_not(None),
        WorldDocument.status.in_(("pending", "running")),
    )
    row = session.scalar(
        select(WorldDocument).where(*of_document).order_by(WorldDocument.version.desc()).limit(1)
    )
    if row is None or row.content_hash != digest:  # else a client that asks again
        session.execute(
            update(WorldDocument)
            .where(*of_document, WorldDocument.status == "pending")
            .values(status="cancelled", error="a newer version was handed in", handed=None)
        )
        version = latest_version(session, principal.workspace_id, body.source_ref) + 1
        row = WorldDocument(
            workspace_id=principal.workspace_id,
            source_ref=body.source_ref,
            handed={
                "title": redact_secrets(body.title),
                "doc_time": body.doc_time.isoformat() if body.doc_time else None,
                "actor": _actor(principal),
            },
            version=version,
            content_hash=digest,
            text=text,
            status="pending",
            pages=pages,
            created_at=datetime.now(UTC),
        )
        session.add(row)
        session.flush()
        _audit(
            service,
            principal,
            "document_queued",
            target_type="world_document",
            target_id=row.id,
            details={"pages": pages},
        )
    session.commit()
    return IngestQueuedOut(
        source_ref=row.source_ref, document_id=row.id, status=row.status, pages=row.pages
    )


@router.get("/documents", response_model=DocumentListOut)
def list_documents(
    principal: ReaderDep,
    session: DbSession,
    source: uuid.UUID | None = None,
    status_filter: Annotated[str | None, Query(alias="status", max_length=16)] = None,
    latest: bool = False,
    failed: bool = False,
    kind: KnowledgeSourceKind | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> DocumentListOut:
    """The documents added by hand or read for facts, newest first, by knowledge source,
    its kind, status and a part of their name (``q``).

    A document has one item per version, or with ``latest`` only its newest. With ``failed``,
    the documents that are still there and couldn't be read, oldest first.
    """
    rows = documents_of(
        session,
        principal.workspace_id,
        source_id=source,
        status=status_filter,
        latest=latest,
        failed_only=failed,
        kind=kind,
        name=q,
        limit=limit + 1,
        offset=offset,
    )
    return DocumentListOut(
        items=[_document_out(row) for row in rows[:limit]],
        next_cursor=offset + limit if len(rows) > limit else None,
    )


def _document_out(row: WorldDocument) -> DocumentOut:
    return DocumentOut.model_validate(row).model_copy(
        update={"can_restore": can_restore(row, now=datetime.now(UTC))}
    )


def _document(
    service: WorldModelService, principal: Principal, document_id: uuid.UUID
) -> WorldDocument:
    row = service.session.get(WorldDocument, document_id)
    if row is None or row.workspace_id != principal.workspace_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no document {document_id}")
    return row


@router.get("/documents/{document_id}", response_model=DocumentPageOut)
def get_document(
    principal: ReaderDep, service: ServiceDep, document_id: uuid.UUID
) -> DocumentPageOut:
    """One version of a document, with its text and the facts read from any version of it."""
    row = _document(service, principal, document_id)
    if principal.agent:
        refuse_workspace_document(service.session, row.knowledge_source_id)
    facts = service.repository.facts_of_document(principal.workspace_id, row.source_ref)
    shared = service.session.scalar(
        select(WorldDocument.id).where(WorldDocument.id == row.id, text_shared())
    )
    return DocumentPageOut(
        **_document_out(row).model_dump(),
        text=row.text if shared else None,
        read_facts=_shown(service, principal.workspace_id, facts),
        speakers=speakers_of(service.session, row),
    )


@router.put("/documents/{document_id}/speakers/{label}", response_model=dict[str, str | None])
def set_speaker(
    principal: PersonDep, service: ServiceDep, document_id: uuid.UUID, label: str, body: SpeakerIn
) -> dict[str, str | None]:
    """Say who a speaker in a recording is, in this recording only (WRITE, signed in on the web).

    Answers with all of its speakers.
    """
    row = _document(service, principal, document_id)
    with _world_errors():
        if not name_speaker(service, row, label, body.name, actor=_actor(principal)):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no {label} speaks in it")
    _audit(
        service,
        principal,
        "speaker_named",
        target_type="world_document",
        target_id=row.id,
        details={"label": label, "named": body.name is not None},  # never the name: it can go
    )
    service.session.commit()
    return speakers_of(service.session, row)


@router.get("/documents/{document_id}/versions", response_model=DocumentListOut)
def list_document_versions(
    principal: ReaderDep, service: ServiceDep, document_id: uuid.UUID
) -> DocumentListOut:
    """Every version of a document, newest first."""
    row = _document(service, principal, document_id)
    versions = versions_of(service.session, row)
    return DocumentListOut(items=[_document_out(version) for version in versions])


@router.delete("/documents/{document_id}", response_model=DocumentChangeOut)
def delete_a_document(
    principal: PersonDep, service: ServiceDep, document_id: uuid.UUID
) -> DocumentChangeOut:
    """Delete a document, all its versions (WRITE, signed in on the web).

    It leaves search, and the facts that only it states are withdrawn. A later sync leaves
    it out. For 30 days it can be brought back.
    """
    row = _document(service, principal, document_id)
    with _world_errors():
        facts = delete_document(service, row, actor=_actor(principal))
    return _document_changed(service, principal, "document_deleted", row, facts)


@router.post("/documents/{document_id}/restore", response_model=DocumentChangeOut)
def restore_a_document(
    principal: PersonDep, service: ServiceDep, document_id: uuid.UUID
) -> DocumentChangeOut:
    """Bring a deleted document back to search, with its facts (WRITE, signed in on the web)."""
    row = _document(service, principal, document_id)
    with _world_errors():
        facts = restore_document(service, row)
    return _document_changed(service, principal, "document_restored", row, facts)


def _document_changed(
    service: WorldModelService,
    principal: Principal,
    action: str,
    row: WorldDocument,
    facts: Sequence[FactData],
) -> DocumentChangeOut:
    fact_ids = [fact.id for fact in facts]
    _audit(
        service,
        principal,
        action,
        target_type="world_document",
        target_id=row.id,
        details={"fact_ids": [str(fact_id) for fact_id in fact_ids]},
    )
    service.session.commit()
    service.session.refresh(row)
    return DocumentChangeOut(document=_document_out(row), fact_ids=fact_ids)


def _drop_out(drop: DropData) -> DropOut:
    item = drop.item or {}
    said = [item.get("subject"), item.get("phrase"), item.get("object") or item.get("value")]
    keys = ("quote", "text", "item", "error", "stop_reason")
    return DropOut(
        id=drop.id,
        source_ref=drop.source_ref,
        reason=drop.reason,
        text=next((str(item[key]) for key in keys if item.get(key)), ""),
        statement=" ".join(map(str, said)) if all(said) else None,
        created_at=drop.created_at,
    )


@router.get("/drops", response_model=DropListOut)
def list_drops(
    principal: ReaderDep,
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> DropListOut:
    """What was read in documents and thrown out, newest first."""
    drops = service.repository.list_drops(principal.workspace_id, limit=limit + 1, offset=offset)
    return DropListOut(
        items=[_drop_out(drop) for drop in drops[:limit]],
        next_cursor=offset + limit if len(drops) > limit else None,
    )


# --------------------------------------------------------------------------- #
# Proposals (machines propose, people decide)                                 #
# --------------------------------------------------------------------------- #


@router.get("/proposals", response_model=ProposalListOut)
def list_proposals(
    principal: ReaderDep,
    service: ServiceDep,
    status_filter: Annotated[ProposalStatus | None, Query(alias="status")] = None,
    kind: Annotated[list[str] | None, Query(max_length=8)] = None,
    automatic: Annotated[bool, Query()] = False,
    sort: Annotated[Literal["newest", "oldest", "uses"], Query()] = "newest",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> ProposalListOut:
    """The review queue, newest, oldest or most used words first, optionally filtered by
    status and by kinds; with ``automatic``, only those SCF accepted by itself."""
    workspace_id = principal.workspace_id
    with _world_errors():
        if sort == "uses":
            # shortcut: sorts the whole queue in memory, until it holds many thousands
            waiting = service.list_proposals(
                workspace_id,
                status=status_filter,
                kinds=kind or (),
                automatic=automatic,
                limit=None,
            )
            proposals = most_used_first(service, workspace_id, waiting)[offset : offset + limit]
        else:
            proposals = service.list_proposals(
                workspace_id,
                status=status_filter,
                kinds=kind or (),
                automatic=automatic,
                oldest_first=sort == "oldest",
                limit=limit,
                offset=offset,
            )
    items = _proposals_out(service, workspace_id, proposals)
    used = uses_of(service, workspace_id, proposals)
    for item in items:
        if item.id in used:
            item.uses, item.quotes = used[item.id].uses, list(used[item.id].quotes)
    _add_facts_to_withdraw(service, workspace_id, items)
    _add_things_to_merge(service, workspace_id, items)
    return ProposalListOut(items=items)


def _add_facts_to_withdraw(
    service: WorldModelService, workspace_id: uuid.UUID, items: Sequence[ProposalOut]
) -> None:
    """Say which fact each suggestion to withdraw one is about, with its quotes."""
    ids = [item.fact_id for item in items if item.kind == "withdraw" and item.fact_id]
    facts = service.repository.facts_by_ids(workspace_id, ids)
    things = service.things_in(workspace_id, facts.values())
    evidence = service.evidence_for(workspace_id, ids)
    for item in items:
        if item.kind == "withdraw" and item.fact_id in facts:
            item.about = _fact_text(facts[item.fact_id], things)
            item.quotes = [quote.quote for quote in evidence.get(item.fact_id, ())]


def _add_things_to_merge(
    service: WorldModelService, workspace_id: uuid.UUID, items: Sequence[ProposalOut]
) -> None:
    """Show the two things of each suggested merge, and the quote that says they are one."""
    merges = [item for item in items if item.kind == "merge" and item.payload]
    if not merges:
        return
    ends = {
        item.id: [uuid.UUID(item.payload[end]) for end in ("survivor_id", "merged_id")]
        for item in merges
    }
    things = describe(service, workspace_id, [end for pair in ends.values() for end in pair])
    shown = {thing.id: thing.fact_ids[:_FACTS_OF_A_THING] for thing in things.values()}
    said = [item.fact_id for item in merges if item.fact_id]
    evidence = service.evidence_for(
        workspace_id, [*said, *(fact_id for ids in shown.values() for fact_id in ids)]
    )

    def quotes(fact_id: uuid.UUID) -> list[str]:
        return [row.quote for row in evidence.get(fact_id, ()) if row.quote]

    for item in merges:
        item.quotes = quotes(item.fact_id) if item.fact_id else []
        item.things = [
            ProposalThingOut(
                id=thing.id,
                label=thing.label,
                type_key=thing.kind,
                names=list(thing.names),
                facts=[
                    ProposalThingFactOut(text=text, quotes=quotes(fact_id))
                    for fact_id, text in zip(shown[thing.id], thing.facts, strict=False)
                ],
            )
            for thing in (things[end] for end in ends[item.id] if end in things)
        ]


@router.post("/proposals", response_model=ProposalOut, status_code=status.HTTP_201_CREATED)
def create_proposal(principal: ProposerDep, service: ServiceDep, body: ProposalIn) -> ProposalOut:
    """Propose a fact (never writes one; carries the shadow gate verdict)."""
    # An agent can never present its claim as a person's, which would make an accepted
    # fact's typing final.
    proposer_kind = _proposer_kind(principal)
    with _world_errors():
        proposal = service.create_proposal(
            principal.workspace_id,
            body.to_input(),
            proposer_kind=proposer_kind,
            proposer=_actor(principal),
            rationale=body.rationale,
        )
    _audit(
        service,
        principal,
        "proposal_created",
        target_type="world_proposal",
        target_id=proposal.id,
        details={
            "proposer_kind": proposal.proposer_kind.value,
            "predicate_key": body.predicate_key,
        },
    )
    service.session.commit()
    return _proposals_out(service, principal.workspace_id, [proposal])[0]


@router.post("/proposals/{proposal_id}/decision", response_model=ProposalDecisionOut)
def decide_proposal(
    principal: PersonDep,
    service: ServiceDep,
    proposal_id: uuid.UUID,
    body: ProposalDecisionIn,
) -> ProposalDecisionOut:
    """Accept or reject a proposal (a signed-in person, never its proposer)."""
    outcome = _decide(principal, service, proposal_id, body)
    service.session.commit()
    return ProposalDecisionOut(
        proposal=_proposals_out(service, principal.workspace_id, [outcome.proposal])[0],
        fact=(
            _fact_out(
                outcome.fact,
                effective_confidence=_effective(service, principal.workspace_id, [outcome.fact])[
                    outcome.fact.id
                ],
                unit=_unit_of(service, principal.workspace_id, outcome.fact),
            )
            if outcome.fact is not None
            else None
        ),
    )


def _decide(
    principal: Principal,
    service: WorldModelService,
    proposal_id: uuid.UUID,
    body: ProposalDecisionIn,
) -> ProposalDecisionOutcome:
    """Decide one proposal and record it; the commit is the caller's."""
    with _world_errors():
        outcome = service.decide_proposal(
            principal.workspace_id,
            proposal_id,
            decider=_actor(principal),
            accept=body.accept,
            reason=body.reason,
            target_key=body.target_key,
            inverse=body.inverse,
        )
    _audit(
        service,
        principal,
        "proposal_decided",
        target_type="world_proposal",
        target_id=proposal_id,
        details={
            "accepted": body.accept,
            "decider_kind": SourceKind.PERSON.value,
            "proposer_kind": outcome.proposal.proposer_kind.value,
            "proposer": outcome.proposal.proposer,
            "fact_id": str(outcome.fact.id) if outcome.fact is not None else None,
            "object_id": (
                str(outcome.fact.object_id)
                if outcome.fact is not None and outcome.fact.object_id
                else None
            ),
            "created_entity_ids": (
                [str(item) for item in outcome.result.created_entity_ids]
                if outcome.result is not None
                else []
            ),
            "typed_entity_ids": (
                [str(item) for item in outcome.result.typed_entity_ids]
                if outcome.result is not None
                else []
            ),
            "gate_decision": outcome.proposal.gate.get("decision"),
            **(
                {
                    "link_id": str(outcome.link.id),
                    "target_key": body.target_key or outcome.proposal.payload.get("target_key"),
                }
                if outcome.link is not None
                else {}
            ),
            **(
                {end: outcome.proposal.payload[end] for end in ("survivor_id", "merged_id")}
                if outcome.proposal.kind == "merge"
                else {}
            ),
        },
    )
    return outcome


@router.get("/agreement", response_model=AgreementListOut)
def get_agreement(principal: ReaderDep, service: ServiceDep) -> AgreementListOut:
    """How often people decide suggestions as SCF's opinion and gate would have (#766)."""
    return AgreementListOut(
        items=[
            AgreementOut(
                kind=item.kind,
                n=item.accepts,
                agreed=item.accepts_agreed,
                bound=item.bound,
                meets_bar=item.meets_bar,
                rejects=item.rejects,
                rejects_agreed=item.rejects_agreed,
            )
            for item in agreement(service, principal.workspace_id)
        ]
    )


@router.get("/settings/auto-accept", response_model=AutoAcceptListOut)
def get_auto_accept(principal: ReaderDep, service: ServiceDep) -> AutoAcceptListOut:
    """The kinds of suggestion SCF may accept by itself, each with its switch and numbers."""
    return AutoAcceptListOut(
        items=[
            AutoAcceptOut(
                kind=item.measured.kind,
                enabled=item.enabled,
                n=item.measured.accepts,
                agreed=item.measured.accepts_agreed,
                bound=item.measured.bound,
                meets_bar=item.measured.meets_bar,
                reversed=item.reversed,
                stopped_at=item.stopped_at,
                stopped_why=item.stopped_why,
            )
            for item in auto_accept(service, principal.workspace_id)
        ]
    )


@router.put("/settings/auto-accept", response_model=AutoAcceptListOut)
def put_auto_accept(
    principal: SignedInAdminDep, service: ServiceDep, body: AutoAcceptIn
) -> AutoAcceptListOut:
    """Let SCF accept one kind of easy suggestion by itself, or stop that (an admin signed in
    on the web, audited). 409 with the numbers while people don't agree with it often enough."""
    with _world_errors():
        set_auto_accept(
            service, principal.workspace_id, body.kind, body.enabled, actor=_actor(principal)
        )
    _audit(
        service,
        principal,
        "auto_accept_updated",
        target_type="workspace",
        target_id=principal.workspace_id,
        details=body.model_dump(),
    )
    service.session.commit()
    return get_auto_accept(principal, service)


@router.get("/links", response_model=PhraseLinksOut)
def list_links(principal: ReaderDep, service: ServiceDep) -> PhraseLinksOut:
    """What the words in documents mean in the vocabulary."""
    rows = service.repository.phrase_links(principal.workspace_id)
    names = _people(service, principal.workspace_id, [row.decided_by for row in rows])
    return PhraseLinksOut(items=[_link_out(row, names) for row in rows])


def _link_out(row: WorldPhraseLink, names: Mapping[str, str]) -> PhraseLinkOut:
    return PhraseLinkOut(
        id=row.id,
        kind=row.kind,
        phrase=row.phrase_norm,
        target_key=row.target_key,
        inverse=row.inverse,
        state=row.state,
        decided_by=row.decided_by,
        decided_by_name=names.get(row.decided_by),
        created_at=row.created_at,
    )


@router.delete("/links/{link_id}", response_model=PhraseLinkUndoneOut)
def undo_a_link(
    principal: PersonDep, service: ServiceDep, link_id: uuid.UUID
) -> PhraseLinkUndoneOut:
    """Undo a link (WRITE, signed in on the web): the facts it gave are withdrawn, and those
    in the documents' own words show again."""
    with _world_errors():
        row, refreshed = undo_link(
            service, principal.workspace_id, link_id, actor=_actor(principal)
        )
    link = _link_out(row, _people(service, principal.workspace_id, [row.decided_by]))
    _audit(
        service,
        principal,
        "link_undone",
        target_type="world_phrase_link",
        target_id=link_id,
        details={"target_key": link.target_key, "facts_withdrawn": refreshed.withdrawn},
    )
    service.session.commit()
    return PhraseLinkUndoneOut(
        link=link,
        facts_withdrawn=refreshed.withdrawn,
        things_changed=refreshed.things_typed,
    )


# --------------------------------------------------------------------------- #
# Merges, reasoning, conflicts                                                #
# --------------------------------------------------------------------------- #


@router.get("/merges", response_model=MergeListOut)
def list_merges(
    principal: ReaderDep,
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> MergeListOut:
    """Who merged what, when and why, the undone merges too, newest first."""
    merges = service.repository.merge_history(
        principal.workspace_id, limit=limit + 1, offset=offset
    )
    return MergeListOut(
        items=_merges_out(service, principal.workspace_id, merges[:limit]),
        next_cursor=offset + limit if len(merges) > limit else None,
    )


@router.post("/merges", response_model=MergeOut, status_code=status.HTTP_201_CREATED)
def merge_entities(principal: PersonDep, service: ServiceDep, body: MergeIn) -> MergeOut:
    """Merge one entity into another (reads resolve to the survivor)."""
    with _world_errors():
        merge = service.merge_entities(
            principal.workspace_id,
            survivor_id=body.survivor_id,
            merged_id=body.merged_id,
            actor=_actor(principal),
            reason=body.reason,
        )
    _audit(
        service,
        principal,
        "entities_merged",
        target_type="world_entity_merge",
        target_id=merge.id,
        details={
            "survivor_id": str(body.survivor_id),
            "merged_id": str(body.merged_id),
        },
    )
    service.session.commit()
    return _merges_out(service, principal.workspace_id, [merge])[0]


@router.post("/merges/{merge_id}/revert", response_model=MergeOut)
def revert_merge(
    principal: PersonDep, service: ServiceDep, merge_id: uuid.UUID, body: RevertIn
) -> MergeOut:
    """Revert a merge (the merged entity stands on its own again)."""
    with _world_errors():
        merge = service.revert_merge(
            principal.workspace_id,
            merge_id,
            actor=_actor(principal),
            reason=body.reason,
        )
    _audit(
        service,
        principal,
        "merge_reverted",
        target_type="world_entity_merge",
        target_id=merge.id,
        details={
            "survivor_id": str(merge.survivor_id),
            "merged_id": str(merge.merged_id),
        },
    )
    service.session.commit()
    return _merges_out(service, principal.workspace_id, [merge])[0]


@router.post("/derive", response_model=DeriveOut)
def derive(principal: WriterDep, service: ServiceDep) -> DeriveOut:
    """Run reasoning; returns counts, capped predicates, violations."""
    with _world_errors():
        result = service.derive(principal.workspace_id, actor=_actor(principal))
    _audit(
        service,
        principal,
        "derived",
        target_type="world_workspace",
        target_id=None,
        details={
            "created": result.created,
            "invalidated": result.invalidated,
            "capped": list(result.capped),
            "violations": len(result.violations),
        },
    )
    service.session.commit()
    return DeriveOut(
        created=result.created,
        invalidated=result.invalidated,
        capped=list(result.capped),
        violations=[
            ViolationOut(
                predicate_key=violation.predicate_key,
                subject_id=violation.subject_id,
                object_id=violation.object_id,
                value=violation.value,
                asserted_fact_id=violation.asserted_fact_id,
                rule=violation.rule,
                premise_ids=list(violation.premise_ids),
                detail=violation.detail,
            )
            for violation in result.violations
        ],
    )


@router.get("/conflicts", response_model=ConflictsOut)
def list_conflicts(
    principal: ReaderDep,
    service: ServiceDep,
    at: Annotated[datetime | None, Query()] = None,
    sort: Annotated[Literal["key", "oldest"], Query()] = "key",
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> ConflictsOut:
    """What can't all be true at once, but for what a person dismissed.

    ``oldest`` puts those first that have been there longest; without a ``limit``, all.
    """
    with _world_errors():
        conflicts = service.conflicts(principal.workspace_id, at=at)
    facts = service.repository.facts_by_ids(
        principal.workspace_id, [fact_id for conflict in conflicts for fact_id in conflict.fact_ids]
    )
    if sort == "oldest":  # one is there from its last fact on
        conflicts.sort(key=lambda c: (max(facts[i].recorded_at for i in c.fact_ids), c.key))
    conflicts = conflicts[offset : offset + limit if limit else None]
    things = service.things_in(principal.workspace_id, facts.values())
    return ConflictsOut(
        items=[
            ConflictOut(
                key=conflict.key,
                kind=conflict.kind,
                predicate_key=conflict.predicate_key,
                subject_id=conflict.subject_id,
                object_id=conflict.object_id,
                fact_ids=list(conflict.fact_ids),
                facts=[_fact_text(facts[fact_id], things) for fact_id in conflict.fact_ids],
                detail=conflict.detail,
            )
            for conflict in conflicts
        ]
    )


@router.post("/conflicts/{key}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
def dismiss_conflict(
    principal: PersonDep,
    service: ServiceDep,
    key: str,
    at: Annotated[datetime | None, Query()] = None,
) -> None:
    """Leave a contradiction be until its facts change (WRITE, signed in on the web)."""
    with _world_errors():
        conflict = service.dismiss_conflict(
            principal.workspace_id, key, actor=_actor(principal), at=at
        )
    _audit(
        service,
        principal,
        "conflict_dismissed",
        target_type="world_conflict",
        target_id=None,
        details={"kind": conflict.kind, "fact_ids": [str(i) for i in conflict.fact_ids]},
    )
    service.session.commit()


# --------------------------------------------------------------------------- #
# Ontology and decisions                                                      #
# --------------------------------------------------------------------------- #


@router.get("/ontology/classes", response_model=ClassesOut)
def list_classes(principal: ReaderDep, service: ServiceDep) -> ClassesOut:
    with _world_errors():
        classes = service.list_classes(principal.workspace_id)
    return ClassesOut(items=[_class_out(entry) for entry in classes])


@router.post("/ontology/classes", response_model=ClassOut, status_code=status.HTTP_201_CREATED)
def create_class(principal: WriterDep, service: ServiceDep, body: ClassIn) -> ClassOut:
    with _world_errors():
        definition = body.to_definition(body.key)
        created = service.create_class(
            principal.workspace_id,
            key=definition.key,
            label=definition.label,
            parent_keys=definition.parent_keys,
            disjoint_with=definition.disjoint_with,
            iri=definition.iri,
        )
    _audit(
        service,
        principal,
        "class_created",
        target_type="world_class",
        target_id=created.id,
        details={"key": created.key, "new": _entry_json(created)},
    )
    service.session.commit()
    return _class_out(created)


@router.put("/ontology/classes/{key}", response_model=ClassOut)
def update_class(
    principal: WriterDep, service: ServiceDep, key: str, body: ClassEditIn
) -> ClassOut:
    with _world_errors():
        change = service.update_class(principal.workspace_id, body.to_definition(key))
    _audit(
        service,
        principal,
        "class_updated",
        target_type="world_class",
        target_id=change.new.id,
        details={"key": key, "old": _entry_json(change.old), "new": _entry_json(change.new)},
    )
    service.session.commit()
    return _class_out(change.new)


@router.delete("/ontology/classes/{key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_class(
    principal: WriterDep,
    service: ServiceDep,
    key: str,
    replace_with: Annotated[str | None, Query()] = None,
) -> None:
    """Remove a kind. One in use is a 409, unless another kind replaces it."""
    with _world_errors():
        removal = service.delete_class(principal.workspace_id, key, replace_with=replace_with)
    _audit(
        service,
        principal,
        "class_deleted",
        target_type="world_class",
        target_id=removal.old.id,
        details=_removal_json(removal),
    )
    service.session.commit()


@router.get("/ontology/relations", response_model=RelationsOut)
def list_relations(principal: ReaderDep, service: ServiceDep) -> RelationsOut:
    with _world_errors():
        relations = service.list_relations(principal.workspace_id)
    return RelationsOut(items=[_relation_out(entry) for entry in relations])


@router.post(
    "/ontology/relations",
    response_model=RelationOut,
    status_code=status.HTTP_201_CREATED,
)
def create_relation(principal: WriterDep, service: ServiceDep, body: RelationIn) -> RelationOut:
    with _world_errors():
        created = service.create_relation(
            principal.workspace_id,
            key=body.key,
            label=body.label,
            kind=body.kind,
            domain_class=body.domain_class,
            range_class=body.range_class,
            functional=body.functional,
            inverse_functional=body.inverse_functional,
            transitive=body.transitive,
            symmetric=body.symmetric,
            asymmetric=body.asymmetric,
            irreflexive=body.irreflexive,
            value_type=body.value_type,
            value_unit=body.value_unit,
            value_choices=body.value_choices,
            inverse_of=body.inverse_of,
            sub_property_of=body.sub_property_of,
            iri=body.iri,
        )
    _audit(
        service,
        principal,
        "relation_created",
        target_type="world_relation",
        target_id=created.id,
        details={
            "key": created.key,
            "kind": created.kind.value,
            "new": _entry_json(created),
        },
    )
    service.session.commit()
    return _relation_out(created)


@router.put("/ontology/relations/{key}", response_model=RelationOut)
def update_relation(
    principal: WriterDep, service: ServiceDep, key: str, body: RelationEditIn
) -> RelationOut:
    with _world_errors():
        change = service.update_relation(principal.workspace_id, body.to_definition(key))
    _audit(
        service,
        principal,
        "relation_updated",
        target_type="world_relation",
        target_id=change.new.id,
        details={"key": key, "old": _entry_json(change.old), "new": _entry_json(change.new)},
    )
    service.session.commit()
    return _relation_out(change.new)


@router.delete("/ontology/relations/{key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_relation(
    principal: WriterDep,
    service: ServiceDep,
    key: str,
    replace_with: Annotated[str | None, Query()] = None,
) -> None:
    """Remove a relation. One in use is a 409, unless another relation replaces it."""
    with _world_errors():
        removal = service.delete_relation(principal.workspace_id, key, replace_with=replace_with)
    _audit(
        service,
        principal,
        "relation_deleted",
        target_type="world_relation",
        target_id=removal.old.id,
        details=_removal_json(removal),
    )
    service.session.commit()


@router.get("/ontology/check", response_model=VocabularyCheckOut)
def check_vocabulary(principal: ReaderDep, service: ServiceDep) -> VocabularyCheckOut:
    """What is wrong with the vocabulary: loops, gaps, contradictions, entries nothing uses."""
    problems = service.check_vocabulary(principal.workspace_id)
    return VocabularyCheckOut(items=[VocabularyProblemOut(**asdict(item)) for item in problems])


# --- people's own rules (#770) ---------------------------------------------- #


def _rule_out(row: WorldRule) -> RuleOut:
    return RuleOut(
        id=row.id,
        key=row.key,
        name=row.name,
        definition=row.definition,
        enabled=row.enabled,
        version=row.version,
        problem=row.problem,
    )


def _matches_out(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    found: rules.RuleMatches,
    *,
    limit: int,
    offset: int,
) -> RuleMatchesOut:
    page = found.matches[offset : offset + limit]
    things = service.things_in(workspace_id, [fact for match in page for fact in match.facts])
    missing = [match.thing_id for match in page if match.thing_id not in things]
    things = things | service.repository.entities_by_ids(workspace_id, missing)
    return RuleMatchesOut(
        items=[
            RuleMatchOut(
                rule=match.rule,
                thing=_neighbour_out(things[match.thing_id]),
                facts=[_fact_text(fact, things) for fact in match.facts],
            )
            for match in page
        ],
        total=len(found.matches),
        unclear=found.unclear,
        problem=found.problem,
        next_cursor=offset + limit if len(found.matches) > offset + limit else None,
    )


@router.get("/rules", response_model=RuleListOut)
def list_rules(principal: ReaderDep, service: ServiceDep) -> RuleListOut:
    """The rules people wrote."""
    return RuleListOut(
        items=[_rule_out(row) for row in rules.list_rules(service, principal.workspace_id)]
    )


@router.post("/rules/preview", response_model=RuleMatchesOut)
def preview_rule(
    principal: PersonDep,
    service: ServiceDep,
    body: RulePreviewIn,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> RuleMatchesOut:
    """What a rule would match now. Keeps nothing; a rule that can't work is a 422."""
    with _world_errors():
        found = rules.preview(service, principal.workspace_id, body.definition, key=body.key or "")
    return _matches_out(service, principal.workspace_id, found, limit=limit, offset=0)


@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(principal: PersonDep, service: ServiceDep, body: RuleIn) -> RuleOut:
    """Add a rule, off unless the person says otherwise."""
    with _world_errors():
        row = rules.create_rule(
            service,
            principal.workspace_id,
            key=body.key,
            name=body.name,
            definition=body.definition,
            enabled=body.enabled,
        )
    return _keep_rule(service, principal, "rule_created", row)


@router.put("/rules/{key}", response_model=RuleOut)
def update_rule(principal: PersonDep, service: ServiceDep, key: str, body: RuleEditIn) -> RuleOut:
    """Change a rule, or switch it on or off. What it gave follows at the next refresh."""
    with _world_errors():
        row = rules.update_rule(
            service,
            principal.workspace_id,
            key,
            name=body.name,
            definition=body.definition,
            enabled=body.enabled,
        )
    return _keep_rule(service, principal, "rule_updated", row)


@router.delete("/rules/{key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(principal: PersonDep, service: ServiceDep, key: str) -> None:
    """Remove a rule. What it gave goes at the next refresh."""
    with _world_errors():
        row = rules.delete_rule(service, principal.workspace_id, key)
    _keep_rule(service, principal, "rule_deleted", row)


def _keep_rule(
    service: WorldModelService, principal: Principal, action: str, row: WorldRule
) -> RuleOut:
    out = _rule_out(row)
    # Not the definition: its values can be a fact's words, which the log would keep for good.
    details = {"key": row.key, "version": row.version, "enabled": row.enabled}
    _audit(service, principal, action, target_type="world_rule", target_id=row.id, details=details)
    service.session.commit()
    return out


@router.get("/rules/{key}/matches", response_model=RuleMatchesOut)
def list_rule_matches(
    principal: ReaderDep,
    service: ServiceDep,
    key: str,
    at: Annotated[datetime | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> RuleMatchesOut:
    """What a rule matches, on or off, worked out now: at a moment, as SCF knew it at another."""
    with _world_errors():
        found = rules.rule_matches(service, principal.workspace_id, key=key, at=at, as_of=as_of)
    return _matches_out(service, principal.workspace_id, found, limit=limit, offset=offset)


@router.post("/decisions", response_model=DecisionOut, status_code=status.HTTP_201_CREATED)
def record_decision(principal: RecorderDep, service: ServiceDep, body: DecisionIn) -> DecisionOut:
    """Record a decision and the facts it rested on (append-only)."""
    with _world_errors():
        decision = service.record_decision(
            principal.workspace_id,
            title=body.title,
            outcome=body.outcome,
            actor=_actor(principal),
            fact_ids=body.fact_ids,
            links=body.links,
            as_of=body.as_of,
            at=body.at,
        )
    _audit(
        service,
        principal,
        "decision_recorded",
        target_type="world_decision",
        target_id=decision.id,
        details={"fact_count": len(decision.fact_ids)},
    )
    service.session.commit()
    return _decision_out(decision)


@router.get("/decisions/{decision_id}", response_model=DecisionOut)
def get_decision(principal: ReaderDep, service: ServiceDep, decision_id: uuid.UUID) -> DecisionOut:
    with _world_errors():
        decision = service.get_decision(principal.workspace_id, decision_id)
    return _decision_out(decision)


@router.get("/decisions/{decision_id}/drift", response_model=DriftOut)
def get_decision_drift(
    principal: ReaderDep, service: ServiceDep, decision_id: uuid.UUID
) -> DriftOut:
    """How the facts this decision rested on stand now."""
    with _world_errors():
        report = service.decision_drift(principal.workspace_id, decision_id)
    return DriftOut(
        decision_id=decision_id,
        drifted=report.drifted,
        items=[
            DriftItemOut(
                fact_id=item.fact_id,
                status=item.status,
                reason=item.reason,
                superseded_by=item.superseded_by,
            )
            for item in report.items
        ],
    )


# --------------------------------------------------------------------------- #
# Workspace settings                                                          #
# --------------------------------------------------------------------------- #


def _workspace(session: DbSession, principal: Principal) -> Workspace:
    workspace = session.get(Workspace, principal.workspace_id)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="workspace not found")
    return workspace


@router.get("/settings/upkeep", response_model=UpkeepSettings)
def get_upkeep_settings(principal: ReaderDep, session: DbSession) -> UpkeepSettings:
    """How many model calls a day upkeep may make; 0, the default, is off."""
    return UpkeepSettings(calls_per_day=upkeep_limit(_workspace(session, principal).settings))


@router.put("/settings/upkeep", response_model=UpkeepSettings)
def put_upkeep_settings(
    principal: AdminDep, session: DbSession, body: UpkeepSettings
) -> UpkeepSettings:
    """Set the daily limit of model calls for upkeep (admin, audited)."""
    workspace = _workspace(session, principal)
    set_upkeep_limit(workspace, body.calls_per_day)
    mark_due(session, principal.workspace_id, now=datetime.now(UTC))
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="world.upkeep_settings_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            result="success",
            details=body.model_dump(),
        )
    )
    session.commit()
    return body


def get_export_session_factory() -> sessionmaker[Session]:
    """The sessions an export reads and records with (override in tests)."""
    return get_session_factory()


ExportFactoryDep = Annotated[sessionmaker[Session], Depends(get_export_session_factory)]
_EXPORT_FILES = {
    ExportFormat.TURTLE: ("text/turtle; charset=utf-8", "ttl"),
    ExportFormat.JSONLD: ("application/ld+json", "jsonld"),
}


def _exported(
    factory: sessionmaker[Session],
    principal: Principal,
    what: str,
    format: ExportFormat,
    write: Callable[[WorldModelService, Counts], Iterator[str]],
    details: dict[str, Any],
) -> StreamingResponse:
    """The file, made while it is sent. However it ends, the log says what left."""

    def lines() -> Iterator[str]:
        counts, result = Counts(), "failure"
        try:
            with factory() as session:
                if session.get_bind().dialect.name == "postgresql":
                    # One moment in the whole file, however long it takes.
                    session.connection(
                        execution_options={
                            "isolation_level": "REPEATABLE READ",
                            "postgresql_readonly": True,
                        }
                    )
                yield from write(make_world_service(session), counts)
            result = "success"
        finally:
            with factory() as session:
                SqlAuditWriter(session).emit(
                    AuditEvent(
                        workspace_id=principal.workspace_id,
                        action="world.exported",
                        actor_id=principal.user_id,
                        target_type="workspace",
                        target_id=principal.workspace_id,
                        result=result,
                        details={
                            "what": what,
                            "format": format.value,
                            "facts": counts.facts,
                            "things": counts.things,
                            **details,
                        },
                    )
                )
                session.commit()

    media_type, suffix = _EXPORT_FILES[format]
    return StreamingResponse(
        lines(),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="world-{what}.{suffix}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/export", response_class=StreamingResponse)
def export_world(
    principal: AdminDep,
    factory: ExportFactoryDep,
    format: ExportFormat = ExportFormat.TURTLE,
    at: datetime | None = None,
    as_of: datetime | None = None,
) -> StreamingResponse:
    """Every thing and fact, as Turtle or JSON-LD, as they stood at a moment (admin, audited)."""
    now = datetime.now(UTC)
    # A time without a zone is UTC, in the file and in the log.
    at, as_of = ensure_utc(at or now), ensure_utc(as_of or now)
    return _exported(
        factory,
        principal,
        "facts",
        format,
        lambda service, counts: export_facts(
            service, principal.workspace_id, format=format, counts=counts, at=at, as_of=as_of
        ),
        {"at": at.isoformat(), "as_of": as_of.isoformat()},
    )


@router.get("/export/ontology", response_class=StreamingResponse)
def export_ontology(
    principal: AdminDep, factory: ExportFactoryDep, format: ExportFormat = ExportFormat.TURTLE
) -> StreamingResponse:
    """The kinds and relations, as OWL (admin, audited)."""
    return _exported(
        factory,
        principal,
        "vocabulary",
        format,
        lambda service, counts: export_vocabulary(
            service, principal.workspace_id, format=format, counts=counts
        ),
        {},
    )


@router.get("/settings/run-lessons", response_model=RunLessonsSettings)
def get_run_lessons_settings(principal: ReaderDep, session: DbSession) -> RunLessonsSettings:
    """Whether finished runs propose repository lessons (#400); off by default."""
    stored = (_workspace(session, principal).settings or {}).get(RUN_LESSONS_SETTING)
    return RunLessonsSettings.model_validate(stored or {})


@router.put("/settings/run-lessons", response_model=RunLessonsSettings)
def put_run_lessons_settings(
    principal: AdminDep, session: DbSession, body: RunLessonsSettings
) -> RunLessonsSettings:
    """Turn run lessons on or off for the workspace (admin, audited)."""
    workspace = _workspace(session, principal)
    workspace.settings = {**(workspace.settings or {}), RUN_LESSONS_SETTING: body.model_dump()}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="world.run_lessons_settings_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            result="success",
            details=body.model_dump(),
        )
    )
    session.commit()
    return body


__all__ = ["router"]
