"""One GitHub issue to a pull request on a fresh kind install (#369).

Creates a cluster, installs the chart with the evaluation Postgres, Redis and Temporal,
and runs ``deploy/e2e/issue_to_pr.py`` against it. Opt in: it spends model tokens and
writes to the test repository. Once opted in, anything missing fails it.

    SCF_INSTALL_E2E=1 uv run pytest deploy/helm/tests/e2e -q -m install_e2e

What it needs, and what one run costs: docs/self-hosting/testing-installs.md.
"""

from __future__ import annotations

import base64
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from test_kind_install import (  # noqa: F401  # `cluster` is a fixture
    CHART_DIR,
    DOCKER,
    E2E_VALUES,
    HELM,
    KIND,
    KUBECTL,
    NAMESPACE,
    NODE_DIR,
    RELEASE,
    REPO_ROOT,
    SANDBOX_IMAGE,
    SANDBOX_NAMESPACE,
    VALUES_KIND,
    _admin_token,
    _api_url,
    _apply,
    _helm,
    _load_image,
    _run,
    _worktree_claim,
    cluster,
)

from scf_contracts.env import getenv

E2E = REPO_ROOT / "deploy" / "e2e"
sys.path.insert(0, str(E2E))
import issue_to_pr as driver  # noqa: E402

pytestmark = [
    pytest.mark.install_e2e,
    pytest.mark.skipif(
        getenv("SCF_INSTALL_E2E") != "1",
        reason="opt-in via SCF_INSTALL_E2E=1 (spends model tokens, writes to a repository)",
    ),
]


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    """The test repository. Asked for before ``cluster``, so it is cleaned up after it."""
    missing = [n for n in ("kind", "helm", "kubectl", "docker") if not globals()[n.upper()]]
    assert not missing, f"not installed: {', '.join(missing)}"
    folder = Path(getenv("SCF_E2E_ARTIFACTS") or tmp_path_factory.mktemp("artifacts"))
    for prepared in driver.sandbox("kind", folder):
        subprocess.run(["bash", str(E2E / "build_images.sh")], check=True)
        yield prepared


@pytest.fixture(scope="module")
def bridge(sandbox: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    """What makes the install use this machine's ``claude`` and ``codex``, when asked to."""
    if not driver.local_cli():
        yield {}
        return
    with driver.cli_bridge(tmp_path_factory.mktemp("bridge") / "bridge.log") as given:
        yield given


def _bridge_values(node: str, bridge: dict[str, str]) -> dict[str, Any]:
    """Lets a run pod reach the bridge, on the address the cluster has for this machine.

    That is then the one outside address a run reaches and its sandbox may not, so the check
    of the sandbox's network policy uses it too.
    """
    url = urlsplit(bridge["SCF_CLI_BRIDGE_URL"])
    found = _run([DOCKER, "exec", node, "getent", "ahostsv4", str(url.hostname)])
    assert found.returncode == 0, f"{url.hostname}: {found.stderr}"
    address = found.stdout.split()[0]
    rule = {
        "to": [{"ipBlock": {"cidr": f"{address}/32"}}],
        "ports": [{"protocol": "TCP", "port": url.port}],
    }
    return {
        "runs": {"egress": {"model": [rule]}},
        "sandbox": {"kubernetes": {"policyCheckAddress": f"{address}:{url.port}"}},
    }


def _private_values(
    settings: Any, folder: Path, bridge: dict[str, str], node: str
) -> tuple[Path, dict[str, str]]:
    """The install's secrets, in a file only this user can read: argv is public."""
    made = {
        name: secrets.token_hex(32)
        for name in (
            "SCF_SECRET_KEY",
            "AUTH_SECRET",
            "API_KEY_PEPPER",
            "INTERNAL_SERVICE_TOKEN",
            "POSTGRES_PASSWORD",
            "TEMPORAL_CODEC_KEY",
        )
    }
    made["SCF_VAULT_KEYS"] = f"1:{base64.b64encode(secrets.token_bytes(32)).decode()}"
    data = {
        **made,
        "ANTHROPIC_API_KEY": settings.anthropic_key,
        "OPENAI_API_KEY": settings.openai_key,
        "SCF_AGENT_RUN_TOKEN_BUDGET": str(driver.TOKEN_BUDGET),
        **bridge,
    }
    values: dict[str, Any] = {"secrets": {"data": data}}
    if bridge:
        values |= _bridge_values(node, bridge)
    path = folder / "values.yaml"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        yaml.safe_dump(values, file)
    return path, made


def _diagnose(ctx: str, artifacts: Any) -> None:
    """Pods, Jobs, events and every pod's log. Never a Secret or an environment."""
    for namespace in (NAMESPACE, SANDBOX_NAMESPACE):
        kubectl = [KUBECTL, "--context", ctx, "-n", namespace]
        state = _run([*kubectl, "get", "pods,jobs,events", "-o", "wide"])
        artifacts.write(f"{namespace}-state.txt", state.stdout + state.stderr)
        for pod in _run([*kubectl, "get", "pods", "-o", "name"]).stdout.split():
            log = _run([*kubectl, "logs", pod, "--all-containers", "--prefix"])
            artifacts.write(f"{pod.removeprefix('pod/')}.log", log.stdout + log.stderr)


def test_an_issue_becomes_a_pull_request_on_kind(
    sandbox: Any,
    bridge: dict[str, str],
    cluster: str,  # noqa: F811
    tmp_path: Path,
) -> None:
    settings, tag, artifacts = sandbox
    ctx, name = cluster, cluster.removeprefix("kind-")
    values, made = _private_values(settings, tmp_path, bridge, f"{name}-control-plane")
    artifacts.known |= made | {k: v for k, v in bridge.items() if k.endswith("_TOKEN")}
    try:
        directory = ["mkdir", "-p", "-m", "0777", NODE_DIR]
        node = _run([DOCKER, "exec", f"{name}-control-plane", *directory])
        assert node.returncode == 0, node.stderr
        _load_image(name, SANDBOX_IMAGE, tmp_path)
        _apply(ctx, _worktree_claim(NAMESPACE))
        overlay = E2E_VALUES / "values.install-e2e.yaml"
        files = [f"--values={path}" for path in (VALUES_KIND, overlay, values)]
        installed = _helm(
            ctx, "install", RELEASE, str(CHART_DIR), *files, "--wait", "--timeout", "15m"
        )
        output = driver.scrub(installed.stdout + installed.stderr, artifacts.known)
        assert installed.returncode == 0, output
        _apply(ctx, _worktree_claim(SANDBOX_NAMESPACE))
        with _api_url(ctx) as base:
            driver.issue_to_pull_request(
                base,
                _admin_token(ctx),
                settings,
                tag,
                artifacts,
                # A call through a CLI takes up to a minute or so.
                wait_seconds=60 * 60 if driver.local_cli() else 20 * 60,
            )
    finally:
        _diagnose(ctx, artifacts)
