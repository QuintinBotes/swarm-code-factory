"""``scripts/lib/scf-env.sh``: the shell side of the SCF_* / FORGE_* fallback (#595).

The same rules as ``scf_contracts.env``: the new name wins, the old one is copied
over with one warning per name and never its value, and different values under
both names refuse.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scf_contracts.env import REMOVED_IN

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "lib" / "scf-env.sh"


def _run(env: dict[str, str], body: str) -> subprocess.CompletedProcess[str]:
    script = f'. "{HELPER}"\nscf_env_compat || exit $?\n{body}'
    return subprocess.run(
        ["sh", "-c", script],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_an_old_name_is_copied_to_the_new_one_with_one_warning() -> None:
    result = _run(
        {"FORGE_SPEC_ROOT": "/srv/specs-value"},
        'printf "%s\\n" "$SCF_SPEC_ROOT"\nscf_env_compat',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "/srv/specs-value\n"
    assert result.stderr == (
        f"FORGE_SPEC_ROOT is deprecated, set SCF_SPEC_ROOT (removed in {REMOVED_IN})\n"
    )


def test_a_new_name_is_readable_under_the_old_one_silently() -> None:
    result = _run({"SCF_SPEC_ROOT": "/srv/specs"}, 'printf "%s\\n" "$FORGE_SPEC_ROOT"')
    assert (result.returncode, result.stdout, result.stderr) == (0, "/srv/specs\n", "")


@pytest.mark.parametrize("same", [True, False])
def test_both_names_start_only_with_the_same_value(same: bool) -> None:
    result = _run(
        {"SCF_SPEC_ROOT": "/srv/a-value", "FORGE_SPEC_ROOT": "/srv/a-value" if same else "/b"},
        "echo started",
    )
    if same:
        assert (result.returncode, result.stdout, result.stderr) == (0, "started\n", "")
    else:
        assert result.returncode == 1
        assert result.stdout == ""
        assert "SCF_SPEC_ROOT and FORGE_SPEC_ROOT are both set" in result.stderr
        assert "a-value" not in result.stderr


def test_values_with_shell_characters_are_copied_verbatim() -> None:
    value = "a b \"c\" $d `e` 'f'"
    result = _run({"FORGE_X_PROBE": value}, 'printf "%s" "$SCF_X_PROBE"')
    assert result.stdout == value


def test_every_script_that_reads_a_project_variable_sources_the_helper() -> None:
    readers = [
        "deploy/scripts/backup.sh",
        "deploy/scripts/install-runtimes.sh",
        "deploy/scripts/pin-digests.sh",
        "deploy/scripts/preflight.sh",
        "deploy/scripts/restore.sh",
        "deploy/scripts/sbom.sh",
        "scripts/dev.sh",
    ]
    for path in readers:
        assert "scf_env_compat" in (ROOT / path).read_text(encoding="utf-8"), path
