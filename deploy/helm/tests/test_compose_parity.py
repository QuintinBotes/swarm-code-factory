"""The chart persists what the compose stack persists (#366).

``deploy/docker-compose.yml``'s ``x-persistence-env`` block is the single list of
store selections a deployment must make; production refuses to boot with any of
them left at its in-memory test default. Every rendered profile's ConfigMap has to
carry each key with the compose default, so adding a key to the compose block
without adding it to the chart fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from helm_chart_lib import render_docs
from rename_env_prefix import without_fallbacks

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
#: ``${VAR:-default}`` -> ``default``; a literal value is used as is.
_INTERPOLATED = re.compile(r"^\$\{[A-Z0-9_]+:-(?P<default>[^}]*)\}$")


def _compose_persistence_env() -> dict[str, str]:
    block = yaml.safe_load(without_fallbacks(COMPOSE.read_text(encoding="utf-8")))[
        "x-persistence-env"
    ]
    out = {}
    for key, value in block.items():
        match = _INTERPOLATED.match(str(value))
        out[key] = match["default"] if match else str(value)
    return out


def test_the_compose_block_is_read() -> None:
    env = _compose_persistence_env()
    assert env["SCF_BOARD_BACKEND"] == "db"
    assert env["SCF_SPEC_ROOT"] == "/srv/forge/specs"


@pytest.mark.parametrize("profile", ["default", "example", "production"])
def test_the_chart_configmap_matches_the_compose_persistence_env(profile: str) -> None:
    configmap = next(
        d
        for d in render_docs(profile)
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "forge-env"
    )
    data = configmap["data"]
    expected = {**_compose_persistence_env(), "SCF_ENVIRONMENT": "production"}

    mismatched = {k: (v, data.get(k)) for k, v in expected.items() if data.get(k) != v}

    assert not mismatched, f"{profile}: chart differs from compose (compose, chart): {mismatched}"
