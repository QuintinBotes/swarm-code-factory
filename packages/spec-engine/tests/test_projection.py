"""Projector tests against fakes + the in-memory repository.

Covers AC #1 (one rollup + one link per AC, version bumped), #3/#15 (staleness
lifecycle), #16 (idempotency), #17 (reconcile-from-empty == event-driven). Since
#392 only the gate's own proof validates a criterion; a report's test reference
alone is a claim.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from scf_contracts import (
    AcceptanceCriterion,
    Requirement,
    RequirementTrace,
    SpecManifest,
    ValidationReport,
)
from scf_spec.dashboard_schemas import CellStatus, CriterionProof, EvidenceIndex, SpecHeader
from scf_spec.projection import (
    InMemoryProjectionRepository,
    NoOpEvidencePort,
    TraceabilityProjector,
)


@dataclass
class FakeSpecSource:
    manifests: dict[str, SpecManifest] = field(default_factory=dict)
    versions: dict[str, int] = field(default_factory=dict)
    reports: dict[str, tuple[ValidationReport | None, int | None]] = field(default_factory=dict)
    headers: dict[str, SpecHeader] = field(default_factory=dict)
    project_map: dict[str, list[str]] = field(default_factory=dict)

    def load_manifest(self, spec_id: str) -> SpecManifest:
        return self.manifests[spec_id]

    def current_version(self, spec_id: str) -> int:
        return self.versions.get(spec_id, 1)

    def latest_report(self, spec_id: str) -> tuple[ValidationReport | None, int | None]:
        return self.reports.get(spec_id, (None, None))

    def spec_header(self, spec_id: str) -> SpecHeader:
        return self.headers[spec_id]

    def project_spec_ids(self, project_id: str) -> list[str]:
        return self.project_map.get(project_id, [])


@dataclass
class FakeProofs:
    """The gate proved every criterion at ``version`` on commit ``c1``."""

    version: int
    proven: bool = True

    def evidence_for_spec(self, spec_id: str) -> EvidenceIndex:
        proof = CriterionProof(proven=self.proven, spec_version=self.version, commit="c1")
        return EvidenceIndex(proofs=dict.fromkeys(["A1", "A2", "A3"], proof))


def _manifest() -> SpecManifest:
    return SpecManifest(
        id="SPEC-1",
        name="Customer endpoint",
        requirements=[Requirement(id="R1", text="r1"), Requirement(id="R2", text="r2")],
        acceptance_criteria=[
            AcceptanceCriterion(id="A1", text="a1", req_refs=["R1"]),
            AcceptanceCriterion(id="A2", text="a2", req_refs=["R1"]),
            AcceptanceCriterion(id="A3", text="a3", req_refs=["R2"]),
        ],
    )


def _report(*, version: int, satisfied: bool) -> ValidationReport:
    return ValidationReport(
        task_id="TASK-1",
        spec_id="SPEC-1",
        passed=satisfied,
        traceability=[
            RequirementTrace(
                requirement_id="R1",
                acceptance_criteria_ids=["A1", "A2"],
                task_refs=["SPEC-1-T1"],
                test_refs=["t::a1", "t::a2"],
                satisfied=satisfied,
            ),
            RequirementTrace(
                requirement_id="R2",
                acceptance_criteria_ids=["A3"],
                task_refs=["SPEC-1-T2"],
                test_refs=["t::a3"],
                satisfied=satisfied,
            ),
        ],
    )


def _header() -> SpecHeader:
    return SpecHeader(
        spec_id="spec-uuid",
        workspace_id="ws-1",
        project_id="proj-1",
        spec_key="SPEC-1",
        spec_name="Customer endpoint",
        spec_status="validated",
        epic_id=None,
    )


def _source(*, version: int, report_version: int | None, satisfied: bool) -> FakeSpecSource:
    report = _report(version=report_version, satisfied=satisfied) if report_version else None
    return FakeSpecSource(
        manifests={"spec-uuid": _manifest()},
        versions={"spec-uuid": version},
        reports={"spec-uuid": (report, report_version)},
        headers={"spec-uuid": _header()},
        project_map={"proj-1": ["spec-uuid"]},
    )


def test_refresh_writes_one_row_per_ac_and_bumps_version() -> None:
    repo = InMemoryProjectionRepository()
    projector = TraceabilityProjector(
        _source(version=1, report_version=1, satisfied=True), FakeProofs(version=1), repo
    )
    new_version = projector.refresh_spec("spec-uuid")
    assert new_version == 1
    assert len(repo.get_links("spec-uuid")) == 3  # one per AC
    rollup = repo.get_rollup("spec-uuid")
    assert rollup is not None
    assert rollup.total_criteria == 3
    assert rollup.validated_criteria == 3


def test_refresh_is_idempotent_except_version() -> None:
    repo = InMemoryProjectionRepository()
    projector = TraceabilityProjector(
        _source(version=1, report_version=1, satisfied=True), FakeProofs(version=1), repo
    )
    projector.refresh_spec("spec-uuid")
    first = repo.get_rollup("spec-uuid")
    first_links = repo.get_links("spec-uuid")
    v2 = projector.refresh_spec("spec-uuid")
    second = repo.get_rollup("spec-uuid")
    second_links = repo.get_links("spec-uuid")
    assert v2 == 2  # version increments
    assert first == second  # content identical (records carry no version/timestamp)
    assert first_links == second_links


def test_staleness_lifecycle() -> None:
    repo = InMemoryProjectionRepository()
    # Proven at v2, but the spec has advanced to v3 -> stale.
    projector = TraceabilityProjector(
        _source(version=3, report_version=3, satisfied=True), FakeProofs(version=2), repo
    )
    projector.refresh_spec("spec-uuid")
    rollup = repo.get_rollup("spec-uuid")
    assert rollup.stale_criteria == 3
    assert all(link.status is CellStatus.STALE for link in repo.get_links("spec-uuid"))

    # Proven again at v3 -> cells clear to validated, stale count drops (AC #15).
    projector_fresh = TraceabilityProjector(
        _source(version=3, report_version=3, satisfied=True), FakeProofs(version=3), repo
    )
    projector_fresh.refresh_spec("spec-uuid")
    rollup = repo.get_rollup("spec-uuid")
    assert rollup.stale_criteria == 0
    assert all(link.status is CellStatus.VALIDATED for link in repo.get_links("spec-uuid"))


def test_failed_proof_classifies_failed() -> None:
    repo = InMemoryProjectionRepository()
    projector = TraceabilityProjector(
        _source(version=1, report_version=1, satisfied=True),
        FakeProofs(version=1, proven=False),
        repo,
    )
    projector.refresh_spec("spec-uuid")
    rollup = repo.get_rollup("spec-uuid")
    # The latest proof failed -> failed, whatever the report says.
    assert rollup.failed_criteria == 3
    assert rollup.validation_status.value == "failing"


def test_reconcile_from_empty_equals_event_driven() -> None:
    # Event-driven path (one repo) vs reconcile-from-empty (fresh repo): identical.
    source = _source(version=2, report_version=2, satisfied=True)
    proofs = FakeProofs(version=1)

    event_repo = InMemoryProjectionRepository()
    TraceabilityProjector(source, proofs, event_repo).refresh_spec("spec-uuid")

    reconcile_repo = InMemoryProjectionRepository()
    count = TraceabilityProjector(source, proofs, reconcile_repo).reconcile_project("proj-1")

    assert count == 1
    assert event_repo.get_rollup("spec-uuid") == reconcile_repo.get_rollup("spec-uuid")
    assert event_repo.get_links("spec-uuid") == reconcile_repo.get_links("spec-uuid")


def test_uncovered_when_no_report() -> None:
    repo = InMemoryProjectionRepository()
    projector = TraceabilityProjector(
        _source(version=1, report_version=None, satisfied=False), NoOpEvidencePort(), repo
    )
    projector.refresh_spec("spec-uuid")
    rollup = repo.get_rollup("spec-uuid")
    assert rollup.uncovered_criteria == 3
    assert rollup.validation_status.value == "none"


def test_a_test_reference_without_a_proof_is_only_a_claim() -> None:
    """#392: a satisfied structural report validates nothing; the cells are claimed."""
    repo = InMemoryProjectionRepository()
    projector = TraceabilityProjector(
        _source(version=1, report_version=1, satisfied=True), NoOpEvidencePort(), repo
    )
    projector.refresh_spec("spec-uuid")
    rollup = repo.get_rollup("spec-uuid")
    assert rollup is not None
    assert (rollup.claimed_criteria, rollup.validated_criteria) == (3, 0)
    assert rollup.validation_status.value == "none"
    assert {link.status for link in repo.get_links("spec-uuid")} == {CellStatus.CLAIMED}
