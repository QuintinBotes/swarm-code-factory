"""A real container sandbox on the main run path sees one run's checkout (#237).

Opt in with ``FORGE_SANDBOX_DOCKER_TESTS=1`` and a curated ``FORGE_SANDBOX_IMAGE_PYTHON``
(any image with a POSIX shell, ``find`` and ``tini`` that runs as uid 10001, such as
``deploy/sandbox/base.Dockerfile``). The worktree volume is a local volume bound to a
temporary directory, so this test plays the worker that mounts it.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest

from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, SandboxKind
from scf_contracts.env import getenv
from scf_worker.run_workspace import prepared_workspace

pytestmark = pytest.mark.docker

_IMAGE = getenv("FORGE_SANDBOX_IMAGE_PYTHON", "")

POLICY = """\
repo_id: sample
languages: [python]
commands:
  test: ls -a
  lint: mkdir -p out && echo from-sandbox > out/written.txt
  typecheck: find / -name sibling-marker.txt 2>/dev/null; ls ../forge-wt-* 2>&1
"""


@pytest.fixture
def docker_volume(tmp_path: Path):
    if not (getenv("FORGE_SANDBOX_DOCKER_TESTS") == "1" and _IMAGE):
        pytest.skip("needs FORGE_SANDBOX_DOCKER_TESTS=1 and FORGE_SANDBOX_IMAGE_PYTHON")
    docker = pytest.importorskip("docker")
    try:
        client = docker.from_env()
        client.ping()
    except Exception as exc:
        pytest.skip(f"docker daemon unreachable: {exc}")
    root = tmp_path / "worktrees"
    root.mkdir()
    volume = client.volumes.create(
        name=f"scf-test-wt-{uuid.uuid4().hex[:8]}",
        driver="local",
        driver_opts={"type": "none", "o": "bind", "device": str(root)},
    )
    yield volume.name, root
    volume.remove(force=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample"
    (repo / ".forge").mkdir(parents=True)
    (repo / ".forge" / "policy.yaml").write_text(POLICY)
    (repo / "README.md").write_text("sample\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True)
    return repo


def test_a_command_sees_its_checkout_writes_for_the_worker_and_not_a_sibling(
    tmp_path: Path, docker_volume
) -> None:
    volume, root = docker_volume
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER,
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_python=_IMAGE,
    )
    repo = _repo(tmp_path)

    def prepare():
        return prepared_workspace(
            AgentObjective(objective="x", context={"repo_path": str(repo)}),
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            settings=settings,
        )

    with prepare() as run, prepare() as sibling:
        assert run is not None and sibling is not None
        (sibling.path / "sibling-marker.txt").write_text("other run\n")

        listing = run.tools.get("run_tests").run({}).output  # type: ignore[union-attr]
        assert "README.md" in listing

        wrote = run.tools.get("run_lint").run({})  # type: ignore[union-attr]
        assert wrote.data["exit_code"] == 0, wrote.output
        assert (run.path / "out" / "written.txt").read_text() == "from-sandbox\n"
        committed = run.tools.get("git_commit").run({"message": "Add output"})  # type: ignore[union-attr]
        assert committed.ok, committed.error

        probe = run.tools.get("run_typecheck").run({}).output  # type: ignore[union-attr]
        assert "sibling-marker.txt" not in probe
        assert "No such file" in probe
    assert list(root.iterdir()) == []  # the worker removed both checkouts, sandbox files too
