"""#407 — upgrade the production compose stack from the previous release, populated.

Runs ``deploy/scripts/upgrade-test.sh``: previous release up, seed through the
API, ``backup.sh``, the steps of docs/self-hosting/upgrade.md, verify, then
``restore.sh`` the pre-upgrade backup into a fresh stack with the same key and
verify again. Skips, naming the missing release, until a ``v*`` tag exists.

Opt in (it builds two versions' images and runs three stacks):

    FORGE_UPGRADE_E2E=1 uv run pytest deploy/tests/e2e -q -m upgrade_e2e

``UPGRADE_FROM=<git ref>`` tests from a commit instead of the previous tag.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from scf_contracts.env import getenv

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "upgrade-test.sh"

pytestmark = [
    pytest.mark.upgrade_e2e,
    pytest.mark.skipif(shutil.which("docker") is None, reason="requires a Docker daemon"),
    pytest.mark.skipif(
        getenv("FORGE_UPGRADE_E2E") != "1",
        reason="opt-in via FORGE_UPGRADE_E2E=1 (builds two releases and runs three stacks)",
    ),
]


def test_compose_upgrade_keeps_seeded_data() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True, timeout=3600, check=False
    )
    output = result.stdout + result.stderr
    skip = next((line for line in output.splitlines() if line.startswith("UPGRADE SKIP")), None)
    if skip:
        pytest.skip(skip)
    assert result.returncode == 0, output[-8000:]
    assert output.count("VERIFY OK") == 3, output[-8000:]
