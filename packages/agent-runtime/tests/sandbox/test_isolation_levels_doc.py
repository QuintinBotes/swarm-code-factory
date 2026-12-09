"""The published isolation levels agree with the escape suite and CI (#185)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from _containment import ATTEMPT_CLASSES, CLASS_IDS

from scf_contracts import CONTAINER_BACKED_KINDS, SandboxKind
from scf_contracts.env import getenv

REPO = Path(__file__).resolve().parents[4]
LEVELS = REPO / "docs" / "security" / "evidence" / "isolation-levels.yaml"
DOC = REPO / "docs" / "security" / "isolation-levels.md"
CI = REPO / ".github" / "workflows" / "ci.yml"
VALUES = {"contained", "not_contained", "not_tested"}
#: The pytest marker that selects each tier's real-runtime layer.
MARKER = {"container": "docker", "gvisor": "gvisor", "microvm": "firecracker"}


def _tiers() -> dict[str, Any]:
    return yaml.safe_load(LEVELS.read_text())["tiers"]


def render_table(tiers: dict[str, Any]) -> str:
    names = list(tiers)
    lines = [
        "| Attempt class | Item | " + " | ".join(f"`{t}`" for t in names) + " |",
        "|---|---|" + "---|" * len(names),
    ]
    for c in ATTEMPT_CLASSES:
        cells = " | ".join(tiers[t]["classes"][c.id] for t in names)
        lines.append(f"| `{c.id}` | {c.item} | {cells} |")
    return "\n".join(lines) + "\n"


def test_every_tier_lists_exactly_the_declared_classes() -> None:
    tiers = _tiers()
    assert set(tiers) == {k.value for k in SandboxKind}
    for name, tier in tiers.items():
        assert tuple(tier["classes"]) == CLASS_IDS, name
        assert set(tier["classes"].values()) <= VALUES, name


def test_worktree_is_recorded_as_no_boundary() -> None:
    worktree = _tiers()["worktree"]
    assert worktree["boundary"] == "none"
    assert "contained" not in worktree["classes"].values()


def test_container_backed_tiers_match_the_suite_expectation() -> None:
    """The suite expects containment of every class, so a container-backed tier is never
    recorded not_contained, and contained only with a CI job that runs its real layer."""
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    for kind in CONTAINER_BACKED_KINDS:
        tier = _tiers()[kind.value]
        values = set(tier["classes"].values())
        assert "not_contained" not in values, kind
        if "contained" not in values:
            continue
        job = jobs[tier["evidence"]]
        assert str(getenv("FORGE_SANDBOX_DOCKER_TESTS", environ=job.get("env", {}))) == "1", kind
        runs = " ".join(str(step.get("run", "")) for step in job["steps"])
        assert f"-m {MARKER[kind.value]}" in runs, kind
        assert "packages/agent-runtime/tests/sandbox" in runs, kind


def test_the_published_table_matches_the_file() -> None:
    assert render_table(_tiers()) in DOC.read_text()
