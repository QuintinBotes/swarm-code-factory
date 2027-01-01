"""One GitHub issue to a pull request on the single-host Compose stack (#383).

Starts ``deploy/docker-compose.yml`` as docs/self-hosting/docker-compose.md says, and runs
the driver of the kind test (#369) against the edge, trusting Caddy's own root
certificate. Opt in: it spends model tokens and writes to the test repository. Once opted
in, anything missing fails it.

    SCF_INSTALL_E2E=1 uv run pytest deploy/tests/e2e -q -m install_e2e_compose

What it needs, and what one run costs: docs/self-hosting/testing-installs.md.
"""

from __future__ import annotations

import os
import secrets
import shutil
import ssl
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scf_contracts.env import getenv

DEPLOY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY / "e2e"))
import issue_to_pr as driver  # noqa: E402

#: Passes the CLI bridge's settings to the stack, which ``docker-compose.yml`` does not.
LOCAL_CLI_OVERLAY = DEPLOY / "e2e" / "docker-compose.local-cli.yml"

PROJECT = "scf-install-e2e"
EDGE = "https://localhost:18443"
#: Names one Docker host shares between stacks: this one's own, so that removing them
#: never touches another stack.
SHARED = {
    "SCF_WORKTREE_VOLUME": f"{PROJECT}_repos",
    "SCF_RUN_NETWORK": f"{PROJECT}_run_units",
    "SCF_SANDBOX_EGRESS_NETWORK": f"{PROJECT}_sandbox_egress",
}

pytestmark = [
    pytest.mark.install_e2e_compose,
    pytest.mark.skipif(
        getenv("SCF_INSTALL_E2E") != "1",
        reason="opt-in via SCF_INSTALL_E2E=1 (spends model tokens, writes to a repository)",
    ),
]


@pytest.fixture
def sandbox(tmp_path: Path) -> Iterator[Any]:
    """The test repository. Asked for before ``stack``, so it is cleaned up after it."""
    assert shutil.which("docker"), "docker is not installed"
    folder = Path(getenv("SCF_E2E_ARTIFACTS") or tmp_path / "artifacts")
    for prepared in driver.sandbox("compose", folder):
        subprocess.run(["bash", str(DEPLOY / "e2e" / "build_images.sh")], check=True)
        yield prepared


def _environment(
    settings: Any, folder: Path, bridge: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """What ``docker compose`` runs with, and the secrets made for this stack.

    The stack's settings are in an ``.env`` file only this user can read. The process gets
    none of this one's variables but these, so none of the test's own secrets slips in.
    """
    made = {
        "SCF_SECRET_KEY": secrets.token_urlsafe(32),
        "TEMPORAL_CODEC_KEY": secrets.token_urlsafe(32),
        "POSTGRES_PASSWORD": secrets.token_hex(16),
    }
    env_file = folder / "stack.env"
    lines = {
        **made,
        **SHARED,
        "SCF_IMAGE_REGISTRY": "swarm-code-factory",
        "SCF_VERSION": "0.1.0",
        "DOMAIN": "localhost",
        "CADDY_HTTP_PORT": "18080",
        "CADDY_HTTPS_PORT": "18443",
        "SCF_PUBLIC_URL": f"{EDGE}/api",
        "SCF_MODEL_PROVIDER": "anthropic",
        "SCF_MODEL_NAME": driver.BUILDER_MODEL,
        "SCF_AGENT_RUN_TOKEN_BUDGET": driver.TOKEN_BUDGET,
        "ANTHROPIC_API_KEY": settings.anthropic_key,
        "OPENAI_API_KEY": settings.openai_key,
        **bridge,
    }
    with os.fdopen(os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.writelines(f"{name}='{value}'\n" for name, value in lines.items())
    passed = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
    env = {name: os.environ[name] for name in passed if name in os.environ}
    return {**env, "COMPOSE_PROJECT_NAME": PROJECT, "COMPOSE_ENV_FILES": str(env_file)}, made


@pytest.fixture
def bridge(sandbox: Any, tmp_path: Path) -> Iterator[dict[str, str]]:
    """What makes the stack use this machine's ``claude`` and ``codex``, when asked to."""
    if not driver.local_cli():
        yield {}
        return
    with driver.cli_bridge(tmp_path / "bridge.log") as given:
        yield given


@pytest.fixture
def stack(sandbox: Any, bridge: dict[str, str], tmp_path: Path) -> Iterator[Any]:
    """``dc(*args)`` over a running, healthy stack; its logs are kept, all else goes."""
    settings, _tag, artifacts = sandbox
    env, made = _environment(settings, tmp_path, bridge)
    artifacts.known |= made | {k: v for k, v in bridge.items() if k.endswith("_TOKEN")}
    files = [DEPLOY / "docker-compose.yml", *([LOCAL_CLI_OVERLAY] if bridge else [])]
    chosen = [part for file in files for part in ("-f", str(file))]

    def run(*command: str, check: bool = True) -> str:
        ran = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
        output = driver.scrub(ran.stdout + ran.stderr, artifacts.known)
        assert not check or ran.returncode == 0, f"{command[:6]}: {output[-6000:]}"
        return ran.stdout

    def dc(*args: str, check: bool = True) -> str:
        return run("docker", "compose", *chosen, *args, check=check)

    try:
        dc("up", "-d", "--no-build")
        verify = str(DEPLOY / "scripts" / "verify_stack.py")
        run(sys.executable, verify, "--url", EDGE, "--wait", "600")
        yield dc
    finally:
        artifacts.write("ps.txt", dc("ps", "--all", check=False))
        artifacts.write("compose.log", dc("logs", "--no-color", "--timestamps", check=False))
        # A run and its sandboxes are not services of the stack: `down` leaves them, and
        # then cannot remove what they use.
        for used in (
            f"network={SHARED['SCF_RUN_NETWORK']}",
            f"volume={SHARED['SCF_WORKTREE_VOLUME']}",
        ):
            listed = ("docker", "ps", "--all", "--quiet", "--filter", used)
            if left := run(*listed, check=False).split():
                run("docker", "rm", "--force", *left, check=False)
        dc("down", "--volumes", "--remove-orphans", check=False)


def test_an_issue_becomes_a_pull_request_on_compose(
    sandbox: Any, stack: Any, tmp_path: Path
) -> None:
    settings, tag, artifacts = sandbox
    root = tmp_path / "caddy-root.crt"
    stack("cp", "caddy:/data/caddy/pki/authorities/local/root.crt", str(root))
    seed = ("api", "python", "-m", "scf_api.scripts.seed")
    printed = stack("exec", "-T", "-e", "SCF_SEED_ADMIN_KEY=1", *seed).splitlines()
    admin = next(
        printed[i + 2].strip() for i, line in enumerate(printed) if "Admin API key" in line
    )
    driver.issue_to_pull_request(
        f"{EDGE}/api",
        admin,
        settings,
        tag,
        artifacts,
        verify=ssl.create_default_context(cafile=str(root)),
        sandbox_kind="container",  # what docker-compose.yml sets by default
        # A call through a CLI takes up to a minute or so.
        wait_seconds=60 * 60 if driver.local_cli() else 20 * 60,
    )
