"""The compose stacks pass on the private hosts SCF may call (issue #813)."""

from __future__ import annotations

from pathlib import Path

import pytest
from rename_env_prefix import without_fallbacks

yaml = pytest.importorskip("yaml")

DEPLOY = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "name",
    ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.single-user.yml"],
)
def test_the_outbound_allowlist_reaches_the_api_and_every_worker(name: str) -> None:
    services = yaml.safe_load(without_fallbacks((DEPLOY / name).read_text(encoding="utf-8")))[
        "services"
    ]
    callers = {"api", "worker", "temporal-worker"} & services.keys()
    assert {"api", "worker"} <= callers
    for caller in callers:
        environment = services[caller]["environment"]
        # Unset must still be a JSON list: an empty value is refused at startup.
        assert environment.get("SCF_OUTBOUND_ALLOWLIST") == "${SCF_OUTBOUND_ALLOWLIST:-[]}", caller
        assert environment.get("SCF_SSRF_ALLOW_PRIVATE") == "${SCF_SSRF_ALLOW_PRIVATE:-false}", (
            caller
        )


@pytest.mark.parametrize(
    "name",
    ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.single-user.yml"],
)
def test_the_vulnerability_lookup_settings_reach_every_worker(name: str) -> None:
    services = yaml.safe_load(without_fallbacks((DEPLOY / name).read_text(encoding="utf-8")))[
        "services"
    ]
    for worker in {"worker", "temporal-worker"} & services.keys():
        environment = services[worker]["environment"]
        assert environment.get("SCF_OSV_LOOKUP") == "${SCF_OSV_LOOKUP:-true}", worker
        assert environment.get("SCF_OSV_MIRROR_DIR") == "${SCF_OSV_MIRROR_DIR:-}", worker


def test_the_github_api_address_reaches_the_api_and_every_worker() -> None:
    """Delivery uses the same GitHub server as the API, whichever worker runs it."""
    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    services = yaml.safe_load(without_fallbacks(text))["services"]
    for caller in ("api", "worker", "temporal-worker"):
        assert (
            services[caller]["environment"].get("SCF_GITHUB_API_URL")
            == "${SCF_GITHUB_API_URL:-https://api.github.com}"
        ), caller
