"""The world model over MCP (spec I §5).

A read tool with a REST route calls the same handler the router serves, so the MCP and
REST answers cannot drift; a domain error the handler raises as HTTP comes back as an
in-band tool error. ``world_propose`` and ``world_remember`` are the only write tools, and
they only ever create proposals a person must accept (ADR-0005). Their provenance is ``agent``
for an agent's credential and ``mcp`` for a person's own key, whose proposal stays that person's.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from scf_api.mcp_server.registry import McpTool, ToolContext, ToolError
from scf_api.routers import world as world_router
from scf_api.schemas.world import (
    ClassOut,
    EntityHitOut,
    EntityHitsOut,
    LogicRuleOut,
    PathFactOut,
    PathsOut,
    PathStepOut,
    ProposalIn,
    ProposalOut,
    RelationOut,
    RulesOut,
    TimelineFactOut,
    TimelineOut,
)
from scf_api.services.remember_service import (
    UpkeepLimitError,
    remember,
    resolve_upkeep_reader,
)
from scf_api.services.world_service import make_world_service
from scf_world import Layer, SourceKind, rules
from scf_world.service import MAX_PATH_STEPS

#: MCP pages are smaller than REST pages (spec I §4).
MAX_LIMIT = 100


class _Page(BaseModel):
    cursor: int = Field(default=0, ge=0, le=world_router._MAX_OFFSET, description="`next_cursor`")


class WorldSearchIn(_Page):
    query: str | None = Field(default=None, description="Name to search for")
    type: str | None = Field(default=None, description="Ontology class key")
    without: str | None = Field(
        default=None, description="Relation key: only things with no value for it"
    )
    at: datetime | None = Field(default=None, description="World time (default now)")
    as_of: datetime | None = Field(default=None, description="Record time (default now)")
    limit: int = Field(default=20, ge=1, le=MAX_LIMIT)


class WorldEntityIn(BaseModel):
    entity_id: uuid.UUID
    at: datetime | None = None
    as_of: datetime | None = None


class WorldFactsIn(_Page):
    subject_id: uuid.UUID | None = None
    predicate: str | None = Field(default=None, description="Relation key")
    object_id: uuid.UUID | None = None
    layer: Layer | None = None
    at: datetime | None = None
    as_of: datetime | None = None
    limit: int = Field(default=50, ge=1, le=MAX_LIMIT)


class WorldTimelineIn(_Page):
    entity_id: uuid.UUID
    limit: int = Field(default=50, ge=1, le=MAX_LIMIT)


class WorldChangesIn(_Page):
    entity_id: uuid.UUID | None = Field(default=None, description="Only facts about this entity")
    since: datetime | None = None
    until: datetime | None = None
    limit: int = Field(default=50, ge=1, le=MAX_LIMIT)


class WorldConflictsIn(BaseModel):
    at: datetime | None = None


class WorldDecisionDriftIn(BaseModel):
    decision_id: uuid.UUID


class WorldPathsIn(BaseModel):
    from_id: uuid.UUID
    to_id: uuid.UUID
    max_steps: int = Field(default=MAX_PATH_STEPS, ge=1, le=MAX_PATH_STEPS)
    at: datetime | None = None
    as_of: datetime | None = None
    limit: int = Field(default=10, ge=1, le=50)


class WorldRulesIn(BaseModel):
    pass


class WorldRuleMatchesIn(_Page):
    rule: str | None = Field(default=None, description="A rule's `key`; or give `entity_id`")
    entity_id: uuid.UUID | None = None
    at: datetime | None = None
    as_of: datetime | None = None
    limit: int = Field(default=10, ge=1, le=MAX_LIMIT)


def _call[T](fn: Callable[[], T]) -> T:
    try:
        return fn()
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from exc


def _search(ctx: ToolContext, args: WorldSearchIn) -> BaseModel:
    service = make_world_service(ctx.session)

    def find() -> EntityHitsOut:
        with world_router._world_errors():
            hits, total = service.find_entities(
                ctx.principal.workspace_id,
                q=args.query,
                type_key=args.type,
                without_relation=args.without,
                at=args.at,
                as_of=args.as_of,
                limit=args.limit,
                offset=args.cursor,
            )
        seen = args.cursor + len(hits)
        return EntityHitsOut(
            items=[
                EntityHitOut(
                    **world_router._entity_out(hit.entity).model_dump(),
                    names=list(hit.names),
                    fact_count=hit.fact_count,
                )
                for hit in hits
            ],
            total=total,
            next_cursor=seen if hits and seen < total else None,
        )

    return _call(find)


def _entity(ctx: ToolContext, args: WorldEntityIn) -> BaseModel:
    service = make_world_service(ctx.session)
    return _call(
        lambda: world_router.get_entity(
            principal=ctx.principal,
            service=service,
            entity_id=args.entity_id,
            at=args.at,
            as_of=args.as_of,
        )
    )


def _facts(ctx: ToolContext, args: WorldFactsIn) -> BaseModel:
    service = make_world_service(ctx.session)
    return _call(
        lambda: world_router.query_facts(
            principal=ctx.principal,
            service=service,
            subject=args.subject_id,
            predicate=args.predicate,
            object_id=args.object_id,
            layer=args.layer,
            at=args.at,
            as_of=args.as_of,
            limit=args.limit,
            offset=args.cursor,
        )
    )


def _timeline(ctx: ToolContext, args: WorldTimelineIn) -> BaseModel:
    service, workspace_id = make_world_service(ctx.session), ctx.principal.workspace_id

    def find() -> TimelineOut:
        with world_router._world_errors():
            found = service.timeline(
                workspace_id, args.entity_id, limit=args.limit + 1, offset=args.cursor
            )
        page = found[: args.limit]
        facts = [fact for fact, _ in page]
        out = world_router._facts_out(service, workspace_id, facts)
        return TimelineOut(
            items=[
                TimelineFactOut(
                    **out[fact.id].model_dump(),
                    state=state,
                    dated=(fact.valid_from or fact.known_on or fact.valid_to) is not None,
                )
                for fact, state in page
            ],
            things=world_router._things_out(service.things_in(workspace_id, facts)),
            next_cursor=args.cursor + args.limit if len(found) > args.limit else None,
        )

    return _call(find)


def _changes(ctx: ToolContext, args: WorldChangesIn) -> BaseModel:
    service, workspace_id = make_world_service(ctx.session), ctx.principal.workspace_id

    def find() -> BaseModel:
        with world_router._world_errors():
            events = service.changes(
                workspace_id,
                args.entity_id,
                since=args.since,
                until=args.until,
                limit=args.limit + 1,
                offset=args.cursor,
            )
        return world_router._changes_out(
            service,
            workspace_id,
            events[: args.limit],
            next_cursor=args.cursor + args.limit if len(events) > args.limit else None,
        )

    return _call(find)


def _conflicts(ctx: ToolContext, args: WorldConflictsIn) -> BaseModel:
    service = make_world_service(ctx.session)
    return _call(
        lambda: world_router.list_conflicts(principal=ctx.principal, service=service, at=args.at)
    )


def _drift(ctx: ToolContext, args: WorldDecisionDriftIn) -> BaseModel:
    service = make_world_service(ctx.session)
    return _call(
        lambda: world_router.get_decision_drift(
            principal=ctx.principal, service=service, decision_id=args.decision_id
        )
    )


def _paths(ctx: ToolContext, args: WorldPathsIn) -> BaseModel:
    service = make_world_service(ctx.session)

    def find() -> PathsOut:
        with world_router._world_errors():
            result = service.find_paths(
                ctx.principal.workspace_id,
                args.from_id,
                args.to_id,
                max_steps=args.max_steps,
                at=args.at,
                as_of=args.as_of,
                limit=args.limit,
            )
        things = {
            entity_id: world_router._neighbour_out(entity)
            for entity_id, entity in result.entities.items()
        }
        return PathsOut(
            paths=[
                [
                    PathStepOut(
                        start=things[step.from_id],
                        end=things[step.to_id],
                        facts=[PathFactOut(**link._asdict()) for link in step.links],
                    )
                    for step in path
                ]
                for path in result.paths
            ],
            limit_hit=result.limit_hit,
        )

    return _call(find)


def _rules(ctx: ToolContext, args: WorldRulesIn) -> BaseModel:
    service = make_world_service(ctx.session)
    kinds = world_router.list_classes(principal=ctx.principal, service=service).items
    relations = world_router.list_relations(principal=ctx.principal, service=service).items
    own = world_router.list_rules(principal=ctx.principal, service=service).items
    return RulesOut(kinds=kinds, relations=relations, logic=_logic(kinds, relations), own=own)


def _rule_matches(ctx: ToolContext, args: WorldRuleMatchesIn) -> BaseModel:
    service, workspace_id = make_world_service(ctx.session), ctx.principal.workspace_id

    def find() -> BaseModel:
        with world_router._world_errors():
            found = rules.rule_matches(
                service,
                workspace_id,
                key=args.rule,
                thing_id=args.entity_id,
                at=args.at,
                as_of=args.as_of,
            )
        return world_router._matches_out(
            service, workspace_id, found, limit=args.limit, offset=args.cursor
        )

    return _call(find)


def _logic(kinds: list[ClassOut], relations: list[RelationOut]) -> list[LogicRuleOut]:
    """The rules the vocabulary's own settings stand for, in words."""
    rules: list[tuple[str, str]] = []
    for kind in kinds:
        for parent in kind.parent_keys:
            rules.append(("subkind", f"Every {kind.key} is a {parent}."))
        for other in kind.disjoint_with:
            rules.append(("disjoint", f"Nothing is both a {kind.key} and a {other}."))
    for relation in relations:
        key, inverse, general = relation.key, relation.inverse_of, relation.sub_property_of
        texts = {
            "functional": f"A thing has one value of {key} at a time.",
            "inverse_functional": f"One thing at a time has a given value of {key}.",
            "transitive": f"If A {key} B and B {key} C, then A {key} C.",
            "symmetric": f"If A {key} B, then B {key} A.",
            "asymmetric": f"If A {key} B, then not B {key} A.",
            "irreflexive": f"Nothing {key} itself.",
            "inverse_of": f"If A {key} B, then B {inverse} A.",
            "sub_property_of": f"If A {key} B, then A {general} B.",
        }
        rules.extend((name, text) for name, text in texts.items() if getattr(relation, name))
    return [LogicRuleOut(rule=name, text=text) for name, text in rules]


def _propose(ctx: ToolContext, args: ProposalIn) -> ProposalOut:
    service = make_world_service(ctx.session)

    def create() -> Any:
        with world_router._world_errors():
            return service.create_proposal(
                ctx.principal.workspace_id,
                args.to_input(),
                proposer_kind=world_router._proposer_kind(ctx.principal, person=SourceKind.MCP),
                proposer=world_router._actor(ctx.principal),
                rationale=args.rationale,
            )

    proposal = _call(create)
    world_router._audit(
        service,
        ctx.principal,
        "proposal_created",
        target_type="world_proposal",
        target_id=proposal.id,
        details={
            "proposer_kind": proposal.proposer_kind.value,
            "predicate_key": args.predicate_key,
            "via": "mcp",
        },
    )
    service.session.commit()
    return world_router._proposals_out(service, ctx.principal.workspace_id, [proposal])[0]


class WorldRememberIn(BaseModel):
    sentence: str = Field(
        min_length=1, max_length=2_000, description="What you learned, in plain words"
    )


class WorldRememberOut(BaseModel):
    #: The document that keeps the sentence.
    document_id: uuid.UUID
    #: Empty when nothing in it could be stated as a fact, or when it was said before.
    proposals: list[ProposalOut]


def _remember(ctx: ToolContext, args: WorldRememberIn) -> WorldRememberOut:
    from scf_agent.providers import ModelClientError

    kind = _call(lambda: world_router._proposer_kind(ctx.principal, person=SourceKind.MCP))
    reader: Callable[..., Any] = ctx.overrides.get(resolve_upkeep_reader, resolve_upkeep_reader)
    workspace_id = ctx.principal.workspace_id

    def make() -> tuple[uuid.UUID, Any]:
        with world_router._world_errors():
            return remember(
                ctx.session,
                reader(workspace_id),
                workspace_id=workspace_id,
                sentence=args.sentence,
                proposer=world_router._actor(ctx.principal),
                proposer_kind=kind,
            )

    try:
        document_id, proposals = _call(make)
    except (UpkeepLimitError, ModelClientError) as exc:
        raise ToolError(str(exc)) from exc
    service = make_world_service(ctx.session)
    world_router._audit(
        service,
        ctx.principal,
        "remembered",
        target_type="world_document",
        target_id=document_id,
        details={
            "proposal_ids": [str(proposal.id) for proposal in proposals],
            "proposer_kind": kind.value,
            "via": "mcp",
        },
    )
    ctx.session.commit()
    return WorldRememberOut(
        document_id=document_id,
        proposals=world_router._proposals_out(service, workspace_id, proposals),
    )


WORLD_TOOLS: tuple[McpTool, ...] = (
    McpTool(
        "world_search",
        "Find entities in SCF's world model by name, by kind (`type`), or by having no value "
        "for a relation (`without`), a page at a time. Each has its names and number of facts. "
        "`at` is world time, `as_of` record time.",
        WorldSearchIn,
        _search,
    ),
    McpTool(
        "world_entity",
        "One entity: its names and the facts holding at `at` as SCF knew them at `as_of`, "
        "each with verbatim evidence. `neighbours` names the other entities in those facts. "
        "`known_on`, unlike `valid_from`, is a day a fact was known true on, not when it began; "
        "`unknown` lists those known true only after `at`.",
        WorldEntityIn,
        _entity,
    ),
    McpTool(
        "world_facts",
        "Facts filtered by subject, relation, object or layer, on both clocks, with evidence, a "
        "page at a time. `mood` marks a plan, and `why` how a fact was worked out from others. "
        "A quote's `document_id` is the version of a document it is from. A fact with "
        "`known_on` was known true on that day; when it began is unknown. A fact with "
        "`removed_at` had its words removed for good; `removed_reason` says why.",
        WorldFactsIn,
        _facts,
    ),
    McpTool(
        "world_timeline",
        "An entity's history, a page at a time: every fact about it in date order, with its "
        "`state` and evidence; ended, replaced and withdrawn ones too. Those without a date "
        "(`dated` is false) come last.",
        WorldTimelineIn,
        _timeline,
    ),
    McpTool(
        "world_changes",
        "What SCF recorded or invalidated between two record times, about one entity or all, "
        "newest first, a page at a time: the old and new value, the reason and the evidence.",
        WorldChangesIn,
        _changes,
    ),
    McpTool(
        "world_conflicts",
        "Contradictions: two values of a single-valued relation at once, unordered "
        "successions, and reasoning violations.",
        WorldConflictsIn,
        _conflicts,
    ),
    McpTool(
        "world_decision_drift",
        "Which facts a recorded decision rested on have since been corrected or retracted.",
        WorldDecisionDriftIn,
        _drift,
    ),
    McpTool(
        "world_paths",
        "How two entities connect: the shortest paths of up to four facts between them that hold "
        "at `at`, plans left out. `limit_hit` says when there may be more than it found.",
        WorldPathsIn,
        _paths,
    ),
    McpTool(
        "world_rules",
        "The kinds and relations the world model knows, the logic rules it applies to them, and "
        "in `own` the rules people wrote.",
        WorldRulesIn,
        _rules,
    ),
    McpTool(
        "world_rule_matches",
        "The entities that meet a person's rule (`rule`), or the rules that are on and an entity "
        "meets (`entity_id`), a page at a time, each with the facts that made it so. `at` is "
        "world time, `as_of` record time. Of `unclear` entities the facts can't tell.",
        WorldRuleMatchesIn,
        _rule_matches,
    ),
    McpTool(
        "world_propose",
        "Propose a fact. Never writes one: a person must accept the proposal in SCF.",
        ProposalIn,
        _propose,
        write=True,
    ),
    McpTool(
        "world_remember",
        "Say something worth remembering in one or two plain sentences. SCF makes suggestions "
        "from it, each quoting it. No fact is recorded: a person must accept them in SCF.",
        WorldRememberIn,
        _remember,
        write=True,
    ),
)

__all__ = ["MAX_LIMIT", "WORLD_TOOLS"]
