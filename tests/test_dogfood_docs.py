"""``docs/dogfood/README.md``: its policy denies what it says, and its output is real (#201)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scf_api.cli import main

README = Path(__file__).resolve().parents[1] / "docs" / "dogfood" / "README.md"


def test_the_documented_policy_run_is_what_the_documented_files_print(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = README.read_text()
    policy, suite = re.findall(r"^```yaml\n(.*?)^```", text, re.M | re.S)
    [console] = re.findall(r"^```console\n(.*?)^```", text, re.M | re.S)
    (tmp_path / ".scf").mkdir()
    (tmp_path / ".scf" / "policy.yaml").write_text(policy)
    (tmp_path / ".scf" / "policy.tests.yaml").write_text(suite)
    [paths] = re.findall(r"^\$ for path in (.*); do$", console, re.M)

    assert main(["policy", "test", str(tmp_path)]) == 0
    for path in paths.split():
        simulate = ["policy", "simulate", str(tmp_path), "--action", "write_file", "--path", path]
        assert main(simulate) == 0

    documented = [line for line in console.splitlines() if not line.startswith(("$", ">"))]
    assert capsys.readouterr().out.splitlines() == documented
    assert sum("effect=deny" in line for line in documented) == len(paths.split())
