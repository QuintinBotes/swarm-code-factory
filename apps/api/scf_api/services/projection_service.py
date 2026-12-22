"""F23 composition root: the traceability-projection repository seam.

:func:`build_projection_repository` selects the ``ProjectionRepository`` backend
via ``SCF_PROJECTION_BACKEND`` (default ``memory``), exactly like the sibling
``SCF_BOARD_BACKEND`` / ``SCF_APPROVAL_BACKEND`` seams:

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

For the worker's merge guard (#392), :func:`read_spec` reads a task's spec from the
spec engine (#820), and :func:`spec_criteria` the status of each of its criteria from
the gate's proof, which its tasks' workflow runs recorded (#384). :func:`own_criteria`
says which of them one task's run must prove (#828).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import SpecManifest
from scf_contracts.run_context import CHECKS_KEY, CRITERIA_KEY
from scf_db.models import SpecVersion, Task, WorkflowRun
from scf_db.models.enums import TaskStatus
from scf_spec import (
    InMemoryProjectionRepository,
    ProjectionRepository,
    TraceCell,
    build_criterion_links,
    verdicts_from_proofs,
)
from scf_spec.dashboard_schemas import CriterionProof, EvidenceIndex

__all__ = [
    "RecordedProofEvidence",
    "build_projection_repository",
    "criteria_without_task",
    "own_criteria",
    "read_spec",
    "spec_criteria",
]


def build_projection_repository() -> ProjectionRepository:
    """Return the projection repository selected by ``SCF_PROJECTION_BACKEND``."""
    from scf_api.settings import get_settings

    if get_settings().projection_backend == "db":
        from scf_api.db import get_session_factory
        from scf_api.services.projection_repository_db import (
            SqlAlchemyProjectionRepository,
        )

        return SqlAlchemyProjectionRepository(get_session_factory())
    return InMemoryProjectionRepository()


def read_spec(
    session: Session, workspace_id: uuid.UUID, spec_id: uuid.UUID
) -> tuple[SpecManifest, int]:
    """The spec a task's ``spec_id`` names and its version; raises when it can't be read.

    The manifest is a file in the workspace's spec engine (#820). The version is the
    latest ``spec_version`` snapshot's, ``0`` with none.
    """
    from scf_api.routers.spec import get_spec_registry  # deferred: imports every router

    manifest = get_spec_registry().for_workspace(workspace_id).read_manifest(spec_id)
    version = session.scalar(
        select(func.max(SpecVersion.version_number)).where(
            SpecVersion.workspace_id == workspace_id, SpecVersion.spec_id == spec_id
        )
    )
    return manifest, version or 0


def _criterion_id(raw: Any) -> str:
    """A stored criterion's id; older tasks keep a bare string."""
    return str(raw.get("id") if isinstance(raw, dict) else raw)


def own_criteria(task: Task, spec_ids: list[str]) -> list[str]:
    """The criteria a run of ``task`` must prove (#828): the ones the task carries.

    A task that carries none answers for its whole spec, so no run is let off.
    """
    return list(dict.fromkeys(_criterion_id(c) for c in task.acceptance_criteria or [])) or spec_ids


def criteria_without_task(session: Session, task: Task, spec_ids: list[str]) -> list[str]:
    """The criteria of ``task``'s spec that no task will prove; a cancelled one will not."""
    carried = set(own_criteria(task, spec_ids))
    for criteria in session.scalars(
        select(Task.acceptance_criteria).where(
            Task.workspace_id == task.workspace_id,
            Task.spec_id == task.spec_id,
            Task.status != TaskStatus.CANCELLED,
        )
    ):
        carried.update(_criterion_id(c) for c in criteria or [])
    return [cid for cid in spec_ids if cid not in carried]


class RecordedProofEvidence:
    """The gate's latest proof of each of a spec's criteria, as its runs recorded it.

    Reads the ``criteria`` each check attempt of the spec's tasks' workflow runs
    recorded (#384), oldest first, so a later proof replaces an earlier one. A
    criterion waiting for a person has no gate proof. Each proof's commit is the
    criterion's diff ref, so the merge guard can tell which commit it proves.
    """

    def __init__(self, session_factory: sessionmaker[Session], workspace_id: uuid.UUID) -> None:
        self._factory = session_factory
        self._workspace_id = workspace_id

    def evidence_for_spec(self, spec_id: str) -> EvidenceIndex:
        proofs: dict[str, CriterionProof] = {}
        with self._factory() as session:
            contexts = session.scalars(
                select(WorkflowRun.context)
                .join(Task, Task.id == WorkflowRun.task_id)
                .where(
                    # A spec's id comes from its key, so other workspaces hold it too.
                    Task.workspace_id == self._workspace_id,
                    Task.spec_id == uuid.UUID(spec_id),
                )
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


def spec_criteria(
    session_factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
    manifest: SpecManifest,
    version: int,
) -> list[TraceCell]:
    """Each of the spec's criteria, with its status at ``version`` from its recorded proof."""
    evidence = RecordedProofEvidence(session_factory, workspace_id).evidence_for_spec(str(spec_id))
    return build_criterion_links(
        manifest,
        verdicts_from_proofs(manifest, None, evidence.proofs),
        current_spec_version=version,
        report_spec_version=None,
        evidence=evidence,
    )
