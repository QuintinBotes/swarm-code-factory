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
    for key in ("SCF_SANDBOX_WORKTREE_ROOT", "SCF_REPO_MIRRORS_DIR"):
        assert governed["environment"][key] == worker["environment"][key]
    assert "dev-worktrees:/srv/forge/worktrees" in governed["volumes"]
    assert governed["depends_on"]["temporal"]["condition"] == "service_healthy"


def test_both_workers_use_the_container_tier_and_its_proxies() -> None:
    """#598, #693: a governed run's agent and checks get the worker's sandboxes."""
    compose = yaml.safe_load(DEV.read_text(encoding="utf-8"))
    services = compose["services"]
    environments = [services[n]["environment"] for n in ("worker", "temporal-worker")]
    sandbox, governed = (
        {k: v for k, v in env.items() if k.startswith("SCF_SANDBOX_")} for env in environments
    )
    assert sandbox == governed
    assert sandbox["SCF_SANDBOX_EGRESS_NETWORK"] == "${COMPOSE_PROJECT_NAME}_sandbox_egress"
    for name in ("worker", "temporal-worker"):
        assert "sandbox_ctl" in services[name]["networks"]
        assert "docker-proxy" in services[name]["depends_on"]
    assert "sandbox_egress" in services["sandbox-proxy"]["networks"]
    assert compose["networks"]["sandbox_egress"]["internal"] is True


def test_the_dev_temporal_is_the_charts_evaluation_image() -> None:
    dev = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["temporal"]["dev"]["image"]
    pinned = f"{dev['repository']}:{dev['tag']}@{dev['digest']}"
    assert _services()["temporal"]["image"] == pinned
