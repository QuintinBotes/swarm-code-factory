"""The release, offline and restore checks cannot pass without checking anything (#758)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy" / "scripts"
WORKFLOWS = ROOT / ".github" / "workflows"

FAKE_DOCKER = """#!/bin/sh
echo "$*" >>"$CALLS"
case "$*" in
"buildx imagetools inspect --raw "*"${BROKEN:-none}"*) echo "$BROKEN_MANIFEST" ;;
"buildx imagetools inspect --raw "*) echo "$MANIFEST" ;;
"compose "*) exit 7 ;;  # the platform checks are over
esac
"""


def _index(*architectures: str) -> str:
    platforms = [{"platform": {"os": "linux", "architecture": arch}} for arch in architectures]
    return json.dumps({"manifests": platforms})


def _check_release(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], str]:
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    calls = tmp_path / "calls"
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "MANIFEST": _index("amd64", "arm64", "unknown"),
        **env,
    }
    done = subprocess.run(
        ["bash", str(SCRIPTS / "check-release.sh"), "1.2.3"],
        env=environment, capture_output=True, text=True, check=False,
    )  # fmt: skip
    return done, calls.read_text()


def test_the_release_check_covers_every_image_the_release_pushes(tmp_path: Path) -> None:
    done, calls = _check_release(tmp_path)
    assert done.returncode == 7, done.stderr  # it went on to pull the stack
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    pushed = set(jobs["images"]["strategy"]["matrix"]["image"])
    build = next(
        s["run"] for s in jobs["sandbox-images"]["steps"] if "for img in" in s.get("run", "")
    )
    pushed |= {f"sandbox-{n}" for n in build.split("for img in ")[1].split(";")[0].split()}
    inspected = {
        line.split("/")[-1].removesuffix(":1.2.3") for line in calls.splitlines() if "--raw" in line
    }
    assert inspected == pushed


@pytest.mark.parametrize("manifest", [_index("amd64"), "{}"])
def test_an_image_without_arm64_or_any_platform_list_fails(tmp_path: Path, manifest: str) -> None:
    done, _ = _check_release(tmp_path, BROKEN="worker:", BROKEN_MANIFEST=manifest)
    assert done.returncode == 1 and "worker:1.2.3 has no linux/" in done.stderr


def test_the_offline_stack_is_closed_and_the_api_waits_for_the_proof() -> None:
    config = {
        "networks": {"edge": {"name": "x_edge"}, "data": {"name": "x_data", "internal": True}},
        "services": {"api": {"image": "a:1", "build": {}}, "db": {"image": "b:1"}},
    }
    done = subprocess.run(
        [sys.executable, str(SCRIPTS / "offline_compose.py")],
        input=json.dumps(config), capture_output=True, text=True, check=True,
    )  # fmt: skip
    out = json.loads(done.stdout)
    assert all(network["internal"] for network in out["networks"].values())
    assert all(s["pull_policy"] == "never" and "build" not in s for s in out["services"].values())
    assert set(out["services"]["no-way-out"]["networks"]) == {"edge", "data"}
    wait = out["services"]["api"]["depends_on"]["no-way-out"]
    assert wait["condition"] == "service_completed_successfully"


def test_no_job_can_pass_without_its_check() -> None:
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    nightly = yaml.safe_load((WORKFLOWS / "deploy-nightly.yml").read_text())["jobs"]
    assert "check-images" in release["publish"]["needs"]
    for job, script in (
        (release["check-images"], "check-release.sh"),
        (nightly["offline-install"], "offline-install.sh"),
        (nightly["restore-drill"], "restore-drill.sh"),
        (nightly["upgrade"], "upgrade-test.sh"),
    ):
        assert "if" not in job and "continue-on-error" not in job
        [step] = [s for s in job["steps"] if script in s.get("run", "")]
        assert "if" not in step and "continue-on-error" not in step


def test_every_service_that_runs_our_image_can_build_it() -> None:
    """`docker compose pull --ignore-buildable` asks a registry for any other image."""
    services = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())["services"]
    ours = {name for name, service in services.items() if "SCF_IMAGE_REGISTRY" in service["image"]}
    assert "run-docker-proxy" in ours
    assert {name for name in ours if "build" not in services[name]} == set()
