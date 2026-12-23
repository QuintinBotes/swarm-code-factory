"""images.txt lists every image an install can pull (#370).

Renders the chart under every test profile and with each optional part on, parses
the compose stacks, and fails when one of them pulls an image (by name; tags and
digests move with releases) that ``deploy/scripts/images_txt.py`` does not report.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from helm_chart_lib import CHART_DIR, PROFILES, render_docs, require_helm

SCRIPT = CHART_DIR.parents[1] / "scripts" / "images_txt.py"
_spec = importlib.util.spec_from_file_location("images_txt", SCRIPT)
assert _spec and _spec.loader
images_txt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(images_txt)

# Switches that add an image the profiles do not render.
OPTIONAL = {
    "reranker": ["--set", "reranker.enabled=true"],
    "otel-collector": ["--set", "otelCollector.enabled=true"],
    "backup": [
        "--set", "backup.enabled=true",
        "--set", "backup.withoutKeys=true",
        "--set", "backup.existingClaim=backups",
    ],
    "temporal-dev": [
        "--set", "temporal.enabled=true",
        "--set", "temporal.dev.enabled=true",
        "--set", "secrets.data.TEMPORAL_CODEC_KEY=test",
    ],
}  # fmt: skip


def _name(ref: str) -> str:
    """The repository without tag or digest."""
    ref = ref.split("@", 1)[0]
    head, _, tag = ref.rpartition(":")
    return head if head and "/" not in tag else ref


@pytest.fixture(scope="module")
def listed() -> set[str]:
    return {_name(ref) for ref in images_txt.collect(os.environ, require_helm())}


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_profile_image_is_listed(profile: str, listed: set[str]) -> None:
    pulled = {_name(ref) for doc in render_docs(profile) for ref in images_txt.walk_images(doc)}
    assert pulled <= listed, f"images.txt misses {sorted(pulled - listed)}"


@pytest.mark.parametrize("switch", sorted(OPTIONAL))
def test_every_optional_image_is_listed(switch: str, listed: set[str]) -> None:
    pulled = {_name(ref) for ref in images_txt.chart_images(require_helm(), OPTIONAL[switch])}
    assert pulled <= listed, f"images.txt misses {sorted(pulled - listed)}"


def _compose_config(path: Path) -> dict:
    """``docker compose config``, with a dummy for each required variable it names."""
    env = {**os.environ, "SCF_VERSION": "9.9.9"}
    for _ in range(20):
        config = subprocess.run(
            ["docker", "compose", "-f", str(path), "config"],
            capture_output=True, text=True, check=False, env=env,
        )  # fmt: skip
        if config.returncode == 0:
            return yaml.safe_load(config.stdout)
        missing = re.search(r"required variable (\w+) is missing", config.stderr)
        if not missing:
            break
        env[missing[1]] = "x"
    pytest.skip(f"docker compose config failed: {config.stderr[:300]}")


def test_every_compose_image_is_listed(listed: set[str]) -> None:
    pulled = set()
    for path in images_txt.COMPOSE_FILES:
        services = _compose_config(path)["services"].values()
        pulled |= {_name(s["image"]) for s in services if "image" in s}
        pulled |= {
            _name(v)
            for s in services
            for k, v in (s.get("environment") or {}).items()
            if k.startswith("SCF_SANDBOX_IMAGE_")
        }
    assert pulled <= listed, f"images.txt misses {sorted(pulled - listed)}"


def test_name_strips_tag_and_digest_but_not_a_registry_port() -> None:
    assert _name("registry:5000/a/b:1.0@sha256:" + "0" * 64) == "registry:5000/a/b"
    assert _name("registry:5000/a/b") == "registry:5000/a/b"
