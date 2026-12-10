"""A real container sandbox on the main run path sees one run's checkout (#237).

Opt in with ``SCF_SANDBOX_DOCKER_TESTS=1`` and a curated ``SCF_SANDBOX_IMAGE_PYTHON``
(any image with a POSIX shell, ``find`` and ``tini`` that runs as uid 10001, such as
``deploy/sandbox/base.Dockerfile``). The worktree volume is a local volume bound to a
temporary directory, so this test plays the worker that mounts it.
"""

from __future__ import annotations

import os
import re
import subprocess
import uuid
from pathlib import Path

import pytest

from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, RepoTarget, SandboxKind
from scf_contracts.env import getenv
from scf_policy.loader import load_policy
from scf_worker.report_run import report_workspace
from scf_worker.run_workspace import prepared_workspace, run_declared_checks

pytestmark = pytest.mark.docker

_IMAGE = getenv("SCF_SANDBOX_IMAGE_PYTHON", "")

POLICY = """\
repo_id: sample
languages: [python]
commands:
  test: ls -a
  lint: mkdir -p out && echo from-sandbox > out/written.txt
  typecheck: find / -name sibling-marker.txt 2>/dev/null; ls ../scf-wt-* 2>&1
"""


@pytest.fixture
def docker_volume(tmp_path: Path):
    if not (getenv("SCF_SANDBOX_DOCKER_TESTS") == "1" and _IMAGE):
        pytest.skip("needs SCF_SANDBOX_DOCKER_TESTS=1 and SCF_SANDBOX_IMAGE_PYTHON")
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
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").write_text(POLICY)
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


#: A repository holding a Rust crate and a pnpm workspace, neither with a dependency
#: (#598). Its languages select the polyglot image; its tests run offline.
POLYGLOT_POLICY = """\
repo_id: sample
languages: [rust, typescript]
tests_command: cargo test --offline && pnpm test
commands:
  test: cargo test --offline && pnpm test
"""
POLYGLOT_REPO = {
    "Cargo.toml": '[package]\nname = "adder"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "#[test]\nfn adds() { assert_eq!(2 + 3, 5); }\n",
    ".gitignore": "target/\n",
    "package.json": '{"name": "root", "private": true, "scripts": {"test": "pnpm -r test"}}\n',
    "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
    "packages/greet/package.json": '{"name": "greet", "scripts": {"test": "node --test"}}\n',
    "packages/greet/greet.test.mjs": (
        "import { test } from 'node:test';\nimport assert from 'node:assert';\n"
        "test('greets', () => assert.strictEqual('hi', 'hi'));\n"
    ),
}


def test_a_rust_and_pnpm_repository_runs_its_tests_in_the_polyglot_image(
    tmp_path: Path, docker_volume
) -> None:
    image = getenv("SCF_SANDBOX_IMAGE_POLYGLOT", "")
    if not image:
        pytest.skip("needs SCF_SANDBOX_IMAGE_POLYGLOT")
    volume, root = docker_volume
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER,
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_polyglot=image,
    )
    repo = _repo(tmp_path)
    (repo / ".scf" / "policy.yaml").write_text(POLYGLOT_POLICY)
    for name, text in POLYGLOT_REPO.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["add", "-A"], ["commit", "-q", "-m", "rust and pnpm"]):
        subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        [*git, "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # The agent's session: the preflight finds cargo and pnpm, and the tests pass.
    with prepared_workspace(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    ) as run:
        assert run is not None and run.sandbox_kind is SandboxKind.CONTAINER
        tested = run.tools.get("run_tests").run({})  # type: ignore[union-attr]
        assert tested.data["exit_code"] == 0, tested.output

    # The declared check on the commit, in a fresh sandbox with no network.
    [check] = run_declared_checks(
        repo,
        head,
        load_policy(repo),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )
    assert check.passed, check.output_tail
    assert "test adds ... ok" in check.output_tail
    assert re.search(r"^\S+ pass 1$", check.output_tail, re.MULTILINE), check.output_tail


def test_a_report_runs_command_cannot_write_to_its_checkout(tmp_path: Path, docker_volume) -> None:
    """#649: the checkout is mounted read-only; reading it still works."""
    volume, root = docker_volume
    settings = SandboxSettings(
        kind=SandboxKind.WORKTREE,  # a report run takes a container whatever the stack's tier
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_python=_IMAGE,
    )
    with report_workspace(
        AgentObjective(
            objective="x",
            run_kind="report",
            repo_targets=[RepoTarget(repo="acme/widgets")],
            context={"repo_path": str(_repo(tmp_path))},
        ),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    ) as run:
        assert run is not None
        assert "README.md" in run.tools.dispatch("run_command", {"name": "test"}).output
        wrote = run.tools.dispatch("run_command", {"name": "lint"})
        assert wrote.data["exit_code"] != 0 and "Read-only file system" in wrote.output
        assert not (run.path / "out").exists()
    assert list(root.iterdir()) == []
