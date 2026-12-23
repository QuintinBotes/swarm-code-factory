"""Spec engine router (Task 1.7 — spec-engine; wired in Phase 2 Task 2.1).

Covers the SDD lifecycle: constitution -> spec_create -> clarify -> plan ->
approve -> tasks -> validate, plus manifest read/write.

Handlers delegate to a process-wide filesystem-backed
:class:`~scf_spec.FileSpecEngine` rooted at ``Settings.spec_root``.

``{spec_id}`` accepts **either** identifier a client has: the engine's
deterministic uuid (``scf_spec.spec_id_for_key``) *or* the human key the
create call returned (``SPEC-1``, ``MOD-893``). Creating a spec hands back the
key, so requiring the uuid on reads meant a client could not use the identifier
it had just been given without importing ``SPEC_NAMESPACE`` and reimplementing
the uuid5 derivation. ``{task_id}`` remains a uuid (a task key is only unique
within its spec, so it cannot address a task on its own).

Errors map to HTTP: an unresolved spec/task id -> 404; an unusable spec key
(malformed, or already taken) -> 409; a gate violation (e.g. generating tasks
before the spec is approved) -> 409.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Protocol, runtime_checkable

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, ValidationError, field_validator

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.routers.board import BoardServiceDep
from scf_api.services import spec_version_service
from scf_api.services.agent_dispatch import repo_connected
from scf_api.services.approval_service import approval_settings
from scf_api.services.spec_draft_service import SpecDraft, draft_spec
from scf_api.services.spec_facts import (
    MAX_FACTS,
    SpecApproval,
    SpecFacts,
    UnknownFactsError,
    facts_behind,
)
from scf_api.services.spec_import_service import SpecImport, SpecImportRequest, import_spec
from scf_api.settings import get_settings
from scf_board.exceptions import EntityNotFoundError, NoProjectError
from scf_contracts import (
    BoardFilter,
    BoardService,
    Constitution,
    ModelClient,
    Requirement,
    SpecManifest,
    TaskDTO,
    ValidationReport,
)
from scf_contracts.exceptions import SpecGateError
from scf_db.base import in_workspace
from scf_db.models import Project, SpecVersion
from scf_orchestration_policy import Tier
from scf_spec import (
    REVIEWABLE_STATUSES,
    FileSpecEngine,
    ManifestDiff,
    SpecIdMismatchError,
    SpecKeyError,
    SpecNotFoundError,
    SpecParseError,
    SpecUnreadableError,
    diff_manifest,
    diff_markdown,
    is_spec_key,
    spec_id_for_key,
)

router = APIRouter(
    prefix="/spec",
    tags=["spec"],
    dependencies=[Depends(get_current_principal)],
)

# Authorization gates as route dependencies (the engine is already workspace
# scoped, so handlers need not capture the principal). Mutating the SDD lifecycle
# is WRITE; reading a manifest is READ. A read-only viewer is denied writes.
WriteGate = Depends(require_permission(Permission.WRITE))
ReadGate = Depends(require_permission(Permission.READ))


def require_decider(
    principal: Annotated[Principal, Depends(require_permission(Permission.WRITE))],
) -> Principal:
    """WRITE, and a person: an API key that does not decide (unbound, or narrowed
    without ``approvals:decide``) edits a spec but never decides its review (#680)."""
    if principal.auth_method == "api_key" and not principal.decides:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only a person approves, rejects or requests changes on a spec",
        )
    return principal


DecideGate = Depends(require_decider)


# --------------------------------------------------------------------------- #
# Per-workspace engine registry (tenant isolation)                             #
# --------------------------------------------------------------------------- #


class SpecEngineRegistry:
    """Vends a :class:`FileSpecEngine` rooted under a per-workspace subdirectory.

    The engine uses a single ``spec_root`` with deterministic spec ids, so two
    tenants creating the same epic/name would otherwise collide on disk and read
    each other's specs. Rooting each workspace at ``<spec_root>/<workspace_id>``
    gives real filesystem isolation between tenants.
    """

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._engines: dict[uuid.UUID, FileSpecEngine] = {}

    def for_workspace(self, workspace_id: uuid.UUID) -> FileSpecEngine:
        engine = self._engines.get(workspace_id)
        if engine is None:
            engine = FileSpecEngine(root=self._root / str(workspace_id))
            self._engines[workspace_id] = engine
        return engine


@lru_cache(maxsize=1)
def _spec_registry_singleton() -> SpecEngineRegistry:
    return SpecEngineRegistry(get_settings().spec_root)


def get_spec_registry() -> SpecEngineRegistry:
    """Return the process-wide spec-engine registry (override in tests via DI)."""
    return _spec_registry_singleton()


def get_spec_engine(
    principal: Annotated[Principal, Depends(get_current_principal)],
    registry: Annotated[SpecEngineRegistry, Depends(get_spec_registry)],
) -> FileSpecEngine:
    """Return the spec engine for the caller's workspace (override in tests)."""
    return registry.for_workspace(principal.workspace_id)


EngineDep = Annotated[FileSpecEngine, Depends(get_spec_engine)]


# --------------------------------------------------------------------------- #
# Error mapping + request bodies                                              #
# --------------------------------------------------------------------------- #


@contextmanager
def _spec_errors() -> Iterator[None]:
    """Translate spec domain exceptions into HTTP error responses.

    The malformed-document cases matter as much as the domain ones: both write
    endpoints take a whole document as a string, so a caller's first attempt
    often fails validation. Letting that escape returns a bare 500 whose actual
    cause — which field, which line — is visible only in the server log, and the
    client has nothing to correct. They map to 422 carrying the detail instead.

    ``SpecKeyError`` is caught ahead of the malformed-input clauses on purpose:
    it subclasses ``ValueError``, and "that key is taken" is a conflict (409),
    not a parse failure.
    """
    try:
        yield
    except SpecNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SpecKeyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (SpecIdMismatchError, SpecUnreadableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except SpecGateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        # Hand back pydantic's own error list, the same shape FastAPI returns for
        # a bad request body, so a client parses one format either way.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=jsonable_encoder(exc.errors()),
        ) from exc
    except SpecParseError as exc:
        detail: dict[str, object] = {"msg": str(exc), "type": "spec_md_parse_error"}
        if exc.line is not None:
            detail["line"] = exc.line
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=[detail]
        ) from exc
    except yaml.YAMLError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"msg": f"manifest is not valid YAML: {exc}", "type": "yaml_error"}],
        ) from exc


def _require_epic(board: BoardService, epic_id: uuid.UUID | None) -> None:
    """A spec's epic is one of the caller's board's: another workspace's is refused as none."""
    if epic_id is None:
        return
    try:
        board.get_epic(epic_id)
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


def resolve_spec_ref(spec_id: str) -> uuid.UUID:
    """Resolve a ``{spec_id}`` path segment to the engine's deterministic uuid.

    Accepts either form a client can be holding:

    * the uuid itself, as every other SCF path param takes; or
    * the human key (``SPEC-1``, ``MOD-893``), which is what ``POST /spec/specs``
      returns as the manifest's ``id`` — so the identifier the create call hands
      back is directly usable on the read.

    Resolution is pure derivation (``uuid5(SPEC_NAMESPACE, key)``), not a lookup:
    a syntactically valid key for a spec that does not exist still resolves here
    and 404s at the engine, which keeps "malformed identifier" (422) and "no such
    spec" (404) as distinct answers.
    """
    try:
        return uuid.UUID(spec_id)
    except ValueError:
        pass
    if is_spec_key(spec_id):
        return spec_id_for_key(spec_id)
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"{spec_id!r} is neither a spec uuid nor a spec key; expected a UUID "
            "or <PREFIX>-<number> (e.g. 'SPEC-1')"
        ),
    )


#: A ``{spec_id}`` path param, resolved from either the uuid or the human key.
SpecRef = Annotated[uuid.UUID, Depends(resolve_spec_ref)]


def _record_version(
    engine: FileSpecEngine,
    db: DbSession,
    principal: Principal,
    manifest: SpecManifest,
) -> SpecVersion:
    """Snapshot ``manifest`` (+ its rendered serializations) as the next version.

    Called after every successful save (``spec_create`` / ``write_manifest`` /
    ``write_spec_markdown`` / ``write_spec_manifest_yaml``); reads back the
    just-persisted ``spec.md``/``manifest.yaml`` (always in sync post-save)
    rather than re-rendering them independently, so the recorded snapshot is
    byte-identical to what a reader of the engine sees right now.
    """
    spec_id = spec_id_for_key(manifest.id)
    spec_md = engine.read_spec_md(spec_id)
    manifest_yaml = engine.read_manifest_yaml(spec_id)
    return spec_version_service.record_version(
        db,
        workspace_id=principal.workspace_id,
        manifest=manifest,
        spec_md=spec_md,
        manifest_yaml=manifest_yaml,
        created_by=principal.user_id,
    )


class ConstitutionInitRequest(BaseModel):
    """Body for ``POST /spec/constitution``."""

    project_id: uuid.UUID
    principles: list[str] | None = None


class SpecCreateRequest(BaseModel):
    """Body for ``POST /spec/specs``."""

    epic_id: uuid.UUID
    name: str
    requirements: list[Requirement] = Field(default_factory=list)
    #: Optional client-supplied spec key (``MOD-893``). Omitted, SCF allocates
    #: the next ``SPEC-<n>``. Supplying it lets a team whose work is already
    #: numbered in another tracker keep that identifier as the spec id, instead
    #: of carrying two schemes and mapping between them by hand.
    key: str | None = Field(
        default=None,
        pattern=r"^[A-Z][A-Z0-9]*-\d+$",
        examples=["MOD-893"],
        description=(
            "Spec key to create under, as <PREFIX>-<number>: an upper-case letter, "
            "more upper-case letters or digits, a hyphen, then digits only (MOD-893, "
            "not PM-1282D). Defaults to the next SCF-allocated SPEC-<n>. 409 if "
            "already in use."
        ),
    )

    @field_validator("key", mode="before")
    @classmethod
    def _key_is_a_spec_key(cls, key: object) -> object:
        # Before the pattern check, so the 422 says what a key is, not a regex (#647).
        if isinstance(key, str) and not is_spec_key(key):
            raise ValueError(
                f"{key!r} is not a spec key: expected <PREFIX>-<number>, an upper-case "
                "letter, more upper-case letters or digits, a hyphen, then digits only "
                "(e.g. 'MOD-893')"
            )
        return key


class TextContent(BaseModel):
    """Body for the ``spec.md`` / ``manifest.yaml`` write endpoints."""

    content: str


class SpecReviewRequest(BaseModel):
    """Body for the reject / request-changes review endpoints."""

    note: str = ""


class SpecApproveRequest(BaseModel):
    """Optional body for ``POST /spec/specs/{id}/approve``."""

    #: The facts the person had on the screen (#775). Left out, SCF records those it would
    #: have shown.
    fact_ids: list[uuid.UUID] | None = Field(default=None, max_length=MAX_FACTS)


async def read_document_body(request: Request) -> str:
    """The document to write, from either a raw body or the JSON wrapper.

    The matching GET returns the document as ``text/plain``, so the obvious
    thing — pipe a GET into a PUT — has to work:

        curl .../manifest > manifest.yaml
        curl -X PUT -H 'Content-Type: text/plain' --data-binary @manifest.yaml .../manifest

    It previously did not: the PUT accepted only ``{"content": "<document>"}``,
    so round-tripping needed a JSON-wrapping step in between. Any non-JSON
    content type is now taken as the document itself; ``application/json`` keeps
    the wrapper for clients that prefer it.
    """
    raw = await request.body()
    media_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()

    if media_type == "application/json":
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=[{"msg": f"body is not valid JSON: {exc}", "type": "json_invalid"}],
            ) from exc
        try:
            return TextContent.model_validate(payload).content
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=jsonable_encoder(exc.errors()),
            ) from exc

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"msg": "body must be UTF-8 text", "type": "encoding_error"}],
        ) from exc


#: A spec document supplied as a raw body or as ``{"content": ...}``.
DocumentBody = Annotated[str, Depends(read_document_body)]


class DraftSpecRequest(BaseModel):
    """Body for ``POST /spec/draft`` (BYOK AI spec drafting; draft-only)."""

    goal: str = Field(min_length=1, description="One-line engineering goal to draft a spec for.")
    epic_id: uuid.UUID | None = None
    #: Optional project whose constitution seeds the spec-authoring prompt.
    project_id: uuid.UUID | None = None


# --------------------------------------------------------------------------- #
# Routes                                                                      #
# --------------------------------------------------------------------------- #


@router.post(
    "/constitution",
    response_model=Constitution,
    status_code=status.HTTP_201_CREATED,
    dependencies=[WriteGate],
)
def constitution_init(
    engine: EngineDep,
    request: ConstitutionInitRequest,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> Constitution:
    """Initialise a project constitution."""
    if in_workspace(db, Project, request.project_id, principal.workspace_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")
    return engine.constitution_init(request.project_id, request.principles)


@router.post(
    "/specs",
    response_model=SpecManifest,
    status_code=status.HTTP_201_CREATED,
    dependencies=[WriteGate],
)
def spec_create(
    engine: EngineDep,
    request: SpecCreateRequest,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
    board: BoardServiceDep,
) -> SpecManifest:
    """Create a draft spec for an epic (recorded as version 1).

    The returned manifest's ``id`` is the spec key, and that key addresses the
    spec on every ``/spec/specs/{spec_id}`` route — so the identifier this call
    hands back can be fed straight back in.
    """
    _require_epic(board, request.epic_id)
    with _spec_errors():
        manifest = engine.spec_create(
            request.epic_id, request.name, request.requirements, key=request.key
        )
    _record_version(engine, db, principal, manifest)
    return manifest


@router.get("/specs", response_model=list[SpecManifest], dependencies=[ReadGate])
def list_specs(
    engine: EngineDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SpecManifest]:
    """One page of the caller's workspace's specs, in spec-directory order."""
    with _spec_errors():
        return engine.list_specs()[offset : offset + limit]


@router.get("/specs/{spec_id}", response_model=SpecManifest, dependencies=[ReadGate])
def read_manifest(engine: EngineDep, spec_id: SpecRef) -> SpecManifest:
    """Read a spec manifest by its deterministic uuid."""
    with _spec_errors():
        return engine.read_manifest(spec_id)


@router.put("/specs/{spec_id}", response_model=SpecManifest, dependencies=[WriteGate])
def write_manifest(
    engine: EngineDep,
    spec_id: SpecRef,
    manifest: SpecManifest,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
    board: BoardServiceDep,
) -> SpecManifest:
    """Persist (create or update) a spec manifest; records a new version.

    The stored status is kept (statuses move only through the transition
    routes), an edit to an approved spec returns it to ``draft``, and a body
    whose ``id`` names another spec is a 422.
    """
    _require_epic(board, manifest.epic_id)
    with _spec_errors():
        updated = engine.edit_manifest(manifest, spec_id)
    _record_version(engine, db, principal, updated)
    return updated


@router.get(
    "/specs/{spec_id}/markdown",
    dependencies=[ReadGate],
    response_class=PlainTextResponse,
)
def read_spec_markdown(engine: EngineDep, spec_id: SpecRef) -> PlainTextResponse:
    """Read the spec's ``spec.md`` prose serialization (always kept in sync)."""
    with _spec_errors():
        text = engine.read_spec_md(spec_id)
    return PlainTextResponse(text)


@router.put("/specs/{spec_id}/markdown", response_model=SpecManifest, dependencies=[WriteGate])
def write_spec_markdown(
    engine: EngineDep,
    spec_id: SpecRef,
    body: DocumentBody,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> SpecManifest:
    """Save a spec edited as ``spec.md`` prose; re-renders ``manifest.yaml`` to match.

    The spec being edited must already exist at ``spec_id`` (404 otherwise),
    and the frontmatter id must name it (422 otherwise). Status follows
    ``PUT /spec/specs/{spec_id}``. Records a new version on success.
    """
    with _spec_errors():
        engine.read_manifest(spec_id)
        updated = engine.save_spec_md(body, spec_id)
    _record_version(engine, db, principal, updated)
    return updated


@router.get(
    "/specs/{spec_id}/manifest",
    dependencies=[ReadGate],
    response_class=PlainTextResponse,
)
def read_spec_manifest_yaml(engine: EngineDep, spec_id: SpecRef) -> PlainTextResponse:
    """Read the spec's ``manifest.yaml`` serialization (always kept in sync)."""
    with _spec_errors():
        text = engine.read_manifest_yaml(spec_id)
    return PlainTextResponse(text)


@router.put("/specs/{spec_id}/manifest", response_model=SpecManifest, dependencies=[WriteGate])
def write_spec_manifest_yaml(
    engine: EngineDep,
    spec_id: SpecRef,
    body: DocumentBody,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> SpecManifest:
    """Save a spec edited as ``manifest.yaml``; re-renders ``spec.md`` to match.

    Unlike the markdown endpoint, this may also *create* a new spec (as
    ``draft``). The YAML's own id must name ``spec_id`` (422 otherwise), and
    status follows ``PUT /spec/specs/{spec_id}``. Records a new version on
    success.
    """
    with _spec_errors():
        updated = engine.save_manifest_yaml(body, spec_id)
    _record_version(engine, db, principal, updated)
    return updated


@router.get(
    "/constitution/{project_id}",
    response_model=Constitution,
    dependencies=[ReadGate],
)
def read_constitution(engine: EngineDep, project_id: uuid.UUID) -> Constitution:
    """Read a project's constitution; 404 if it was never initialised."""
    constitution = engine.read_constitution(project_id)
    if constitution is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="constitution not found")
    return constitution


@router.post("/specs/{spec_id}/clarify", response_model=SpecManifest, dependencies=[WriteGate])
def spec_clarify(engine: EngineDep, spec_id: SpecRef) -> SpecManifest:
    """Add a question template for a person to answer; moves the spec to ``clarifying``.

    A fixed template: no model reads the spec. A spec that already has open
    questions keeps them.
    """
    with _spec_errors():
        return engine.spec_clarify(spec_id)


@router.post("/specs/{spec_id}/plan", response_model=SpecManifest, dependencies=[WriteGate])
def spec_plan(engine: EngineDep, spec_id: SpecRef) -> SpecManifest:
    """Write a plan template and a placeholder ADR for a person to fill in.

    A fixed template: no model reads the spec or its repositories. A spec that
    already has decisions keeps them.
    """
    with _spec_errors():
        return engine.spec_plan(spec_id)


@router.post("/specs/{spec_id}/approve", response_model=SpecManifest, dependencies=[DecideGate])
def approve_spec(
    engine: EngineDep,
    spec_id: SpecRef,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
    body: SpecApproveRequest | None = None,
) -> SpecManifest:
    """Approve a spec (the human gate); moves it to ``approved``.

    The world-model facts it rests on are recorded with the approval, which stands also when
    that fails (#775). 422 for a ``fact_ids`` entry that is no fact of this workspace.

    403 if the caller saved the latest version and requesters cannot decide
    their own requests in this workspace.
    409 naming what is missing when the spec has no repositories or no
    acceptance criteria: its tasks would have nothing to run against or verify.
    409 too while an ADR holds TODO text or a question has no answer from a person
    (#645), naming the ADR or question.
    409 too naming each of its ``repos`` that is not a repository registered and
    active in the workspace (#682): no run could resolve it.
    """
    with _spec_errors():
        manifest = engine.read_manifest(spec_id)
        if (
            principal.user_id is not None
            and spec_version_service.latest_author(
                db, workspace_id=principal.workspace_id, spec_id=spec_id
            )
            == principal.user_id
            and not approval_settings(db, principal.workspace_id).requester_may_decide
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "you saved this spec's latest version, so another member must approve it "
                    "(a workspace admin can let requesters decide their own requests in the "
                    "approval settings)"
                ),
            )
        unregistered = [
            r for r in manifest.repos if not repo_connected(db, principal.workspace_id, r)
        ]
        if unregistered:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"spec cannot be approved: {', '.join(unregistered)} "
                    f"{'is' if len(unregistered) == 1 else 'are'} not a repository registered "
                    "in this workspace; register it with POST /integration/repositories"
                ),
            )
        with SpecApproval(db, principal.workspace_id) as approval:
            try:
                approval.begin(
                    spec_id,
                    actor=str(principal.user_id),
                    fact_ids=body.fact_ids if body is not None else None,
                    approved_before=manifest.status not in REVIEWABLE_STATUSES,
                )
            except UnknownFactsError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
                ) from exc
            approved = engine.approve_spec(spec_id)
            approval.approved = True
        return approved


@router.get("/specs/{spec_id}/facts", response_model=SpecFacts, dependencies=[ReadGate])
def read_spec_facts(
    engine: EngineDep,
    spec_id: SpecRef,
    db: DbSession,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> SpecFacts:
    """The world-model facts behind this spec's approval, with what each was and is (#775).

    Before it is approved: those an approval would rest on now.
    """
    with _spec_errors():
        manifest = engine.read_manifest(spec_id)
    return facts_behind(
        db,
        workspace_id=principal.workspace_id,
        spec_id=spec_id,
        approved=manifest.status not in REVIEWABLE_STATUSES,
    )


@router.post("/specs/{spec_id}/reject", response_model=SpecManifest, dependencies=[DecideGate])
def reject_spec(engine: EngineDep, spec_id: SpecRef, request: SpecReviewRequest) -> SpecManifest:
    """Reject a spec at the human gate; moves it to ``rejected``.

    Persists the reviewer's note in the manifest. 409 when the spec is already
    past the gate (``approved`` and beyond), mirroring the tasks gate.
    """
    with _spec_errors():
        return engine.reject_spec(spec_id, request.note)


@router.post(
    "/specs/{spec_id}/request-changes", response_model=SpecManifest, dependencies=[DecideGate]
)
def request_changes(
    engine: EngineDep, spec_id: SpecRef, request: SpecReviewRequest
) -> SpecManifest:
    """Request changes on a spec at the human gate; moves it to ``changes_requested``.

    The counterpart of the reject endpoint for the softer review outcome; same
    persistence and 409 gating semantics.
    """
    with _spec_errors():
        return engine.request_changes(spec_id, request.note)


@runtime_checkable
class _TaskEnsurer(Protocol):
    """A board that can hold a task under the id and key it was generated with."""

    def ensure_task(self, data: TaskDTO) -> TaskDTO: ...


def _put_on_board(board: BoardService, tasks: list[TaskDTO]) -> list[TaskDTO]:
    """Put generated ``tasks`` on the caller's board, so they can be run (#449).

    Each lands in its epic's project. An epic that is not on this board is never
    linked to. A task already on the board is left as it is: a person may have
    edited it, and a run may have moved it on.
    """
    if not isinstance(board, _TaskEnsurer):  # pragma: no cover - both shipped boards are
        raise TypeError(f"{type(board).__name__} cannot hold generated tasks")
    placed: list[TaskDTO] = []
    # A dependency already on the board may hold another id than the one generated.
    board_ids: dict[uuid.UUID | None, uuid.UUID | None] = {}
    for task in tasks:
        epic_id, project_id = task.epic_id, None
        if epic_id is not None:
            try:
                project_id = board.get_epic(epic_id).project_id
            except EntityNotFoundError:
                epic_id = None
        depends_on = [board_ids.get(dep) or dep for dep in task.depends_on]
        placed.append(
            board.ensure_task(
                task.model_copy(
                    update={"epic_id": epic_id, "project_id": project_id, "depends_on": depends_on}
                )
            )
        )
        board_ids[task.id] = placed[-1].id
    return placed


@router.post("/specs/{spec_id}/tasks", response_model=list[TaskDTO], dependencies=[WriteGate])
def spec_tasks(engine: EngineDep, board: BoardServiceDep, spec_id: SpecRef) -> list[TaskDTO]:
    """Generate implementation tasks from an approved spec (gated) and put them on the board.

    Returns the board's copy of each task.
    """
    with _spec_errors():
        tasks = engine.spec_tasks(spec_id)
    try:
        return _put_on_board(board, tasks)
    except NoProjectError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.post(
    "/tasks/{task_id}/validate",
    response_model=ValidationReport,
    dependencies=[WriteGate],
)
def validate(engine: EngineDep, task_id: uuid.UUID) -> ValidationReport:
    """Validate a task against its spec (requirement-to-test traceability)."""
    with _spec_errors():
        return engine.validate(task_id)


# --------------------------------------------------------------------------- #
# ss-versioning: spec version history + diff                                  #
# --------------------------------------------------------------------------- #
#
# A version is recorded (see ``_record_version``) on every save through the
# editing endpoints above. These read-only routes list a spec's version
# history and diff any two of its versions — both the raw ``spec.md`` prose
# (line-level) and the structured manifest (id-keyed adds/removes/changes per
# list field). Versions are looked up by ``spec_id`` (the same deterministic
# uuid as everywhere else in this router) + a 1-based ``version_number``.


class SpecVersionSummary(BaseModel):
    """One row of a spec's version history (no snapshot payload)."""

    version_number: int
    name: str
    status: str
    created_at: str
    created_by: uuid.UUID | None = None


class SpecVersionDetail(SpecVersionSummary):
    """A single version's full snapshot."""

    manifest: SpecManifest
    spec_md: str
    manifest_yaml: str


class SpecVersionDiff(BaseModel):
    """The diff between two versions of a spec."""

    from_version: int
    to_version: int
    markdown: list[Any] = Field(default_factory=list)
    manifest: ManifestDiff


def _version_summary(version: SpecVersion) -> SpecVersionSummary:
    return SpecVersionSummary(
        version_number=version.version_number,
        name=version.name,
        status=version.status,
        created_at=version.created_at.isoformat(),
        created_by=version.created_by,
    )


@router.get(
    "/specs/{spec_id}/versions",
    response_model=list[SpecVersionSummary],
    dependencies=[ReadGate],
)
def list_spec_versions(
    spec_id: SpecRef,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: DbSession,
) -> list[SpecVersionSummary]:
    """List a spec's versions, newest first (empty if never saved)."""
    versions = spec_version_service.list_versions(
        db, workspace_id=principal.workspace_id, spec_id=spec_id
    )
    return [_version_summary(v) for v in versions]


def _get_version_or_404(
    db: DbSession, principal: Principal, spec_id: uuid.UUID, version_number: int
) -> SpecVersion:
    version = spec_version_service.get_version(
        db, workspace_id=principal.workspace_id, spec_id=spec_id, version_number=version_number
    )
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"spec version {version_number} not found",
        )
    return version


@router.get(
    "/specs/{spec_id}/versions/{version_number}",
    response_model=SpecVersionDetail,
    dependencies=[ReadGate],
)
def read_spec_version(
    spec_id: SpecRef,
    version_number: int,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: DbSession,
) -> SpecVersionDetail:
    """Read one version's full snapshot (manifest + both serializations)."""
    version = _get_version_or_404(db, principal, spec_id, version_number)
    return SpecVersionDetail(
        **_version_summary(version).model_dump(),
        manifest=SpecManifest.model_validate(version.manifest),
        spec_md=version.spec_md,
        manifest_yaml=version.manifest_yaml,
    )


@router.get(
    "/specs/{spec_id}/versions/{from_version}/diff/{to_version}",
    response_model=SpecVersionDiff,
    dependencies=[ReadGate],
)
def diff_spec_versions(
    spec_id: SpecRef,
    from_version: int,
    to_version: int,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: DbSession,
) -> SpecVersionDiff:
    """Diff two versions of a spec: line-level markdown + structured manifest."""
    older = _get_version_or_404(db, principal, spec_id, from_version)
    newer = _get_version_or_404(db, principal, spec_id, to_version)
    markdown_diff = diff_markdown(older.spec_md, newer.spec_md)
    manifest_diff = diff_manifest(
        SpecManifest.model_validate(older.manifest), SpecManifest.model_validate(newer.manifest)
    )
    return SpecVersionDiff(
        from_version=from_version,
        to_version=to_version,
        markdown=[line.model_dump() for line in markdown_diff],
        manifest=manifest_diff,
    )


# --------------------------------------------------------------------------- #
# ss-draft: BYOK AI spec drafting (POST /spec/draft)                          #
# --------------------------------------------------------------------------- #
#
# Uses the ao-model-router to pick a model for the workspace's BYOK provider,
# resolves the HARD-02 ModelClient (env/vault key) bound to that model, and
# streams a spec.md draft seeded with the project constitution. Draft-only:
# nothing is persisted. The binding is a single overridable dependency so tests
# inject a mocked ModelClient (no live key / network).

#: The Adaptive Orchestration tier used for spec authoring. Drafting a spec is
#: high-leverage work, so it routes to the senior model by default.
_DRAFT_TIER: Tier = "senior"


@dataclass(frozen=True)
class DraftModelBinding:
    """A resolved model client + the router-chosen model for a draft call."""

    client: ModelClient
    model: str


def get_draft_binding(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> DraftModelBinding:
    """Resolve the BYOK model client + router-chosen model for spec drafting.

    The provider comes from the workspace's ``SCF_MODEL_*`` env config; the
    ``ao-model-router`` maps the spec-authoring tier to a concrete model on that
    provider; the HARD-02 client is then resolved with the workspace's BYOK key
    bound to that model. Overridden in tests to inject a mocked client.
    """
    from scf_agent.providers import ModelClientConfig, ModelClientError
    from scf_agent.providers.router import ModelRouter
    from scf_api.auth.service import get_auth_service

    config = ModelClientConfig.from_env()
    if config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "no model provider configured for spec drafting; set SCF_MODEL_PROVIDER "
                "and a BYOK key"
            ),
        )
    model = ModelRouter(provider=config.provider, default_model=config.model).resolve(_DRAFT_TIER)
    try:
        client = get_auth_service().resolve_model_client(principal.workspace_id, model=model)
    except ModelClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return DraftModelBinding(client=client, model=model)


DraftBindingDep = Annotated[DraftModelBinding, Depends(get_draft_binding)]


@router.post("/draft", response_model=SpecDraft, dependencies=[WriteGate])
def draft_spec_endpoint(
    engine: EngineDep, binding: DraftBindingDep, request: DraftSpecRequest
) -> SpecDraft:
    """Draft a ``spec.md`` from a one-line goal via the BYOK model (draft-only).

    Seeds the spec-authoring prompt with the project constitution (when a
    ``project_id`` resolving to one is supplied), streams the draft, and returns
    a parsed :class:`SpecManifest` preview plus token/cost accounting. Nothing is
    persisted — a human refines the draft via the spec-editing endpoints.
    """
    from scf_agent.providers import ModelClientError

    constitution = (
        engine.read_constitution(request.project_id) if request.project_id is not None else None
    )
    try:
        return draft_spec(
            binding.client,
            goal=request.goal,
            model=binding.model,
            constitution=constitution,
            epic_id=request.epic_id,
        )
    except ModelClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


# --------------------------------------------------------------------------- #
# ss-import: external spec import (POST /spec/import)                        #
# --------------------------------------------------------------------------- #
#
# Turns an existing markdown or YAML spec (pasted or uploaded from outside
# SCF) into a spec.md draft — parse/normalize only, no model call. Draft-only
# like ``POST /spec/draft``: nothing is persisted; a human refines the result
# via the normal spec-editing endpoints.


@router.post("/import", response_model=SpecImport, dependencies=[WriteGate])
def import_spec_endpoint(request: SpecImportRequest) -> SpecImport:
    """Import an external markdown/YAML spec as a ``spec.md`` draft (draft-only)."""
    return import_spec(request.content, source_format=request.source_format)


# --------------------------------------------------------------------------- #
# F23 spec-validation dashboard: GET /projects/{project_id}/specs             #
# --------------------------------------------------------------------------- #
#
# The web dashboard's degraded "Live specs are unavailable" state exists
# because this route has never been implemented. It projects the F23
# dashboard shape {project_id, constitution, specs[]}: each spec is its
# FileSpecEngine manifest enriched with its latest (F23 traceability
# projection) validation report. A project's specs are discovered via the
# board's epics (``epic.spec_id`` -> the engine's deterministic spec uuid) --
# the only place an epic/spec is linked back to a project today.


class SpecOverview(SpecManifest):
    """A spec manifest enriched with its latest validation report (dashboard row)."""

    validation: ValidationReport | None = None


class SpecDashboard(BaseModel):
    """The spec-validation dashboard projection for a project."""

    project_id: uuid.UUID
    constitution: Constitution | None = None
    specs: list[SpecOverview] = Field(default_factory=list)


#: A distinct router (no ``/spec`` prefix) for the project-scoped dashboard read.
project_router = APIRouter(tags=["spec"], dependencies=[Depends(get_current_principal)])


@project_router.get(
    "/projects/{project_id}/specs",
    response_model=SpecDashboard,
    dependencies=[ReadGate],
)
def project_spec_overview(
    project_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    engine: EngineDep,
    board: BoardServiceDep,
    db: DbSession,
) -> SpecDashboard:
    """The F23 spec-validation dashboard projection for a project.

    404s when the project does not exist in the caller's workspace (no
    existence leak beyond that); a project with no linked specs yet returns an
    empty ``specs`` list rather than 404.
    """
    project = db.get(Project, project_id)
    if project is None or project.workspace_id != principal.workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")

    epics = board.list_epics(BoardFilter(project_id=project_id))
    seen: set[uuid.UUID] = set()
    spec_ids: list[uuid.UUID] = []
    for epic in epics:
        if epic.spec_id is not None and epic.spec_id not in seen:
            seen.add(epic.spec_id)
            spec_ids.append(epic.spec_id)

    specs: list[SpecOverview] = []
    for spec_id in spec_ids:
        try:
            manifest = engine.read_manifest(spec_id)
        except (SpecNotFoundError, SpecUnreadableError):
            continue
        validation = engine.latest_validation(spec_id)
        specs.append(SpecOverview(**manifest.model_dump(), validation=validation))

    constitution = engine.read_constitution(project_id)
    return SpecDashboard(project_id=project_id, constitution=constitution, specs=specs)


__all__ = [
    "ConstitutionInitRequest",
    "SpecCreateRequest",
    "SpecDashboard",
    "SpecEngineRegistry",
    "SpecImport",
    "SpecImportRequest",
    "SpecOverview",
    "SpecVersionDetail",
    "SpecVersionDiff",
    "SpecVersionSummary",
    "TextContent",
    "get_spec_engine",
    "get_spec_registry",
    "project_router",
    "router",
]
