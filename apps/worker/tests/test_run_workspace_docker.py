"""A real container sandbox on the main run path sees one run's checkout (#237).

Opt in with ``SCF_SANDBOX_DOCKER_TESTS=1`` and a curated ``SCF_SANDBOX_IMAGE_PYTHON``
(any image with a POSIX shell, ``find``, ``ps``, ``tini`` and a git that accepts another
uid's checkout, running as uid 10001, such as ``deploy/sandbox/base.Dockerfile``). The
worktree volume is a local volume bound to a temporary directory, so this test plays the
worker that mounts it.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

from scf_agent.sandbox import ContainerSandboxProvider
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, Policy, RepoTarget, SandboxKind, SandboxNetwork
from scf_contracts.env import getenv
from scf_policy.loader import load_policy
from scf_worker.held_out_check import run_scenario
from scf_worker.report_run import report_workspace
from scf_worker.run_workspace import (
    SetupFailed,
    prepared_workspace,
    resolve_sandbox,
    run_declared_checks,
)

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


def test_git_and_ps_work_in_the_sandbox_of_a_check(tmp_path: Path, docker_volume) -> None:
    """#1069: as another uid than the checkout's, and with no trace of the mirror."""
    volume, root = docker_volume
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER,
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_python=_IMAGE,
    )
    repo = _repo(tmp_path)

    def git(*args: str) -> str:
        argv = ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args]
        return subprocess.run(
            argv, cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("branch", "scf/run-other")
    git("checkout", "-q", "-b", "work")
    git("commit", "-q", "--allow-empty", "-m", "change")
    head, refs = git("rev-parse", "HEAD"), git("for-each-ref")
    commands = {
        "head": f'test "$(git rev-parse HEAD)" = {head}',
        "status": 'git status && test -z "$(git status --porcelain)"',
        "files": "git ls-files --error-unmatch README.md",
        "diff": "git diff --exit-code main && git diff --exit-code origin/main",
        "log": 'test "$(git log --format=%s | tr "\\n" " ")" = "change init "',
        "branches": "! git rev-parse --verify --quiet scf/run-other",
        "clean_environment": "env -i PATH=$PATH git clone -q /workspace /tmp/clone",
        "commit": "git -c user.name=x -c user.email=x@x commit --allow-empty -m planted"
        " && git branch -f main HEAD && echo 'exit 1' > .git/hooks/pre-commit",
        "ps": "ps -o comm= -p 1",
    }
    runs = run_declared_checks(
        repo,
        head,
        Policy.model_validate({"repo_id": "s", "languages": ["python"], "commands": commands}),
        base="main",
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )
    assert {r.id: r.output_tail for r in runs if not r.passed} == {}
    assert len(runs) == len(commands)
    assert git("for-each-ref") == refs
    assert list(root.iterdir()) == []


DEPLOY = Path(__file__).resolve().parents[3] / "deploy"

#: A pnpm workspace with one dependency, and a package manager the image does not ship.
SETUP_POLICY = """\
repo_id: sample
languages: [typescript]
setup:
  command: pnpm install --frozen-lockfile && pnpm --version
  registries: [npm]
commands:
  test: pnpm --version && pnpm test
  network: sh -c '! getent hosts registry.npmjs.org'
"""
SETUP_REPO = {
    ".gitignore": "node_modules/\n",
    "package.json": (
        '{"name": "root", "private": true, "packageManager": "pnpm@10.32.1",'
        ' "scripts": {"test": "pnpm -r test"}}\n'
    ),
    "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
    "pnpm-lock.yaml": """\
lockfileVersion: '9.0'

settings:
  autoInstallPeers: true
  excludeLinksFromLockfile: false

importers:

  .: {}

  packages/greet:
    dependencies:
      is-number:
        specifier: 7.0.0
        version: 7.0.0

packages:

  is-number@7.0.0:
    resolution: {integrity: sha512-41Cifkg6e8TylSpdtTpeLVMqvSBEVzTttHvERD741+pnZ8ANv0004MRL43QKPDlK9cGvNp6NZWZUBlbGXYxxng==}
    engines: {node: '>=0.12.0'}

snapshots:

  is-number@7.0.0: {}
""",  # noqa: E501
    "packages/greet/package.json": (
        '{"name": "greet", "dependencies": {"is-number": "7.0.0"},'
        ' "scripts": {"test": "node --test"}}\n'
    ),
    "packages/greet/greet.test.mjs": (
        "import { test } from 'node:test';\nimport assert from 'node:assert';\n"
        "import isNumber from 'is-number';\n"
        "test('depends', () => assert.ok(isNumber(1)));\n"
    ),
}


@pytest.fixture
def egress(docker_volume) -> str:
    """The compose file's ``sandbox-proxy`` on an internal network, as the stack runs it."""
    import docker

    client = docker.from_env()
    image = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())["services"][
        "sandbox-proxy"
    ]["image"]
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        client.images.pull(image)
    suffix = uuid.uuid4().hex[:8]
    inside = client.networks.create(f"scf-test-egress-{suffix}", internal=True)
    outside = client.networks.create(f"scf-test-outside-{suffix}")
    proxy = client.containers.create(
        image,
        network=outside.name,
        volumes={
            str(DEPLOY / "sandbox" / "squid.conf"): {"bind": "/etc/squid/squid.conf", "mode": "ro"}
        },
    )
    try:
        inside.connect(proxy, aliases=["sandbox-proxy"])
        proxy.start()
        # Squid takes a few seconds to listen; a setup sooner gets ECONNREFUSED, and
        # corepack does not retry its download.
        ready = "for i in $(seq 60); do echo >/dev/tcp/0/3128 && exit; sleep .5; done; exit 1"
        assert proxy.exec_run(["bash", "-c", ready]).exit_code == 0, proxy.logs()
        yield inside.name
    finally:
        proxy.remove(force=True)
        inside.remove()
        outside.remove()


def _egress_settings(docker_volume, egress: str) -> SandboxSettings:
    volume, root = docker_volume
    return SandboxSettings(
        kind=SandboxKind.CONTAINER,
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_python=_IMAGE,
        image_node=getenv("SCF_SANDBOX_IMAGE_NODE", ""),
        egress_network=egress,
    )


#: What the proxy answers to a tunnel request for each host, as the sandbox sees it.
_ASK = """bash -c 'for host in {hosts}; do
  for try in 1 2 3 4 5 6 7 8 9 10; do exec 3<>/dev/tcp/sandbox-proxy/3128 && break; sleep 1; done
  printf "CONNECT %s:443 HTTP/1.1\\r\\nHost: %s\\r\\n\\r\\n" $host $host >&3
  read -r _ status _ <&3; echo $host $status; exec 3>&-
done'"""
REGISTRY_HOSTS = {
    "npm": ["registry.npmjs.org"],
    "crates": ["index.crates.io", "static.crates.io"],
    "pypi": ["pypi.org", "files.pythonhosted.org"],
    "nuget": ["api.nuget.org"],
    "go": ["proxy.golang.org", "sum.golang.org"],
}


@pytest.mark.parametrize(
    "registries", [["npm"], ["pypi"], ["npm", "crates"], ["go", "nuget"], []], ids="-".join
)
def test_a_setup_reaches_the_registries_it_names_and_no_other(
    tmp_path: Path, docker_volume, egress: str, registries: list[str]
) -> None:
    """Through the stack's own proxy and its squid.conf. No registry: an ordinary sandbox."""
    settings = _egress_settings(docker_volume, egress)
    tree = docker_volume[1] / "run" / "tree"
    tree.mkdir(parents=True)
    spec, _ = resolve_sandbox(
        tree,
        None,
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
        network=SandboxNetwork.EGRESS,
    )
    spec = spec.model_copy(update={"registries": registries})
    hosts = [host for names in REGISTRY_HOSTS.values() for host in names] + ["example.com"]

    async def ask() -> str:
        provider = ContainerSandboxProvider(docker_host=settings.docker_host, egress_network=egress)
        session = await provider.create(spec)
        try:
            out = await session.run(
                _ASK.format(hosts=" ".join(hosts)), cwd="/workspace", timeout_s=90
            )
        finally:
            await session.teardown()
        return out.stdout

    answered = dict(line.split() for line in asyncio.run(ask()).splitlines())
    assert set(answered) == set(hosts)
    allowed = registries or ["npm", "crates", "pypi"]  # squid.conf's list for a sandbox
    assert {host for host, status in answered.items() if status == "200"} == {
        host for name in allowed for host in REGISTRY_HOSTS[name]
    }


def test_a_pnpm_workspace_installs_then_runs_its_tests_with_no_network(
    tmp_path: Path, docker_volume, egress: str
) -> None:
    settings = _egress_settings(docker_volume, egress)
    if not settings.image_node:
        pytest.skip("needs SCF_SANDBOX_IMAGE_NODE")
    repo = _repo(tmp_path)
    (repo / ".scf" / "policy.yaml").write_text(SETUP_POLICY)
    for name, text in SETUP_REPO.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["add", "-A"], ["commit", "-q", "-m", "pnpm workspace"]):
        subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True)

    # The agent's session finds the dependencies installed.
    try:
        with prepared_workspace(
            AgentObjective(objective="x", context={"repo_path": str(repo)}),
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            settings=settings,
        ) as run:
            assert run is not None and run.setup is not None
            assert "10.32.1" in run.setup.output_tail.splitlines()
            tested = run.tools.get("run_tests").run({})  # type: ignore[union-attr]
            assert tested.data["exit_code"] == 0, tested.output
    except SetupFailed as failed:  # the exit code alone does not say why
        pytest.fail(f"{failed}\n{failed.run.output_tail}")

    # So do the checks, in a fresh sandbox with no network.
    setup, test, network = run_declared_checks(
        repo,
        "main",
        load_policy(repo),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )
    assert setup.id == "dependency_setup" and setup.passed, setup.output_tail
    assert test.passed, test.output_tail
    assert network.passed, network.output_tail
    # The worker removed all of it but the dependency cache, which outlives a run.
    assert [p.name for p in docker_volume[1].iterdir()] == ["deps-cache"]


def test_a_scenario_runs_as_written_on_what_a_setup_left(
    tmp_path: Path, docker_volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker replaces what the sandbox, another uid, left at the scenario's path."""
    volume, root = docker_volume
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER,
        docker_host=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
        worktree_volume=volume,
        worktree_root=str(root),
        image_python=_IMAGE,
    )
    monkeypatch.setattr(SandboxSettings, "from_env", lambda *_: settings)
    left = {
        "setup": {"command": "ls -R > seen && mkdir held_out && echo false > held_out/check.sh"},
        "sandbox": {"setup_commands": ["ls -R >> seen"]},
    }

    def run(command: str):
        return run_scenario(
            _repo(tmp_path / command.split()[0]),
            "main",
            files=[
                {"path": "held_out/check.sh", "content": "! grep data.txt seen\n"},
                {"path": "held_out/data.txt", "content": "data\n"},
            ],
            command=command,
            policy=Policy.model_validate({"repo_id": "sample", "languages": ["python"], **left}),
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
        )

    assert run("sh held_out/check.sh").passed
    assert run("grep -x data held_out/data.txt").passed
    assert list(root.iterdir()) == []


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
    repo = _repo(tmp_path)
    policy = repo / ".scf" / "policy.yaml"
    policy.write_text(policy.read_text() + "setup:\n  command: touch installed\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-qam", "setup"], cwd=repo, check=True, capture_output=True)
    with report_workspace(
        AgentObjective(
            objective="x",
            run_kind="report",
            repo_targets=[RepoTarget(repo="acme/widgets")],
            context={"repo_path": str(repo)},
        ),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    ) as run:
        assert run is not None
        listed = run.tools.dispatch("run_command", {"name": "test"}).output
        assert "README.md" in listed and "installed" in listed  # the setup could write (#693)
        wrote = run.tools.dispatch("run_command", {"name": "lint"})
        assert wrote.data["exit_code"] != 0 and "Read-only file system" in wrote.output
        assert not (run.path / "out").exists()
    assert list(root.iterdir()) == []
