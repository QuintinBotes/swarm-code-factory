"""Tests for the model-provider notice ``scripts/dev.sh up`` prints (#445).

The script runs against a fake ``docker`` on ``PATH`` whose ``logs`` answer carries a
seed API key, so ``up`` reaches ``print_urls`` without a Docker daemon.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dev.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
[ -n "${DOCKER_LOG:-}" ] && echo "$*" >>"$DOCKER_LOG"
case "$*" in
  *" logs "*) echo "${SEED_KEY:-scf_system_abcdefghijklmnopqrstuvwxyz}" ;;
  *" config "*) echo '{"services": {"db": {"environment": {"POSTGRES_USER": "scf"}}}}' ;;
esac
exit 0
"""

REFUSED = "agent runs will be REFUSED (HTTP 503)"


def _up(tmp_path: Path, **env: str) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("SCF_", "FORGE_"))}
    result = subprocess.run(
        ["bash", str(SCRIPT), "up"],
        env={**keep, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_scripted_model_is_reported_not_refused(tmp_path: Path) -> None:
    out = _up(tmp_path, SCF_ALLOW_SCRIPTED_AGENT="1")
    assert "offline scripted model" in out
    assert REFUSED not in out


def test_local_cli_bridge_is_reported_with_its_url(tmp_path: Path) -> None:
    out = _up(
        tmp_path,
        SCF_LOCAL_CLI_ENABLED="true",
        SCF_CLI_BRIDGE_URL="http://host.docker.internal:8099",
        SCF_CLI_BRIDGE_TOKEN="tok",
    )
    assert "local CLI bridge at http://host.docker.internal:8099" in out
    assert REFUSED not in out


def test_no_provider_still_warns_runs_are_refused(tmp_path: Path) -> None:
    out = _up(tmp_path)
    assert REFUSED in out
    assert "offline scripted model" not in out
    assert "local CLI bridge at" not in out


def test_bridge_without_token_still_warns(tmp_path: Path) -> None:
    # The API refuses a bridge with a blank token, so the notice must not claim it works.
    out = _up(
        tmp_path,
        SCF_LOCAL_CLI_ENABLED="1",
        SCF_CLI_BRIDGE_URL="http://host.docker.internal:8099",
    )
    assert REFUSED in out


def test_up_moves_a_dev_stack_from_before_the_rename_first(tmp_path: Path) -> None:
    """The project is scf-dev; forge-dev's volumes are copied, and the database role
    is checked, before anything starts (deploy/scripts/migrate-names.sh)."""
    log = tmp_path / "docker.log"
    _up(tmp_path, DOCKER_LOG=str(log))
    calls = log.read_text().splitlines()
    assert any("volume ls -q --filter name=^forge-dev_" in c for c in calls)
    assert any(c.startswith("compose -p scf-dev ") for c in calls)
    first_build = next(i for i, c in enumerate(calls) if "--build" in c)
    role_check = next(i for i, c in enumerate(calls) if "psql -U scf" in c)
    assert role_check < first_build


@pytest.mark.parametrize("prefix", ["scf_system", "forge_system"])
def test_up_prints_the_seeded_key_minted_before_or_after_the_rename(
    tmp_path: Path, prefix: str
) -> None:
    key = f"{prefix}_abcdefghijklmnopqrstuvwxyz"
    assert f"Bearer {key}" in _up(tmp_path, SEED_KEY=key)
