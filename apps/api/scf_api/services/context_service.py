"""Context assembly (spec J §2.1/§2.5): one token-budgeted bundle per task.

Composes the world model, the knowledge index and the spec engine into a
single bundle of source-labelled items (ADR-0014) in this priority order:
world facts, knowledge passages, spec requirements, memories, and repo
instruction files. Templates set each section's share of the budget; an
unused share rolls forward to the next section. Requirement blocks are
atomic — a requirement that does not fit is dropped whole, never cut.

THE token estimate for the whole bundle lives here and nowhere else:
``tokens = ceil(len(text) / 4)`` (:func:`count_tokens`).

When the caller names an ``agent_run_id``, the ids actually included are
written to that run's ``context_refs`` (spec J §2.5); the GitHub PR webhook
later reads them back through :func:`record_pull_request_outcome` to write
outcome feedback. This module never writes a world fact (ADR-0005).
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.schemas.context import (
    AssembleOut,
    ContextItemOut,
    ContextRefOut,
    DroppedItemOut,
)
from scf_api.schemas.knowledge import KnowledgeHistoryStart
from scf_api.services.repositories import workspace_documents_allowed
from scf_contracts import KnowledgeScope, RetrievedChunk
from scf_db.models import (
    AgentRun,
    KnowledgeSource,
    KnowledgeSourceKind,
    RetrievalChunk,
    RetrievalChunkPast,
    RunStatus,
)
from scf_knowledge import KnowledgeService
from scf_knowledge.history import history_starts
from scf_knowledge.stores import passage_tables, there_at, workspace_wide
from scf_knowledge.text import is_instruction_path, strip_uri_credentials
from scf_mcp.security import resource_in_scope
from scf_spec import (
    FileSpecEngine,
    SpecNotFoundError,
    SpecUnreadableError,
    is_spec_key,
    spec_id_for_key,
)
from scf_world import (
    KNOWN_AS_KEY,
    EntityData,
    EvidenceData,
    FactData,
    FeedbackOutcome,
    Layer,
    NotFoundError,
    WorldModelService,
    WorldRepository,
)

#: Bundle sections in priority order (spec J §2.1).
SECTION_ORDER: tuple[str, ...] = ("facts", "knowledge", "specs", "memories", "instructions")

#: Per-template budget shares (percent), in SECTION_ORDER.
TEMPLATES: dict[str, tuple[int, int, int, int, int]] = {
    "default": (30, 35, 15, 10, 10),
    "review": (20, 45, 20, 5, 10),
    "implementation": (20, 40, 20, 5, 15),
    "research": (35, 45, 10, 10, 0),
}

#: Passages the knowledge leg may contribute before budgeting.
KNOWLEDGE_K = 20

#: Characters of the task sent to the knowledge search as its query.
MAX_QUERY_CHARS = 4_000

#: Dropped items a bundle lists per kind; ``dropped_total`` counts them all (#671).
MAX_DROPPED_PER_KIND = 5

#: Page size when scanning every workspace entity for task mentions.
ENTITY_SCAN_LIMIT = 200

#: Distinct spec keys mentioned in prose that one request will look up.
MAX_SPEC_MENTIONS = 20

# Unbounded, a long hyphen-free run is rescanned from every position (quadratic in the
# task length). The lookbehind starts a match only at the head of a run and the bound
# caps each attempt; CodeQL's ReDoS check sees only the bound.
_SPEC_MENTION_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{0,63}-[0-9]+")

#: `<prefix>/run-<run_id.hex[:12]>` (the worker's run-branch naming).
_RUN_BRANCH_RE = re.compile(r"/run-([0-9a-f]{12})$")


class AgentRunNotFoundError(LookupError):
    """The named agent run does not exist in this workspace (HTTP 404)."""


class RunFinishedError(RuntimeError):
    """Refs cannot be written on a finished run (HTTP 409 ``run_finished``)."""

    code = "run_finished"


#: Alias spelling, mirroring :class:`AgentRunNotFoundError`.
AgentRunFinishedError = RunFinishedError


def count_tokens(text: str) -> int:
    """The bundle's one token estimate: ``ceil(len(text) / 4)``."""
    return math.ceil(len(text) / 4)


@dataclass(frozen=True)
class _Candidate:
    kind: str
    id: str
    source: str
    text: str
    section: str
    ref_kind: str
    ref_id: str
    conflict: bool = False
    #: Connected conflict component key; members are budgeted atomically.
    conflict_group: str | None = None

    @property
    def tokens(self) -> int:
        return count_tokens(self.text)


def _all_entities(
    world: WorldModelService, workspace_id: uuid.UUID, at: datetime | None
) -> list[EntityData]:
    """Every entity in the workspace, paged (never capped at one page)."""
    directory: list[EntityData] = []
    offset = 0
    while True:
        page = world.search_entities(
            workspace_id, q=None, at=at, as_of=at, limit=ENTITY_SCAN_LIMIT, offset=offset
        )
        directory.extend(page)
        if len(page) < ENTITY_SCAN_LIMIT:
            return directory
        offset += len(page)


def _known_as_names(
    world: WorldModelService, workspace_id: uuid.UUID, at: datetime | None
) -> dict[uuid.UUID, list[str]]:
    """Current ``known_as`` values by subject entity id (one paged read)."""
    names: dict[uuid.UUID, list[str]] = {}
    offset = 0
    page_size = 500
    while True:
        page = world.query_facts(
            workspace_id,
            predicate=KNOWN_AS_KEY,
            at=at,
            as_of=at,
            limit=page_size,
            offset=offset,
        )
        for fact in page:
            if fact.value:
                names.setdefault(fact.subject_id, []).append(fact.value)
        if len(page) < page_size:
            return names
        offset += len(page)


def _name_mentioned(name: str, *, task: str, task_folded: str) -> bool:
    """Cheap substring prefilter, then a symbol-safe boundary regex.

    ``(?<!\\w)…(?!\\w)`` (not ``\\b``) so names that start or end with a
    non-word character (``C++``, ``.NET``) can still be detected, while
    ``Acme`` still does not match inside ``Acmeville``.
    """
    if not name.strip():
        return False
    if name.casefold() not in task_folded:
        return False
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", task, flags=re.IGNORECASE) is not None


def _resolve_entities(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    task: str,
    entities: Sequence[str] | None,
    at: datetime | None,
) -> tuple[list[EntityData], dict[uuid.UUID, str]]:
    """Entities named by the caller or in the task, plus an id->label map."""
    found: dict[uuid.UUID, EntityData] = {}
    for raw in entities or ():
        name = raw.strip()
        if not name:
            continue
        try:
            entity_id = uuid.UUID(name)
        except ValueError:
            for entity in world.search_entities(workspace_id, q=name, at=at, as_of=at, limit=20):
                found.setdefault(entity.id, entity)
            continue
        try:
            profile = world.get_entity_profile(workspace_id, entity_id, at=at, as_of=at)
        except NotFoundError:
            continue  # foreign or missing ids simply never appear
        found.setdefault(profile.entity.id, profile.entity)
    directory = _all_entities(world, workspace_id, at)
    labels = {entity.id: entity.label for entity in directory}
    known_as = _known_as_names(world, workspace_id, at)
    task_folded = task.casefold()
    for entity in directory:
        if entity.id in found:
            continue
        names = [entity.label, *known_as.get(entity.id, [])]
        if any(_name_mentioned(name, task=task, task_folded=task_folded) for name in names):
            found[entity.id] = entity
    for entity in found.values():
        labels.setdefault(entity.id, entity.label)
    return list(found.values()), labels


def _fact_text(
    fact: FactData,
    labels: Mapping[uuid.UUID, str],
    evidence: Sequence[EvidenceData],
    *,
    effective: float,
    conflict_detail: str | None,
) -> str:
    subject = labels.get(fact.subject_id, str(fact.subject_id))
    if fact.value is not None:
        target = fact.value
    elif fact.object_id is not None:
        target = labels.get(fact.object_id, str(fact.object_id))
    else:  # pragma: no cover - the DB CHECK makes this unreachable
        target = ""
    # A plan, a requirement or a condition must never read as something that is so.
    mood = f"{fact.mood.value.upper()}, not how things are: " if fact.mood is not None else ""
    lines = [
        f"{mood}{subject} {fact.phrase} {target} "
        f"[layer={fact.layer.value}, confidence={fact.confidence:.2f}, "
        f"effective_confidence={effective:.2f}]"
    ]
    lines.extend(f'Evidence: "{item.quote}" ({item.source_ref})' for item in evidence)
    if conflict_detail is not None:
        lines.append(f"CONFLICT: {conflict_detail} Both sides are shown.")
    return "\n".join(lines)


def _fact_candidates(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    entities: Sequence[EntityData],
    labels: Mapping[uuid.UUID, str],
    at: datetime | None,
) -> tuple[list[_Candidate], list[_Candidate]]:
    """(fact, memory) candidates for the resolved entities, holding ``at`` (default now)."""
    if not entities:
        # No entity matched: no facts, and conflicts are not computed at all.
        return [], []
    facts_by_id: dict[uuid.UUID, FactData] = {}
    for entity in entities:
        profile = world.get_entity_profile(workspace_id, entity.id, at=at, as_of=at)
        for fact in (*profile.facts, *profile.object_of):
            if fact.predicate_key == KNOWN_AS_KEY:
                continue  # names identify entities; they are not bundle content
            facts_by_id.setdefault(fact.id, fact)
    facts = list(facts_by_id.values())
    evidence = world.evidence_for(workspace_id, [fact.id for fact in facts], as_of=at)
    effective = world.effective_confidences(workspace_id, facts, now=at)
    conflict_details: dict[uuid.UUID, str] = {}
    conflict_group_of: dict[uuid.UUID, str] = {}
    if facts:
        # Conflicts only for the resolved entities (never workspace-wide).
        conflicts = world.conflicts(
            workspace_id, at=at, as_of=at, entity_ids=[entity.id for entity in entities]
        )
        parent: dict[uuid.UUID, uuid.UUID] = {fact_id: fact_id for fact_id in facts_by_id}

        def _find(fact_id: uuid.UUID) -> uuid.UUID:
            root = fact_id
            while parent[root] != root:
                root = parent[root]
            while parent[fact_id] != root:
                parent[fact_id], fact_id = root, parent[fact_id]
            return root

        for conflict in conflicts:
            present = [fid for fid in conflict.fact_ids if fid in facts_by_id]
            for fid in present:
                conflict_details.setdefault(fid, conflict.detail)
            for other in present[1:]:
                first_root, other_root = _find(present[0]), _find(other)
                if first_root != other_root:
                    parent[other_root] = first_root
        components: dict[uuid.UUID, list[uuid.UUID]] = {}
        for fid in facts_by_id:
            components.setdefault(_find(fid), []).append(fid)
        for members in components.values():
            if len(members) > 1:
                key = min(str(member) for member in members)
                for member in members:
                    conflict_group_of[member] = key

    fact_items: list[_Candidate] = []
    memory_items: list[tuple[float, _Candidate]] = []
    for fact in facts:
        fact_evidence = evidence.get(fact.id, [])
        source = (
            fact_evidence[0].source_ref
            if fact_evidence
            else f"world_model:{fact.source_kind.value}:{fact.actor}"
        )
        is_memory = fact.layer is Layer.MEMORY
        candidate = _Candidate(
            kind="memory" if is_memory else "fact",
            id=str(fact.id),
            source=source,
            text=_fact_text(
                fact,
                labels,
                fact_evidence,
                effective=effective[fact.id],
                conflict_detail=conflict_details.get(fact.id),
            ),
            section="memories" if is_memory else "facts",
            ref_kind="memory" if is_memory else "fact",
            ref_id=str(fact.id),
            conflict=fact.id in conflict_details,
            conflict_group=conflict_group_of.get(fact.id),
        )
        if is_memory:
            memory_items.append((effective[fact.id], candidate))
        else:
            fact_items.append(candidate)
    memory_items.sort(key=lambda pair: (-pair[0], pair[1].id))
    return fact_items, [candidate for _, candidate in memory_items]


def facts_about(world: WorldModelService, workspace_id: uuid.UUID, text: str) -> list[uuid.UUID]:
    """The facts a brief for ``text`` would hold, in its order: what ``text`` names decides."""
    entities, labels = _resolve_entities(world, workspace_id, task=text, entities=None, at=None)
    facts, _ = _fact_candidates(world, workspace_id, entities, labels, None)
    return [uuid.UUID(fact.id) for fact in facts]


def source_label(kind: str | None, uri: str | None, path: str | None) -> str:
    """A knowledge passage's label (ADR-0014): ``"{source kind}:{source uri}:{path}"``.

    The kind keeps a tracker issue, a commit and a file of one repository
    (one uri) apart. The uri never carries credentials.
    """
    return f"{kind or 'unknown'}:{strip_uri_credentials(uri or '')}:{path or ''}"


def chunk_label(chunk: RetrievedChunk) -> str:
    """:func:`source_label` of a retrieved chunk (the store sets ``source_kind``).

    With its place in a file that isn't text itself: ``#page=12`` (#784).
    """
    uri = chunk.source_uri or f"knowledge_source:{chunk.source_id}"
    label = source_label(chunk.metadata.get("source_kind"), uri, chunk.path)
    names = ("page", "slide", "sheet", "cells", "start", "speaker")
    place = [f"{name}={chunk.metadata[name]}" for name in names if name in chunk.metadata]
    return f"{label}#{'&'.join(place)}" if place else label


def refuse_workspace_document(session: Session, source_id: uuid.UUID | None) -> None:
    """403 for an agent that reads a document of the whole workspace by itself.

    It gets passages of those with its run's brief, where the run's repositories decide. A
    document without a source was handed in to the workspace.
    """
    if source_id is None or session.scalar(
        select(KnowledgeSource.id).where(KnowledgeSource.id == source_id, workspace_wide())
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="an agent gets documents of the whole workspace only from "
            "assemble_context with its agent_run_id, when the run's repositories allow it",
        )


def _still_shared(session: Session, chunks: Sequence[RetrievedChunk]) -> list[RetrievedChunk]:
    """``chunks`` without those an MCP connection does not share, or no longer does.

    The index can still hold a namespace, or a connection, that was taken away since its
    last sync.
    """
    ids = {
        uuid.UUID(chunk.source_id)
        for chunk in chunks
        if chunk.source_id and chunk.metadata.get("source_kind") == KnowledgeSourceKind.MCP.value
    }
    if not ids:
        return list(chunks)
    configs = {
        str(source_id): config or {}
        for source_id, config in session.execute(
            select(KnowledgeSource.id, KnowledgeSource.config).where(KnowledgeSource.id.in_(ids))
        )
    }

    def shared(chunk: RetrievedChunk) -> bool:
        config = configs.get(chunk.source_id or "")
        return config is None or (
            config.get("index_status") != "disabled"
            and resource_in_scope(
                chunk.metadata.get("mcp_namespace"), config.get("allowed_namespaces") or ()
            )
        )

    return [chunk for chunk in chunks if shared(chunk)]


def _chunk_id(chunk: RetrievedChunk) -> str:
    if chunk.id:
        return chunk.id
    return f"{chunk.source_id}:{chunk.path}:{chunk.start_line}"


def _source_is_repo(source: KnowledgeSource, repo: str) -> bool:
    """``source`` indexes ``repo`` (``owner/name``): by name, or its uri's tail."""
    wanted = repo.strip().strip("/").removesuffix(".git").lower()
    uri = strip_uri_credentials(source.uri).rstrip("/").removesuffix(".git").lower()
    return bool(wanted) and (
        source.name.lower() == wanted or uri == wanted or uri.endswith(("/" + wanted, ":" + wanted))
    )


def _run_repos(run: AgentRun) -> list[str] | None:
    """The repositories a run targets (its ``repo_targets``), else ``None``."""
    inputs = run.inputs if isinstance(run.inputs, Mapping) else {}
    targets = inputs.get("repo_targets")
    repos = [
        target["repo"]
        for target in (targets if isinstance(targets, list) else ())
        if isinstance(target, Mapping) and isinstance(target.get("repo"), str)
    ]
    if not repos and (repo := _run_repo(run)):
        repos = [repo]
    return repos or None


def _instruction_candidates(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    repos: Sequence[str] | None,
    seen_ids: set[str],
    at: datetime | None,
) -> list[_Candidate]:
    """Instruction files from ``repo`` knowledge sources only, by path.

    Anything else with an instruction-like path (a ``url``/``document``/
    ``mcp`` chunk named ``AGENTS.md``) is never an instruction; it stays a
    plain knowledge chunk (ADR-0014). With ``repos``, only those
    repositories' sources count, so one repository's ``AGENTS.md`` never
    instructs work on another (#524). Rows are found through the stored
    ``is_instruction`` flag and its partial index, not a path scan. Each item
    is labelled with its origin as ``"<source uri>:<path>"`` so policies can
    key on it.
    """
    sources = {
        source.id: source
        for source in session.scalars(
            select(KnowledgeSource).where(
                KnowledgeSource.workspace_id == workspace_id,
                KnowledgeSource.kind == KnowledgeSourceKind.REPO,
            )
        )
        if repos is None or any(_source_is_repo(source, repo) for repo in repos)
    }
    if not sources:
        return []
    rows: list[RetrievalChunk | RetrievalChunkPast] = []
    for of in passage_tables(at):
        rows += session.scalars(
            select(of)
            .join(KnowledgeSource, KnowledgeSource.id == of.knowledge_source_id)
            .where(
                of.workspace_id == workspace_id,
                of.knowledge_source_id.in_(list(sources)),
                of.is_instruction.is_(True),
                *there_at(of, at),
            )
            .order_by(of.path, of.start_line, of.id)
        )
    if at is not None:
        rows.sort(key=lambda row: (row.path or "", row.start_line or 0, str(row.id)))
    candidates: list[_Candidate] = []
    for row in rows:
        source_row = sources[row.knowledge_source_id]
        if not is_instruction_path(row.path) or str(row.id) in seen_ids:
            continue
        seen_ids.add(str(row.id))
        candidates.append(
            _Candidate(
                kind="instruction",
                id=str(row.id),
                source=f"{strip_uri_credentials(source_row.uri)}:{row.path}",
                text=row.content,
                section="instructions",
                ref_kind="chunk",
                ref_id=str(row.id),
            )
        )
    return candidates


def _spec_uuid(raw: str) -> uuid.UUID | None:
    """Resolve a spec uuid or human key (``SPEC-1``) to the engine's uuid."""
    try:
        return uuid.UUID(raw)
    except ValueError:
        pass
    if is_spec_key(raw):
        return spec_id_for_key(raw)
    if is_spec_key(raw.upper()):
        return spec_id_for_key(raw.upper())
    return None


def _spec_candidates(
    engine: FileSpecEngine | None,
    *,
    task: str,
    spec_ids: Sequence[str] | None,
) -> tuple[list[_Candidate], list[DroppedItemOut]]:
    """Requirement blocks (atomic) of specs named by id or mentioned in the task.

    Prose mentions are deduplicated and capped at ``MAX_SPEC_MENTIONS``
    (each lookup can scan the spec directory), and a spec already
    resolved — by uuid, so ``SPEC-1``/``spec-1``/its uuid are one — is
    skipped without a second lookup or a duplicate bundle entry.
    """
    caller_ids = [raw.strip() for raw in (spec_ids or ()) if raw.strip()]
    caller_set = set(caller_ids)
    mentions = list(
        dict.fromkeys(token.strip() for token in _SPEC_MENTION_RE.findall(task) if token.strip())
    )[:MAX_SPEC_MENTIONS]
    requested = list(dict.fromkeys([*caller_ids, *mentions]))
    candidates: list[_Candidate] = []
    dropped: list[DroppedItemOut] = []
    seen_specs: set[uuid.UUID] = set()
    for raw in requested:
        resolved = _spec_uuid(raw)
        if resolved is not None:
            if resolved in seen_specs:
                continue
            seen_specs.add(resolved)
        if engine is None or resolved is None:
            if engine is not None or spec_ids:
                dropped.append(
                    DroppedItemOut(
                        kind="spec",
                        id=raw,
                        source=f"spec:{raw}",
                        reason="spec_not_found" if engine is not None else "spec_unavailable",
                        tokens=0,
                    )
                )
            continue
        try:
            manifest = engine.read_manifest(resolved)
        except (SpecNotFoundError, SpecUnreadableError) as exc:
            # A key-shaped token in prose is not necessarily a spec; only a
            # caller-supplied id earns a dropped entry.
            if raw in caller_set:
                dropped.append(
                    DroppedItemOut(
                        kind="spec",
                        id=raw,
                        source=f"spec:{raw}",
                        reason=(
                            "spec_not_found"
                            if isinstance(exc, SpecNotFoundError)
                            else "spec_unreadable"
                        ),
                        tokens=0,
                    )
                )
            continue
        status = getattr(manifest.status, "value", manifest.status)
        header = f"Spec {manifest.id} {manifest.name!r} (status: {status})"
        if not manifest.requirements:
            candidates.append(
                _Candidate(
                    kind="spec",
                    id=manifest.id,
                    source=f"spec:{manifest.id}",
                    text=header,
                    section="specs",
                    ref_kind="spec",
                    ref_id=manifest.id,
                )
            )
        for requirement in manifest.requirements:
            candidates.append(
                _Candidate(
                    kind="spec",
                    id=f"{manifest.id}:{requirement.id}",
                    source=f"spec:{manifest.id}",
                    text=f"{header} requirement {requirement.id}: {requirement.text}",
                    section="specs",
                    ref_kind="spec",
                    ref_id=manifest.id,
                )
            )
    return candidates, dropped


def _dropped_for(candidate: _Candidate, *, budget_tokens: int) -> DroppedItemOut:
    return DroppedItemOut(
        kind=candidate.kind,  # type: ignore[arg-type]
        id=candidate.id,
        source=candidate.source,
        reason=("item_exceeds_budget" if candidate.tokens > budget_tokens else "budget_exceeded"),
        tokens=candidate.tokens,
    )


def _apply_budget(
    by_section: Mapping[str, Sequence[_Candidate]], *, budget_tokens: int, template: str
) -> tuple[list[_Candidate], list[DroppedItemOut], int]:
    """Greedily include candidates within per-section shares + roll-forward.

    A conflict group is all-or-nothing: its tokens are reserved (or the
    whole group dropped) at its first member, so the bundle never shows
    one side of a conflict while claiming both sides are shown. A group
    split across sections is reconciled the same way at the end.
    """
    included: list[_Candidate] = []
    dropped: list[DroppedItemOut] = []
    total = 0
    carry = 0
    for section, percent in zip(SECTION_ORDER, TEMPLATES[template], strict=True):
        # A 0% share excludes the section entirely (no roll-in either);
        # the carry passes through to the next section untouched.
        available = 0 if percent == 0 else (budget_tokens * percent // 100) + carry
        used = 0
        candidates = list(by_section.get(section, ()))
        group_fits: dict[str, bool] = {}
        for candidate in candidates:
            group = candidate.conflict_group
            if group is None:
                if (
                    candidate.tokens <= available - used
                    and total + candidate.tokens <= budget_tokens
                ):
                    included.append(candidate)
                    used += candidate.tokens
                    total += candidate.tokens
                else:
                    dropped.append(_dropped_for(candidate, budget_tokens=budget_tokens))
                continue
            if group not in group_fits:
                group_tokens = sum(
                    member.tokens for member in candidates if member.conflict_group == group
                )
                fits = group_tokens <= available - used and total + group_tokens <= budget_tokens
                group_fits[group] = fits
                if fits:
                    # Reserve the whole group now; members append as met.
                    used += group_tokens
                    total += group_tokens
            if group_fits[group]:
                included.append(candidate)
            else:
                dropped.append(_dropped_for(candidate, budget_tokens=budget_tokens))
        carry = carry if percent == 0 else available - used
    groups: dict[str, list[_Candidate]] = {}
    for section_candidates in by_section.values():
        for candidate in section_candidates:
            if candidate.conflict_group is not None:
                groups.setdefault(candidate.conflict_group, []).append(candidate)
    if groups:
        included_objects = {id(candidate) for candidate in included}
        doomed = [
            member
            for members in groups.values()
            if 0 < sum(id(member) in included_objects for member in members) < len(members)
            for member in members
            if id(member) in included_objects
        ]
        if doomed:
            doomed_objects = {id(candidate) for candidate in doomed}
            included = [c for c in included if id(c) not in doomed_objects]
            for candidate in doomed:
                total -= candidate.tokens
                dropped.append(_dropped_for(candidate, budget_tokens=budget_tokens))
    return included, dropped, total


def assemble_context(
    *,
    session: Session,
    world: WorldModelService,
    knowledge: KnowledgeService,
    spec_engine: FileSpecEngine | None,
    workspace_id: uuid.UUID,
    task: str,
    budget_tokens: int = 8_000,
    template: str = "default",
    agent_run_id: uuid.UUID | None = None,
    entities: Sequence[str] | None = None,
    spec_ids: Sequence[str] | None = None,
    repos: Sequence[str] | None = None,
    at: datetime | None = None,
    only_repo: str | None = None,
    workspace_documents: bool | None = None,
) -> AssembleOut:
    """Build the bundle; with ``agent_run_id``, record ``context_refs`` on it.

    ``repos`` scopes instruction files to those repositories; left out, a
    run's own ``repo_targets`` scope them, and with neither every repository
    in the workspace contributes.

    With ``at``, the facts are those that held and were known at that moment, and the
    passages and instruction files as SCF had them then (#781). Specs are today's: git has
    the earlier ones.

    ``only_repo`` is for a run that publishes to one repository from a task a stranger
    may have written: only that repository's own passages, facts and lessons are used,
    whatever else the task names. Its instruction files are not items of their own,
    because the agent reads them from its checkout.

    ``workspace_documents`` says whether passages of sources that belong to the whole
    workspace may come in, also beside ``only_repo``; left out, nothing about them changes.
    With ``agent_run_id`` the run's repositories decide, whatever the caller says.

    Workspace-scoped throughout: a foreign run raises
    :class:`AgentRunNotFoundError`; foreign entities, facts and chunks
    never appear. The caller owns the transaction (this flushes the
    ``context_refs`` write, never commits). Refs are frozen at finish:
    writing them on a run that is not PENDING/RUNNING raises
    :class:`RunFinishedError` (409 ``run_finished``).
    """
    if template not in TEMPLATES:
        raise ValueError(f"unknown template {template!r}")
    run: AgentRun | None = None
    if agent_run_id is not None:
        run = session.get(AgentRun, agent_run_id)
        if run is None or run.workspace_id != workspace_id:
            raise AgentRunNotFoundError(f"no agent run {agent_run_id}")
        if run.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            raise RunFinishedError(
                f"run_finished: agent run {agent_run_id} is {run.status}; context_refs are frozen"
            )

    resolved_entities, labels = _resolve_entities(
        world, workspace_id, task=only_repo or task, entities=entities, at=at
    )
    if only_repo is not None:
        repos = []
        resolved_entities = [
            e for e in resolved_entities if e.label.casefold() == only_repo.casefold()
        ]
    fact_items, memory_items = _fact_candidates(world, workspace_id, resolved_entities, labels, at)

    # Instructions come only from repo sources (found by path, labelled
    # with their origin). A search hit is an instruction only when its id
    # is in that set; anything else with an instruction-like path stays a
    # plain chunk in the knowledge section.
    if repos is None and run is not None:
        repos = _run_repos(run)
    if run is not None:
        workspace_documents = workspace_documents_allowed(
            session, workspace_id, _run_repos(run) or ()
        )
    scope = KnowledgeScope(
        workspace_id=workspace_id,
        repos=[only_repo] if only_repo else [],
        workspace_documents=workspace_documents,
        at=at,
    )
    instructions = _instruction_candidates(
        session, workspace_id, repos=repos, seen_ids=set(), at=scope.at
    )
    instruction_by_id = {candidate.id: candidate for candidate in instructions}
    retrieved = knowledge.search(task[:MAX_QUERY_CHARS], scope, k=KNOWLEDGE_K)
    if workspace_documents:
        retrieved = _still_shared(session, retrieved)
    hits = [(chunk, _chunk_id(chunk)) for chunk in retrieved]
    hit_ids = list(dict.fromkeys(cid for _, cid in hits if cid in instruction_by_id))
    hit_set = set(hit_ids)
    # Instruction candidates: search hits first (in rank order), then by path.
    ordered_instructions = [instruction_by_id[cid] for cid in hit_ids] + [
        candidate for candidate in instructions if candidate.id not in hit_set
    ]

    spec_items, spec_dropped = _spec_candidates(spec_engine, task=task, spec_ids=spec_ids)

    # D-b (spec J §2.4.1): an instruction hit leaves the knowledge section only
    # if the instruction section actually includes it after budgeting (never
    # under a 0% share). Budgeting repeats until that holds; ``moved`` only
    # shrinks, so this ends within len(hit_ids) + 1 passes.
    moved = set(hit_set)
    while True:
        knowledge_items = [
            _Candidate(
                kind="chunk",
                id=chunk_id,
                source=chunk_label(chunk),
                text=chunk.content,
                section="knowledge",
                ref_kind="chunk",
                ref_id=chunk_id,
            )
            for chunk, chunk_id in hits
            if chunk_id not in moved
        ]
        included, dropped, total = _apply_budget(
            {
                "facts": fact_items,
                "knowledge": knowledge_items,
                "specs": spec_items,
                "memories": memory_items,
                "instructions": [
                    c for c in ordered_instructions if c.id in moved or c.id not in hit_set
                ],
            },
            budget_tokens=budget_tokens,
            template=template,
        )
        kept = moved & {c.id for c in included if c.section == "instructions"}
        if kept == moved:
            break
        moved = kept
    dropped = [*spec_dropped, *dropped]
    per_kind: dict[str, int] = {}
    listed: list[DroppedItemOut] = []
    for item in dropped:
        per_kind[item.kind] = per_kind.get(item.kind, 0) + 1
        if per_kind[item.kind] <= MAX_DROPPED_PER_KIND:
            listed.append(item)

    refs: list[ContextRefOut] = []
    seen_refs: set[tuple[str, str]] = set()
    for candidate in included:
        key = (candidate.ref_kind, candidate.ref_id)
        if key not in seen_refs:
            seen_refs.add(key)
            refs.append(ContextRefOut(kind=candidate.ref_kind, id=candidate.ref_id))  # type: ignore[arg-type]

    if run is not None:
        run.context_refs = [{"kind": ref.kind, "id": ref.id} for ref in refs]
        session.flush()

    rerank = knowledge.rerank_status
    if rerank != "off" and retrieved and all(c.rerank_score is None for c in retrieved):
        rerank = "fallback"
    return AssembleOut(
        template=template,  # type: ignore[arg-type]
        budget_tokens=budget_tokens,
        total_tokens=total,
        legs=knowledge.legs,
        vector_leg=knowledge.vector_leg,
        rerank=rerank,
        items=[
            ContextItemOut(
                kind=candidate.kind,  # type: ignore[arg-type]
                id=candidate.id,
                source=candidate.source,
                text=candidate.text,
                tokens=candidate.tokens,
                section=candidate.section,  # type: ignore[arg-type]
                conflict=candidate.conflict,
            )
            for candidate in included
        ],
        dropped=listed,
        dropped_total=len(dropped),
        context_refs=refs,
        agent_run_id=agent_run_id,
        at=scope.at,
        history_starts=[
            KnowledgeHistoryStart(**start._asdict()) for start in history_starts(session, scope)
        ],
    )


# --------------------------------------------------------------------------- #
# PR outcome feedback (the GitHub webhook trigger, spec J §2.5)               #
# --------------------------------------------------------------------------- #


def _recorded_pr(run: AgentRun) -> Mapping[str, Any]:
    output = run.output if isinstance(run.output, Mapping) else {}
    artifacts = output.get("artifacts") if isinstance(output, Mapping) else None
    pull_request = artifacts.get("pull_request") if isinstance(artifacts, Mapping) else None
    if not isinstance(pull_request, Mapping) and run.workflow_run is not None:
        # A governed run's workflow run opens its pull request and records it.
        pull_request = run.workflow_run.context.get("pull_request")
    return pull_request if isinstance(pull_request, Mapping) else {}


def _run_repo(run: AgentRun) -> str | None:
    inputs = run.inputs if isinstance(run.inputs, Mapping) else {}
    context = inputs.get("context") if isinstance(inputs, Mapping) else None
    repo = context.get("repo_full_name") if isinstance(context, Mapping) else None
    if isinstance(repo, str) and repo:
        return repo
    url = _recorded_pr(run).get("url")
    if isinstance(url, str):
        match = re.search(r"github\.com/([^/]+/[^/]+)/pull/", url)
        if match:
            return match.group(1)
    return None


def _effective_context_refs(run: AgentRun) -> Sequence[Any]:
    """The refs feedback must use: frozen artifacts first, else the column.

    The worker copies ``context_refs`` into ``output.artifacts`` when it
    records the outcome, freezing what the run actually consumed; that
    copy wins whenever it is present.
    """
    output = run.output if isinstance(run.output, Mapping) else {}
    artifacts = output.get("artifacts") if isinstance(output, Mapping) else None
    frozen = artifacts.get("context_refs") if isinstance(artifacts, Mapping) else None
    if isinstance(frozen, (list, tuple)):
        return frozen
    return run.context_refs or ()


def resolve_run_for_pull_request(
    session: Session,
    *,
    repo_full_name: str | None,
    number: int | None,
    head_ref: str | None,
) -> AgentRun | None:
    """The agent run whose recorded PR this is, else ``None`` (ignored).

    Primary: recorded PR number **and** the run's repository equal to
    the delivery's repository, filtered in SQL, newest first, accepted
    only when exactly one row matches. Nothing matches when the
    delivery has no repository. Fallback: a head branch ending
    ``/run-<12 hex>`` matched against run-id prefixes, accepted only
    when the single match's repository matches the delivery's and its
    recorded PR number is absent or equal — a spoofed or fork branch
    naming another run (run ids leak via public branch names) can never
    write that run's one-shot feedback first. Callers additionally
    withhold ``head_ref`` for fork PRs (head repo ≠ base repo). The branch
    GitHub's Revert button makes, ``revert-<N>-<head ref>``, names the run
    it reverts and is never accepted.
    """
    if not repo_full_name:
        return None
    if number is not None:
        recorded = AgentRun.output["artifacts"]["pull_request"]["number"].as_integer()
        run_repo = AgentRun.inputs["context"]["repo_full_name"].as_string()
        rows = session.scalars(
            select(AgentRun)
            .where(recorded == number, run_repo == repo_full_name)
            .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
            .limit(2)
        ).all()
        if len(rows) == 1:
            return rows[0]
        # Zero or ambiguous (≥2): primary accepts nothing; the branch
        # fallback below may still identify one specific run.
    if head_ref and not head_ref.startswith("revert-"):
        match = _RUN_BRANCH_RE.search(head_ref)
        if match:
            # Run branches carry the first 12 hex digits of the run id: a range
            # over the uuid column finds it on both dialects without a scan.
            prefix = match.group(1)
            low = uuid.UUID(prefix + "0" * 20)
            high = uuid.UUID(prefix + "f" * 20)
            found = session.scalars(
                select(AgentRun).where(AgentRun.id >= low, AgentRun.id <= high).limit(2)
            ).all()
            if len(found) == 1:
                run = found[0]
                recorded_number = _recorded_pr(run).get("number")
                if _run_repo(run) != repo_full_name:
                    return None
                if recorded_number is not None and recorded_number != number:
                    return None
                return run
    return None


def record_pull_request_outcome(session: Session, *, run: AgentRun | None, merged: bool) -> int:
    """Reinforce/weaken every fact a closed PR's run consumed; rows written.

    ``run`` is :func:`resolve_run_for_pull_request`'s answer for the delivery.
    Idempotent per ``(run_id, fact_id)`` — a replay returns 0. A PR that
    maps to no run is ignored (0). Commits the session: the webhook owns
    the transaction for this side effect and nothing else.
    """
    if run is None:
        return 0
    fact_ids: list[uuid.UUID] = []
    for ref in _effective_context_refs(run):
        if not isinstance(ref, Mapping) or ref.get("kind") not in ("fact", "memory"):
            continue
        try:
            fact_ids.append(uuid.UUID(str(ref.get("id"))))
        except ValueError:
            continue
    if not fact_ids:
        return 0
    world = WorldModelService(WorldRepository(session))
    written = world.record_feedback(
        run.workspace_id,
        run_id=run.id,
        fact_ids=fact_ids,
        outcome=FeedbackOutcome.REINFORCED if merged else FeedbackOutcome.WEAKENED,
    )
    session.commit()
    return written


__all__ = [
    "ENTITY_SCAN_LIMIT",
    "KNOWLEDGE_K",
    "MAX_SPEC_MENTIONS",
    "SECTION_ORDER",
    "TEMPLATES",
    "AgentRunFinishedError",
    "AgentRunNotFoundError",
    "RunFinishedError",
    "assemble_context",
    "chunk_label",
    "count_tokens",
    "is_instruction_path",
    "record_pull_request_outcome",
    "refuse_workspace_document",
    "resolve_run_for_pull_request",
    "source_label",
]
