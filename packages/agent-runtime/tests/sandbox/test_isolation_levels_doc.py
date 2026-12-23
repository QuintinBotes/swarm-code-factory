"""The published isolation levels agree with the escape suite and CI (#185, #243)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from _containment import ATTEMPT_CLASSES, BACKENDS, classes_for

from scf_contracts import CONTAINER_BACKED_KINDS, SandboxKind
from scf_contracts.env import getenv

REPO = Path(__file__).resolve().parents[4]
LEVELS = REPO / "docs" / "security" / "evidence" / "isolation-levels.yaml"
DOC = REPO / "docs" / "security" / "isolation-levels.md"
WORKFLOWS = REPO / ".github" / "workflows"
VALUES = {"contained", "not_contained", "not_tested"}
#: The pytest marker that selects each Docker tier's real-runtime layer.
MARKER = {"container": "docker", "gvisor": "gvisor", "microvm": "firecracker"}
#: Classes a pod has no control of its own for: Kubernetes sets the process limit per node.
NO_POD_CONTROL = {"process_count"}


def _tiers() -> dict[str, Any]:
    return yaml.safe_load(LEVELS.read_text())["tiers"]


def _columns(tiers: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Column heading -> its classes, one per tier and backend."""
    columns = {}
    for name, tier in tiers.items():
        if "classes" in tier:  # host processes: no backend
            columns[f"`{name}`"] = tier["classes"]
        for backend, entry in tier.get("backends", {}).items():
            columns[f"`{name}` ({backend})"] = entry["classes"]
    return columns


def render_table(tiers: dict[str, Any]) -> str:
    columns = _columns(tiers)
    lines = [
        "| Attempt class | Item | " + " | ".join(columns) + " |",
        "|---|---|" + "---|" * len(columns),
    ]
    for c in ATTEMPT_CLASSES:
        cells = " | ".join(classes.get(c.id, "n/a") for classes in columns.values())
        lines.append(f"| `{c.id}` | {c.item} | {cells} |")
    return "\n".join(lines) + "\n"


def test_every_tier_and_backend_lists_exactly_its_declared_classes() -> None:
    tiers = _tiers()
    assert set(tiers) == {k.value for k in SandboxKind}
    assert list(tiers["worktree"]["classes"]) == [c.id for c in ATTEMPT_CLASSES]
    for kind in CONTAINER_BACKED_KINDS:
        backends = tiers[kind.value]["backends"]
        assert set(backends) == set(BACKENDS), kind  # a new backend must be published
        for backend, entry in backends.items():
            assert list(entry["classes"]) == [c.id for c in classes_for(backend)], (kind, backend)
    for column, classes in _columns(tiers).items():
        assert set(classes.values()) <= VALUES, column


def test_worktree_is_recorded_as_no_boundary() -> None:
    worktree = _tiers()["worktree"]
    assert worktree["boundary"] == "none"
    assert "contained" not in worktree["classes"].values()


def _job(workflow: str, job: str) -> tuple[dict[str, Any], str]:
    found = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]
    return found, " ".join(str(step.get("run", "")) for step in found["steps"])


@pytest.mark.parametrize("backend", BACKENDS)
def test_contained_is_claimed_only_with_a_ci_job_that_attempts_it(backend: str) -> None:
    """The suite expects containment of every class a tier has a control for, so only a
    class without one is not_contained; contained needs a job that runs the real layer."""
    for kind in CONTAINER_BACKED_KINDS:
        entry = _tiers()[kind.value]["backends"][backend]
        open_classes = {c for c, value in entry["classes"].items() if value == "not_contained"}
        assert open_classes <= (NO_POD_CONTROL if backend == "kubernetes" else set()), kind
        if "contained" not in entry["classes"].values():
            assert entry["evidence"] is None
            continue
        if backend == "docker":
            job, runs = _job("ci.yml", entry["evidence"])
            assert str(getenv("SCF_SANDBOX_DOCKER_TESTS", environ=job.get("env", {}))) == "1"
            assert f"-m {MARKER[kind.value]}" in runs, kind
            assert "packages/agent-runtime/tests/sandbox" in runs, kind
        else:
            assert kind is SandboxKind.CONTAINER  # kind nodes have no gVisor or Kata
            _, runs = _job("helm-chart.yml", entry["evidence"])
            assert "deploy/helm/tests/e2e" in runs and '-m "kind' in runs
            build = "deploy/e2e/build_images.sh"
            assert build in runs
            # Without this image those tests skip.
            assert "sandbox-python" in (WORKFLOWS.parents[1] / build).read_text()


def test_the_published_table_matches_the_file() -> None:
    assert render_table(_tiers()) in DOC.read_text()
