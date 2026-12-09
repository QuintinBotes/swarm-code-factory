"""A ``secrets.data`` key under the deprecated FORGE_ prefix still configures the chart (#595).

It is written to the Secret under its SCF_ name, replacing that name's default, and
never under both names: the processes refuse to start when both hold different values.
"""

from __future__ import annotations

import subprocess

import yaml
from helm_chart_lib import CHART_DIR, require_helm


def _render(*sets: str) -> subprocess.CompletedProcess[str]:
    args = [require_helm(), "template", "scf", str(CHART_DIR)]
    for item in sets:
        args += ["--set", item]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _secret(*sets: str) -> dict[str, str]:
    result = _render(*sets)
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    # The chart's own Secret; the bundled datastores' subcharts render theirs too.
    return next(d["stringData"] for d in docs if d["kind"] == "Secret" and "stringData" in d)


def test_an_old_key_replaces_the_new_default_and_is_not_written() -> None:
    data = _secret(
        "secrets.data.FORGE_SECRET_KEY=operator-value",
        "secrets.data.FORGE_MODEL_API_KEY=model-key",
    )
    assert data["SCF_SECRET_KEY"] == "operator-value"
    assert data["SCF_MODEL_API_KEY"] == "model-key"
    assert not [key for key in data if key.startswith("FORGE_")]


def test_an_empty_old_boot_critical_key_still_fails_closed() -> None:
    result = _render("secrets.data.FORGE_SECRET_KEY=")
    assert result.returncode != 0
    assert "secrets.data.SCF_SECRET_KEY is required" in result.stderr


def test_an_old_model_key_counts_as_configured_in_the_notes() -> None:
    result = subprocess.run(
        [
            require_helm(),
            "install",
            "scf",
            str(CHART_DIR),
            "--dry-run=client",
            "--set",
            "secrets.data.FORGE_MODEL_API_KEY=model-key",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "no model provider key configured" not in result.stdout
