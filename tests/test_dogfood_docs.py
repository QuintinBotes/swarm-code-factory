"""``docs/dogfood/README.md``: the repository's policy denies what it says (#201)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scf_api.cli import main

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "docs" / "dogfood" / "README.md"


def test_the_documented_policy_run_is_what_the_repositorys_policy_prints(
    capsys: pytest.CaptureFixture[str],
) -> None:
    [console] = re.findall(r"^```console\n(.*?)^```", README.read_text(), re.M | re.S)
    [paths] = re.findall(r"^\$ for path in (.*); do$", console, re.M)

    assert main(["policy", "test", str(ROOT)]) == 0
    for path in paths.split():
        simulate = ["policy", "simulate", str(ROOT), "--action", "write_file", "--path", path]
        assert main(simulate) == 0

    documented = [line for line in console.splitlines() if not line.startswith(("$", ">"))]
    assert capsys.readouterr().out.splitlines() == documented
    assert sum("effect=deny" in line for line in documented) == len(paths.split())
