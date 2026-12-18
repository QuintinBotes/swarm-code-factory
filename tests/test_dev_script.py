"""Tests for the model-provider notice ``scripts/dev.sh up`` prints (#445).

The script runs against a fake ``docker`` on ``PATH`` whose ``logs`` answer carries a
seed API key, so ``up`` reaches ``print_urls`` without a Docker daemon.
"""

from __future__ import annotations

import os
import shutil
import stat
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


#: The seed's real output around a minted key: log lines, then the key, with a `-`
#: and `_` in its random part, on its own line (#651).
SEED_LOG = """INFO scf_api.seed: created demo workspace id=1 slug=demo
Seed complete: workspace slug='demo' admin='admin@forge.local' project='DEMO'

  Admin API key (shown once - it is not recoverable):

    forge_system_abc-def_ghijklmnopqrstuvwxyz

"""


def _repo(tmp_path: Path) -> Path:
    """A copy of the scripts, so a run writes its token file there, not in this checkout."""
    repo = tmp_path / "repo"
    for scripts in ("scripts", "deploy/scripts"):
        shutil.copytree(ROOT / scripts, repo / scripts)
    return repo


def _run(tmp_path: Path, docker: str = FAKE_DOCKER, **env: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(docker)
    fake.chmod(0o755)
    repo = tmp_path / "repo" if (tmp_path / "repo").exists() else _repo(tmp_path)
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("SCF_", "FORGE_"))}
    return subprocess.run(
        ["bash", str(repo / "scripts" / "dev.sh"), "up"],
        env={**keep, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **env},
        capture_output=True,
        text=True,
        check=True,
    )


def _up(tmp_path: Path, docker: str = FAKE_DOCKER, **env: str) -> str:
    return _run(tmp_path, docker, **env).stdout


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


TOKEN_FILE = Path("deploy/secrets/bridge-token")


def test_bridge_without_a_token_gets_one_from_the_shared_file(tmp_path: Path) -> None:
    """No token exported: the stack is given the file's, created mode 600 (#603)."""
    out = _up(
        tmp_path,
        SCF_LOCAL_CLI_ENABLED="1",
        SCF_CLI_BRIDGE_URL="http://host.docker.internal:8099",
    )
    token_file = tmp_path / "repo" / TOKEN_FILE
    assert "local CLI bridge at" in out
    assert len(token_file.read_text().strip()) == 32
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert token_file.read_text().strip() not in out  # never printed


def _bridge_token(repo: Path, **env: str) -> str:
    """The token ``make cli-bridge`` would start the bridge with."""
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("SCF_", "FORGE_"))}
    result = subprocess.run(
        [
            "sh",
            "-c",
            '. scripts/lib/bridge-token.sh && scf_bridge_token && echo "$SCF_CLI_BRIDGE_TOKEN"',
        ],
        cwd=repo,
        env={**keep, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_the_bridge_and_the_stack_read_the_same_token(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _bridge_token(repo)  # make cli-bridge creates it
    _up(tmp_path)  # dev.sh reads it, unchanged
    assert _bridge_token(repo) == first == (repo / TOKEN_FILE).read_text().strip()


def test_an_exported_token_overrides_the_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert _bridge_token(repo, SCF_CLI_BRIDGE_TOKEN="from-env") == "from-env"
    assert not (repo / TOKEN_FILE).exists()


def test_a_token_in_env_dev_is_called_out_as_unused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    env_dev = repo / "deploy" / ".env.dev"
    env_dev.parent.mkdir(parents=True, exist_ok=True)
    env_dev.write_text("SCF_CLI_BRIDGE_TOKEN=pasted-by-hand\n")
    result = _run(tmp_path)
    assert "sets the CLI bridge token, which is not used" in result.stderr
    assert "pasted-by-hand" not in result.stderr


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


def test_the_seed_key_is_read_back_from_a_real_seed_log(tmp_path: Path) -> None:
    docker = f"""#!/usr/bin/env bash
case "$*" in
  *" logs "*) cat <<'LOG'
{SEED_LOG}LOG
  ;;
  *" config "*) echo '{{"services": {{"db": {{"environment": {{"POSTGRES_USER": "scf"}}}}}}}}' ;;
esac
exit 0
"""
    out = _up(tmp_path, docker=docker)
    assert "\n  forge_system_abc-def_ghijklmnopqrstuvwxyz\n" in out
    assert "No admin API key found" not in out
