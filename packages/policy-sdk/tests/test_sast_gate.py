"""#187 criterion 5: the SAST gate runs bandit (a dev dependency) over the changed files."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pydantic
import pytest

from scf_contracts import Policy
from scf_policy.loader import load_policy
from scf_policy.sast_gate import run_sast

SHELL = (
    "import subprocess\n\n\ndef run(command):\n    return subprocess.Popen(command, shell=True)\n"
)
YAML_LOAD = "import yaml\n\n\ndef read(text):\n    return yaml.load(text)\n"


def test_a_finding_at_the_configured_severity_fails_with_file_line_and_rule() -> None:
    result = run_sast({"app/run.py": SHELL}, severity="high")

    assert result.status == "failed"
    [finding] = result.findings
    assert (finding.file, finding.line, finding.rule) == ("app/run.py", 5, "B602")


def test_a_nosec_comment_in_the_change_does_not_silence_the_analyser() -> None:
    silenced = SHELL.replace("shell=True)", "shell=True)  # nosec")

    assert [f.rule for f in run_sast({"app/run.py": silenced}).findings] == ["B602"]


def test_a_finding_below_the_configured_severity_passes() -> None:
    files = {"app/config.py": YAML_LOAD}  # B506 is medium

    assert run_sast(files, severity="high").passed
    assert [f.rule for f in run_sast(files, severity="medium").findings] == ["B506"]


def test_only_the_changed_files_the_analyser_reads_are_analysed() -> None:
    result = run_sast({"app/clean.py": "VALUE = 1\n", "web/app.vue": "eval(input)\n"})

    assert result.passed and result.findings == []


def test_an_analyser_that_is_not_installed_cannot_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # an empty PATH: no bandit

    result = run_sast({"app/run.py": SHELL})

    assert result.status == "could_not_verify" and not result.passed
    # the worker's fault, not the change's: a person fixes it, not the builder
    assert (result.unavailable, result.reasons) == (["bandit is not installed on this worker"], [])


def test_a_change_with_no_file_to_analyse_needs_no_analyser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    assert run_sast({"README.md": "hello\n"}).passed


def test_a_file_the_analyser_cannot_read_cannot_verify() -> None:
    result = run_sast({"app/broken.py": "def broken(:\n"})

    assert result.status == "could_not_verify"
    assert result.reasons == ["app/broken.py: bandit could not read it"]


def test_a_changed_file_that_could_not_be_read_cannot_verify() -> None:
    result = run_sast({"app/run.py": None})

    assert result.status == "could_not_verify"
    assert result.reasons == ["app/run.py: not read as a regular file"]


def test_a_path_bandit_excludes_by_default_is_still_analysed() -> None:
    result = run_sast({".github/scripts/ci.py": SHELL, "tools/CVSsync.py": SHELL})

    assert sorted(f.file for f in result.findings) == [".github/scripts/ci.py", "tools/CVSsync.py"]


def test_a_file_the_analyser_did_not_report_on_cannot_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bandit"
    fake.write_text('#!/bin/sh\necho \'{"errors": [], "results": [], "metrics": {}}\'\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    result = run_sast({"app/run.py": SHELL})

    assert result.status == "could_not_verify"
    assert result.unavailable == ["app/run.py: bandit did not analyse it"]


def test_the_severity_and_analyser_are_policy_fields_with_a_default(tmp_path: Path) -> None:
    default = Policy(repo_id="r").diff_gates
    assert (default.sast_analyzer, default.sast_severity) == ("bandit", "high")
    (tmp_path / "policy.yaml").write_text("repo_id: r\ndiff_gates:\n  sast_severity: medium\n")
    assert load_policy(tmp_path / "policy.yaml").diff_gates.sast_severity == "medium"


@pytest.mark.parametrize(
    "block", ["sast_severity: critical", "sast_analyzer: semgrep", "sast_severities: low"]
)
def test_an_invalid_gate_block_is_refused_when_the_policy_loads(tmp_path: Path, block: str) -> None:
    (tmp_path / "policy.yaml").write_text(f"repo_id: r\ndiff_gates:\n  {block}\n")

    with pytest.raises(pydantic.ValidationError):
        load_policy(tmp_path / "policy.yaml")


# --- the other languages (#946): the mapping, with a stand-in for semgrep. The rules run
# on the real one in tests/security/test_sast_rules.py.


def _semgrep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str, code: int = 0) -> Path:
    """Put a semgrep on the PATH that prints ``report``, ``@`` standing for the directory
    it runs in, and records its arguments and environment."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "report").write_text(report)
    fake = bin_ / "semgrep"
    fake.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {bin_}/args\nenv > {bin_}/env\n'
        f'sed "s|@|$(pwd -P)|g" {bin_}/report\nexit {code}\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    return bin_


def _hit(path: str, severity: str) -> dict[str, object]:
    return {
        "check_id": "somewhere.scf_policy.csharp-weak-hash",
        "path": f"@/{path}",
        "start": {"line": 7},
        "extra": {"severity": severity, "message": "MD5."},
    }


def _found(
    *results: dict[str, object], scanned: tuple[str, ...] = ("a.cs",), **more: object
) -> str:
    paths = {"scanned": [f"@/{p}" for p in scanned]}
    return json.dumps({"results": results, "errors": [], "paths": paths, **more})


@pytest.mark.parametrize(
    ("semgrep", "policy", "status"),
    [
        ("ERROR", "high", "failed"),
        ("WARNING", "high", "passed"),
        ("WARNING", "medium", "failed"),
        ("INFO", "medium", "passed"),
        ("INFO", "low", "failed"),
    ],
)
def test_a_semgrep_finding_maps_to_the_same_severities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, semgrep: str, policy: str, status: str
) -> None:
    _semgrep(tmp_path, monkeypatch, _found(_hit("a.cs", semgrep)))

    result = run_sast({"a.cs": "class A {}\n"}, severity=policy)

    assert result.status == status
    if status == "failed":
        [finding] = result.findings
        assert (finding.file, finding.line, finding.rule) == ("a.cs", 7, "csharp-weak-hash")


def test_semgrep_gets_the_vendored_rules_no_network_options_and_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _semgrep(tmp_path, monkeypatch, _found(scanned=("web/a.mts.ts",)))
    monkeypatch.setenv("SCF_SECRET_KEY", "the-master-key")

    assert run_sast({"web/a.mts": "export {}\n"}).passed

    args = (ran / "args").read_text().splitlines()
    assert args[args.index("--config") + 1].endswith("scf_policy/sast_rules.yaml")
    assert {"--metrics=off", "--disable-version-check", "--disable-nosem"} <= set(args)
    assert "the-master-key" not in (ran / "env").read_text()


@pytest.mark.parametrize("other", ["web/a.mts.ts", "web/a.mts.ts/b.ts"])
@pytest.mark.parametrize("renamed_first", [True, False])
def test_a_file_that_would_overwrite_another_is_not_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: str, renamed_first: bool
) -> None:
    """``a.mts`` is analysed as ``a.mts.ts``, which the change may also hold."""
    _semgrep(tmp_path, monkeypatch, _found(scanned=("web/a.mts.ts", "web/a.mts.ts/b.ts")))
    order = ["web/a.mts", other] if renamed_first else [other, "web/a.mts"]

    result = run_sast(dict.fromkeys(order, "export {}\n"))

    assert result.status == "could_not_verify"
    assert result.reasons == [f"{order[1]}: clashes with another changed file"]


def _skipped(start: int, end: int) -> dict[str, object]:
    span = {"start": {"line": start}, "end": {"line": end}}
    return {"type": "PartialParsing", "path": "@/a.cs", "spans": [span]}


@pytest.mark.parametrize(
    ("report", "code", "why"),
    [
        (_found(scanned=()), 0, "a.cs: semgrep did not analyse it"),
        (_found(errors=[_skipped(2, 5)]), 0, "a.cs: semgrep could not read lines 2-5"),
        (_found(errors=[{"path": "@/a.cs"}]), 0, "a.cs: semgrep could not read it"),
        (_found(), 2, "semgrep exited 2"),
        ("", 0, "semgrep did not finish (JSONDecodeError)"),
    ],
)
def test_what_semgrep_does_not_analyse_is_never_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str, code: int, why: str
) -> None:
    _semgrep(tmp_path, monkeypatch, report, code)

    result = run_sast({"a.cs": "class A {}\n"})

    assert result.status == "could_not_verify"
    assert (result.unavailable, result.reasons) == ([why], [])


def test_syntax_skipped_inside_a_line_is_noted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A C# primary constructor, say: the rest of the file is analysed."""
    _semgrep(tmp_path, monkeypatch, _found(errors=[_skipped(3, 3)]))

    result = run_sast({"a.cs": "class A(int b) {}\n"})

    assert result.passed
    assert "- note: a.cs: semgrep skipped syntax it does not know on line 3" in result.report()


def test_both_analysers_judge_a_mixed_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = os.environ["PATH"]
    ran = _semgrep(tmp_path, monkeypatch, _found(_hit("a.cs", "ERROR")))
    monkeypatch.setenv("PATH", f"{ran}:{path}")

    result = run_sast({"app/run.py": SHELL, "a.cs": "class A {}\n"})

    assert [f.rule for f in result.findings] == ["B602", "csharp-weak-hash"]


def test_a_worker_without_semgrep_cannot_verify_another_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    result = run_sast({"src/A.cs": "class A {}\n"})

    assert result.unavailable == ["semgrep is not installed on this worker"]
