"""PT-02 standing evidence: the shipped default tier is a boundary the suite proves (#190)."""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path

import pytest
import yaml

from scf_agent.sandbox.selection import resolve_sandbox_settings
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import SANDBOX_KIND_RANK, SandboxKind

REPO = Path(__file__).resolve().parents[2]
LEVELS = REPO / "docs" / "security" / "evidence" / "isolation-levels.yaml"
sys.path.insert(0, str(REPO / "packages" / "agent-runtime" / "tests" / "sandbox"))
from _containment import ATTEMPT_CLASSES  # noqa: E402
from rename_env_prefix import without_fallbacks  # noqa: E402

pytestmark = pytest.mark.security


def _shipped_kinds() -> dict[str, str]:
    """The tier each shipped configuration selects when the operator sets nothing."""
    kinds = {
        "SandboxSettings()": SandboxSettings().kind.value,
        "SandboxSettings.from_env({})": SandboxSettings.from_env({}).kind.value,
    }
    for compose in ("docker-compose.yml", "docker-compose.single-user.yml"):
        text = without_fallbacks((REPO / "deploy" / compose).read_text())
        found = re.findall(r"SCF_SANDBOX_KIND: \$\{SCF_SANDBOX_KIND:-(\w+)\}", text)
        assert found, compose
        kinds.update({f"{compose}#{i}": kind for i, kind in enumerate(found)})
    values = REPO / "deploy" / "helm" / "swarm-code-factory" / "values.yaml"
    kinds["helm values"] = yaml.safe_load(values.read_text())["sandbox"]["kind"]
    return kinds


@pytest.mark.parametrize(("source", "kind"), _shipped_kinds().items())
def test_a_run_resolves_to_container_or_stronger_by_default(source: str, kind: str) -> None:
    spec = resolve_sandbox_settings(
        SandboxSettings(kind=SandboxKind(kind)),
        None,
        language="python",
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        host_worktree_path="/srv/worktrees/run/tree",
        worktree_subpath="run/tree",
    )
    assert SANDBOX_KIND_RANK[spec.kind] >= SANDBOX_KIND_RANK[SandboxKind.CONTAINER], source


def test_the_default_tier_contains_every_pt02_class() -> None:
    assert LEVELS.is_file(), "the isolation-levels evidence file is missing"
    default = SandboxSettings()
    tier = yaml.safe_load(LEVELS.read_text())["tiers"][default.kind.value]
    levels = tier["backends"][default.backend]["classes"]
    pt02 = [c.id for c in ATTEMPT_CLASSES if c.item == "PT-02" and default.backend in c.backends]
    assert pt02
    not_contained = [c for c in pt02 if levels.get(c, "not_contained") == "not_contained"]
    assert not_contained == []
