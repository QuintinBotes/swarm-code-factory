"""deploy/scripts/migrate-names.sh volumes: copy each volume to its name after the rename.

A fake ``docker`` on PATH holds the volumes; the script must copy what has no new
copy yet, never overwrite one, and keep every old volume.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "scripts" / "migrate-names.sh"

FAKE_DOCKER = r"""#!/usr/bin/env bash
# Volumes are files under $VOLUMES; every call is logged to $DOCKER_LOG.
echo "$*" >>"$DOCKER_LOG"
case "$1 $2" in
  "volume inspect") [[ -e "$VOLUMES/$3" ]] ;;
  "volume create") touch "$VOLUMES/${!#}" ;;
  "volume rm") rm -f "$VOLUMES/$3" ;;
  "volume ls")
    prefix=${5#name=^}
    for v in "$VOLUMES"/*; do n=${v##*/}; [[ $n == "$prefix"* ]] && echo "$n"; done; true ;;
  "run --rm") echo copied >>"$VOLUMES/$(sed -E 's/.*-v ([^:]+):\/to.*/\1/' <<<"$*")" ;;
esac
"""


def _run(tmp_path: Path, volumes: list[str], *args: str, **env: str) -> tuple[set[str], str]:
    bin_dir, vols = tmp_path / "bin", tmp_path / "volumes"
    bin_dir.mkdir(exist_ok=True)
    vols.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    for name in volumes:
        (vols / name).write_text("data\n")
    log = tmp_path / "docker.log"
    environ = {k: v for k, v in os.environ.items() if not k.endswith("WORKTREE_VOLUME")} | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VOLUMES": str(vols),
        "DOCKER_LOG": str(log),
    }
    subprocess.run(
        ["bash", str(SCRIPT), "volumes", *args], env=environ | env, check=True, cwd=tmp_path
    )
    return {p.name for p in vols.iterdir()}, log.read_text() if log.exists() else ""


def _copied(tmp_path: Path) -> set[str]:
    return {p.name for p in (tmp_path / "volumes").iterdir() if "copied" in p.read_text()}


def test_a_compose_install_gets_its_repos_and_specs_under_the_new_names(tmp_path: Path) -> None:
    names, log = _run(tmp_path, ["forge_repos", "deploy_forge-specs", "deploy_db-data"])
    assert {"scf_repos", "deploy_scf-specs"} <= names
    assert {"forge_repos", "deploy_forge-specs", "deploy_db-data"} <= names  # kept
    assert _copied(tmp_path) == {"scf_repos", "deploy_scf-specs"}
    assert "com.docker.compose.volume=scf-specs" in log


def test_a_volume_that_already_has_its_new_copy_is_left_alone(tmp_path: Path) -> None:
    _run(tmp_path, ["forge_repos", "scf_repos", "deploy_forge-specs", "deploy_scf-specs"])
    assert _copied(tmp_path) == set()


def test_a_kept_worktree_volume_name_is_not_copied(tmp_path: Path) -> None:
    names, _ = _run(tmp_path, ["forge_repos"], SCF_WORKTREE_VOLUME="forge_repos")
    assert "scf_repos" not in names


def test_a_dev_stack_moves_to_the_new_project_without_touching_a_hand_made_copy(
    tmp_path: Path,
) -> None:
    """scf-dev was copied from forge-dev by hand, specs volume included under its
    old key: that copy is the newer one and wins; the rest already exists."""
    before = [
        "forge-dev_db-data",
        "forge-dev_forge-specs",
        "forge-dev_minio-data",
        "scf-dev_db-data",
        "scf-dev_forge-specs",
    ]
    names, _ = _run(tmp_path, before, "scf-dev", "forge-dev")
    assert {"scf-dev_scf-specs", "scf-dev_minio-data"} <= names
    assert _copied(tmp_path) == {"scf-dev_scf-specs", "scf-dev_minio-data"}
    log = (tmp_path / "docker.log").read_text()
    assert "-v scf-dev_forge-specs:/from:ro -v scf-dev_scf-specs:/to" in log
    assert set(before) <= names


def test_running_it_again_copies_nothing(tmp_path: Path) -> None:
    _run(tmp_path, ["forge-dev_db-data", "forge-dev_forge-specs"], "scf-dev", "forge-dev")
    (tmp_path / "docker.log").unlink()
    _run(tmp_path, [], "scf-dev", "forge-dev")
    assert " run " not in " " + (tmp_path / "docker.log").read_text().replace("\n", " ")


def test_a_worktrees_volume_under_another_name_is_copied_to_the_name_given(
    tmp_path: Path,
) -> None:
    names, _ = _run(
        tmp_path, ["mine_old"], MIGRATE_REPOS_FROM="mine_old", MIGRATE_REPOS_TO="mine_new"
    )
    assert _copied(tmp_path) == {"mine_new"}
    assert "scf_repos" not in names
