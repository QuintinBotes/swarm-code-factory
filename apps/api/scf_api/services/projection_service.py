"""F23 composition root: the traceability-projection repository seam.

:func:`build_projection_repository` selects the ``ProjectionRepository`` backend
via ``FORGE_PROJECTION_BACKEND`` (default ``memory``), exactly like the sibling
``FORGE_BOARD_BACKEND`` / ``FORGE_APPROVAL_BACKEND`` seams:

* ``memory`` (default) -> the hermetic
  :class:`~scf_spec.projection.InMemoryProjectionRepository` (the unit-test
  default; no Postgres, so every existing spec-engine test stays green untouched);
* ``db`` -> the durable
  :class:`~scf_api.services.projection_repository_db.SqlAlchemyProjectionRepository`
  bound to the shared session factory.

Both satisfy the same ``ProjectionRepository`` protocol, so the swap is
behaviour-preserving: the ``TraceabilityProjector`` / ``DashboardService`` read
and write through the port and never learn which backend they got. The DB
repository's import is deferred so the default path never opens a connection.

The database-backed spec source and evidence ports (#392) read a spec from its
``spec_document`` row and the gate's criterion proof from the check attempts its
tasks' workflow runs recorded (#384). :func:`refresh_spec_projection` rebuilds a
spec's rollup from them; the worker calls it when a run records its proof.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import SpecManifest, ValidationReport
from scf_contracts.run_context import CHECKS_KEY, CRITERIA_KEY
from scf_db.models import SpecDocument, SpecVersion, Task, WorkflowRun
from scf_spec import (
    InMemoryProjectionRepository,
    ProjectionRepository,
    TraceabilityProjector,
    build_validation_report,
    generate_tasks,
)
from scf_spec.dashboard_schemas import CriterionProof, EvidenceIndex, SpecHeader

__all__ = [
    "RecordedProofEvidence",
    "SqlAlchemySpecSource",
    "build_projection_repository",
    "refresh_spec_projection",
]


def build_projection_repository() -> ProjectionRepository:
    """Return the projection repository selected by ``FORGE_PROJECTION_BACKEND``."""
    from scf_api.settings import get_settings

    if get_settings().projection_backend == "db":
        from scf_api.db import get_session_factory
        from scf_api.services.projection_repository_db import (
            SqlAlchemyProjectionRepository,
        )

        return SqlAlchemyProjectionRepository(get_session_factory())
    return InMemoryProjectionRepository()


class SqlAlchemySpecSource:
    """The projector's spec source over ``spec_document`` rows (#392).

    The current version is the spec's latest ``spec_version`` snapshot (``0`` with
    none). The report is the spec's structural traceability, as ``validate()``
    builds it with no recorded checks: it only ever claims a criterion.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._factory = session_factory

    def _document(self, session: Session, spec_id: str) -> SpecDocument:
        document = session.get(SpecDocument, uuid.UUID(spec_id))
        if document is None:
            raise LookupError(f"spec {spec_id} does not exist")
        return document

    def load_manifest(self, spec_id: str) -> SpecManifest:
        with self._factory() as session:
            document = self._document(session, spec_id)
            if document.manifest:
                return SpecManifest.model_validate(document.manifest)
            return SpecManifest(
                id=document.spec_key,
                name=document.name,
                requirements=document.requirements,
                acceptance_criteria=document.acceptance_criteria,
            )

    def current_version(self, spec_id: str) -> int:
        with self._factory() as session:
            document = self._document(session, spec_id)
            latest = session.scalar(
                select(func.max(SpecVersion.version_number)).where(
                    SpecVersion.workspace_id == document.workspace_id,
                    SpecVersion.spec_key == document.spec_key,
                )
            )
            return int(latest or 0)

    def latest_report(self, spec_id: str) -> tuple[ValidationReport | None, int | None]:
        manifest = self.load_manifest(spec_id)
        tasks = generate_tasks(manifest)
        if not tasks:
            return None, None
        report = build_validation_report(manifest=manifest, task=tasks[-1], tasks=tasks)
        return report, self.current_version(spec_id)

    def spec_header(self, spec_id: str) -> SpecHeader:
        with self._factory() as session:
            document = self._document(session, spec_id)
            return SpecHeader(
                spec_id=str(document.id),
                workspace_id=str(document.workspace_id),
                project_id=str(document.project_id),
                spec_key=document.spec_key,
                spec_name=document.name,
                spec_status=str(document.status),
                epic_id=str(document.epic_id) if document.epic_id else None,
            )

    def project_spec_ids(self, project_id: str) -> list[str]:
        with self._factory() as session:
            ids = session.scalars(
                select(SpecDocument.id).where(SpecDocument.project_id == uuid.UUID(project_id))
            )
            return [str(i) for i in ids]


class RecordedProofEvidence:
    """The gate's latest proof of each of a spec's criteria, as its runs recorded it.

    Reads the ``criteria`` each check attempt of the spec's tasks' workflow runs
    recorded (#384), oldest first, so a later proof replaces an earlier one. A
    criterion waiting for a person has no gate proof. Each proof's commit is the
    criterion's diff ref, so the merge guard can tell which commit it proves.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._factory = session_factory

    def evidence_for_spec(self, spec_id: str) -> EvidenceIndex:
        proofs: dict[str, CriterionProof] = {}
        with self._factory() as session:
            contexts = session.scalars(
                select(WorkflowRun.context)
                .join(Task, Task.id == WorkflowRun.task_id)
                .where(Task.spec_id == uuid.UUID(spec_id))
                .order_by(WorkflowRun.created_at, WorkflowRun.id)
            )
            for context in contexts:
                attempts = sorted(context.get(CHECKS_KEY) or [], key=lambda a: a.get("attempt", 0))
                for attempt in attempts:
                    for record in attempt.get(CRITERIA_KEY) or []:
                        if record.get("verdict") not in ("proven", "unproven"):
                            proofs.pop(str(record.get("id")), None)
                            continue
                        proofs[str(record["id"])] = CriterionProof(
                            proven=record["verdict"] == "proven",
                            spec_version=int(attempt.get("spec_version") or 0),
                            commit=str(attempt.get("head_commit") or ""),
                            tests=tuple(record.get("tests") or ()),
                        )
        return EvidenceIndex(
            proofs=proofs,
            test_refs={cid: list(p.tests) for cid, p in proofs.items()},
            diff_refs={cid: [p.commit] for cid, p in proofs.items()},
        )


def refresh_spec_projection(session_factory: sessionmaker[Session], spec_id: uuid.UUID) -> int:
    """Rebuild ``spec_id``'s rollup and criterion rows from its recorded proof (#392)."""
    from scf_api.services.projection_repository_db import SqlAlchemyProjectionRepository

    projector = TraceabilityProjector(
        SqlAlchemySpecSource(session_factory),
        RecordedProofEvidence(session_factory),
        SqlAlchemyProjectionRepository(session_factory),
    )
    return projector.refresh_spec(str(spec_id))
