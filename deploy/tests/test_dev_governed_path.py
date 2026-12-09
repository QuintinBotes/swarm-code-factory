"""The dev stack reaches the governed path by configuration (#638).

By default the dev stack runs no workflow engine, so a repository run there has no
workflow run and reports ``governance: "none"``. The ``temporal`` profile adds a dev
Temporal and the Temporal worker; ``WORKFLOW_ENGINE_BACKEND=temporal`` selects it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

DEPLOY = Path(__file__).resolve().parent.parent
DEV = DEPLOY / "docker-compose.dev.yml"
VALUES = DEPLOY / "helm" / "swarm-code-factory" / "values.yaml"
GOVERNED = ("temporal", "temporal-worker")


def _services() -> dict:
    return yaml.safe_load(DEV.read_text(encoding="utf-8"))["services"]


@pytest.mark.parametrize("service", ["api", "worker"])
def test_the_engine_stays_off_unless_selected(service: str) -> None:
    env = _services()[service]["environment"]
    assert env["WORKFLOW_ENGINE_BACKEND"] == "${WORKFLOW_ENGINE_BACKEND:-postgres_fsm}"
    assert env["TEMPORAL_HOST"] == "${TEMPORAL_HOST:-temporal:7233}"


@pytest.mark.parametrize("service", GOVERNED)
def test_the_governed_services_start_only_under_the_profile(service: str) -> None:
    assert _services()[service]["profiles"] == ["temporal"]


def test_the_temporal_worker_runs_activities_on_the_workers_mirrors() -> None:
    services = _services()
    governed, worker = services["temporal-worker"], services["worker"]
    assert governed["environment"]["WORKFLOW_ENGINE_BACKEND"] == "temporal"
    for key in ("FORGE_SANDBOX_WORKTREE_ROOT", "FORGE_REPO_MIRRORS_DIR"):
        assert governed["environment"][key] == worker["environment"][key]
    assert "dev-worktrees:/srv/forge/worktrees" in governed["volumes"]
    assert governed["depends_on"]["temporal"]["condition"] == "service_healthy"


def test_the_dev_temporal_is_the_charts_evaluation_image() -> None:
    dev = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["temporal"]["dev"]["image"]
    pinned = f"{dev['repository']}:{dev['tag']}@{dev['digest']}"
    assert _services()["temporal"]["image"] == pinned
