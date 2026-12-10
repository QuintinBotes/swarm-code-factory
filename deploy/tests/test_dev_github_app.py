"""The dev stack can be given a GitHub App and a local override file (#601)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
DEV = ROOT / "deploy" / "docker-compose.dev.yml"
LOCAL = "deploy/docker-compose.dev.local.yml"


@pytest.mark.parametrize("service", ["api", "worker", "temporal-worker"])
def test_the_services_that_reach_github_get_the_app(service: str) -> None:
    spec = yaml.safe_load(DEV.read_text(encoding="utf-8"))["services"][service]
    env = spec["environment"]
    for name in ("APP_ID", "INSTALLATION_ID", "WEBHOOK_SECRET", "API_URL"):
        assert env[f"SCF_GITHUB_{name}"].startswith(f"${{SCF_GITHUB_{name}:-")
    assert env["SCF_GITHUB_APP_PRIVATE_KEY_PATH"] == "/run/secrets/github-app.pem"
    assert "./secrets:/run/secrets:ro" in spec["volumes"]
    assert env["SCF_ENVIRONMENT"] == "development"  # the shared environment is still there


def _compose_calls(tmp_path: Path, *, local: bool) -> list[str]:
    """Every ``docker`` command line ``scripts/dev.sh ps`` runs, in a copy of the repo."""
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts")
    (tmp_path / "deploy").mkdir()
    if local:
        (tmp_path / LOCAL).touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text('#!/bin/sh\necho "docker $*"\n')
    (bin_dir / "docker").chmod(0o755)
    result = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "dev.sh"), "ps"],
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def test_dev_sh_adds_the_local_override_after_the_dev_file(tmp_path: Path) -> None:
    (call,) = _compose_calls(tmp_path, local=True)
    assert f"-f deploy/docker-compose.dev.yml -f {LOCAL} " in call


def test_dev_sh_without_the_local_override_runs_the_dev_file_alone(tmp_path: Path) -> None:
    (call,) = _compose_calls(tmp_path, local=False)
    assert call.count(" -f ") == 1


def test_git_ignores_the_local_override() -> None:
    ignored = subprocess.run(["git", "check-ignore", "-q", LOCAL], cwd=ROOT, check=False)
    assert ignored.returncode == 0
