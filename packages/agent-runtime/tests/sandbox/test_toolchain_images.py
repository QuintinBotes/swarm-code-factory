"""The toolchain sandbox images run their tools in the hardened sandbox (#598).

Each curated image (``deploy/sandbox/<toolchain>.Dockerfile``) is started by the
real container provider, so as uid 10001 with a read-only root and no network, and
its tools must answer there. The polyglot image also builds and tests a tiny
repository holding a Rust crate and a pnpm workspace, offline.

Opt in with ``SCF_SANDBOX_DOCKER_TESTS=1`` and the ``SCF_SANDBOX_IMAGE_<TOOLCHAIN>``
of each image to test; one left unset is skipped.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from scf_agent.sandbox import ContainerSandboxProvider
from scf_contracts import SandboxKind, SandboxSpec
from scf_contracts.env import getenv

pytestmark = pytest.mark.docker

#: What each image has from the base: ``ps`` sees PID 1 (#1069).
EVERY_IMAGE = [("ps -o comm= -p 1", r"^tini$"), ("git --version", r"^git version 2\.")]
#: Each tool's version command and what its output must match.
NODE = [("node --version", r"^v22\."), ("pnpm --version", r"^\d+\.\d+\.\d+")]
RUST = [
    ("cargo --version", r"^cargo 1\."),
    ("rustc --version", r"^rustc 1\."),
    (
        "cargo new -q --vcs none --lib adder && cd adder && cargo test -q --offline",
        r"test result: ok",
    ),
]
GO = [
    ("go version", r"^go version go1\."),
    # go test runs its binaries from GOTMPDIR: it must allow exec.
    (
        "mkdir mod && cd mod && go mod init x 2>/dev/null"
        " && printf 'package x\\nimport \"testing\"\\nfunc TestA(t *testing.T) {}\\n' > a_test.go"
        " && go test ./...",
        r"^ok\s+x",
    ),
]
DOTNET = [
    ("dotnet --version", r"^\d+\.\d+\.\d+"),
    # The CLI keeps first-run state in the home directory: it must be writable.
    ("dotnet new console -o app >/dev/null && dotnet run --project app", r"Hello"),
]
PYTHON = [("python3 --version", r"^Python 3\."), ("uv --version", r"^uv \d")]

IMAGES = {
    "NODE": NODE,
    "RUST": [*RUST, ("cargo fmt --version", r"^rustfmt"), ("cargo clippy --version", r"^clippy")],
    "GO": GO,
    "DOTNET": DOTNET,
    "PYTHON": PYTHON,
    "POLYGLOT": NODE + RUST + GO + PYTHON,
}


def _image(toolchain: str) -> str:
    image = getenv(f"SCF_SANDBOX_IMAGE_{toolchain}", "")
    if getenv("SCF_SANDBOX_DOCKER_TESTS") != "1" or not image:
        pytest.skip(f"needs SCF_SANDBOX_DOCKER_TESTS=1 and SCF_SANDBOX_IMAGE_{toolchain}")
    return image


def _spec(image: str, volume: str) -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path="/workspace",
        worktree_volume=volume,
        worktree_subpath="run",
        image=image,
    )


@pytest.mark.parametrize("toolchain", sorted(IMAGES))
async def test_the_image_runs_its_tools_as_10001_read_only_and_offline(
    toolchain: str, real_docker, run_volume, tmp_path: Path
) -> None:
    image = _image(toolchain)
    # Not empty, as a checkout never is: Docker gives an empty volume directory the
    # image's root-owned /workspace mode on first mount, and the sandbox uid builds here.
    (tmp_path / "run" / "README").write_text("x\n")
    (tmp_path / "run").chmod(0o777)
    client, created = real_docker
    spec = _spec(image, run_volume)
    session = await ContainerSandboxProvider(client=client).create(spec)
    created += [f"scf-sbx-{spec.agent_run_id}", f"forge-sbx-{spec.agent_run_id}"]
    try:
        info = client.containers.get(session.sandbox_id).attrs
        assert info["Config"]["User"] == "10001:10001"
        assert info["HostConfig"]["ReadonlyRootfs"] is True
        assert info["HostConfig"]["NetworkMode"] == "none"
        whoami = await session.run("id -u", cwd="/workspace", timeout_s=30)
        assert whoami.stdout.strip() == "10001"
        for command, expected in [*EVERY_IMAGE, *IMAGES[toolchain]]:
            out = await session.run(command, cwd="/workspace", timeout_s=300)
            assert out.exit_code == 0, f"{command}: {out.stdout}{out.stderr}"
            assert re.search(expected, out.stdout.strip()), f"{command}: {out.stdout!r}"
    finally:
        await session.teardown(reason="completed")


#: A Rust crate and a pnpm workspace with one package, neither with a dependency.
SYNTHETIC_REPO = {
    "Cargo.toml": '[package]\nname = "adder"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": (
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\n\n"
        "#[cfg(test)]\nmod tests {\n    #[test]\n"
        "    fn adds() { assert_eq!(super::add(2, 3), 5); }\n}\n"
    ),
    "package.json": ('{"name": "root", "private": true, "scripts": {"test": "pnpm -r test"}}\n'),
    "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
    "packages/greet/package.json": (
        '{"name": "greet", "version": "0.1.0", "scripts": {"test": "node --test"}}\n'
    ),
    "packages/greet/greet.test.mjs": (
        "import { test } from 'node:test';\nimport assert from 'node:assert';\n"
        "test('greets', () => assert.strictEqual(`hi ${'there'}`, 'hi there'));\n"
    ),
}

TESTS_COMMAND = "cargo test --offline && pnpm test"


async def test_the_polyglot_image_tests_a_rust_crate_and_a_pnpm_workspace_offline(
    real_docker, run_volume, tmp_path: Path
) -> None:
    image = _image("POLYGLOT")
    for name, text in SYNTHETIC_REPO.items():
        (tmp_path / "run" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "run" / name).write_text(text)
    (tmp_path / "run").chmod(0o777)  # the sandbox's uid writes target/ here
    client, created = real_docker
    spec = _spec(image, run_volume)
    session = await ContainerSandboxProvider(client=client).create(spec)
    created += [f"scf-sbx-{spec.agent_run_id}", f"forge-sbx-{spec.agent_run_id}"]
    try:
        out = await session.run(TESTS_COMMAND, cwd="/workspace", timeout_s=600)
    finally:
        await session.teardown(reason="completed")
    assert out.exit_code == 0, out.stdout + out.stderr
    assert "test tests::adds ... ok" in out.stdout
    assert re.search(r"^\S+ pass 1$", out.stdout, re.MULTILINE), out.stdout  # node --test summary
