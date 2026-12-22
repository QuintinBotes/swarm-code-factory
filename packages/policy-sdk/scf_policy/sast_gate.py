"""The SAST gate on an agent's diff (#187, #946, spec 003 FR-019).

It runs the analysers over the changed files they read (``bandit``: Python files;
``semgrep``: JavaScript, TypeScript, C#, Go, Java and Rust, with the rules in
``sast_rules.yaml`` and no network), written to a temporary directory, and fails on a
finding at or above the configured severity. ``# nosec`` and ``nosemgrep`` comments are
ignored: the change under review cannot silence its own analyser. An analyser that is
not installed, does not finish, or cannot read a file gives ``could_not_verify``.
Nothing from the change is executed: the analysers parse the source.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from scf_policy.diff_gate import GateFinding, GateResult, gate_result

__all__ = ["PYTHON_SUFFIXES", "SAST_CHECK", "SAST_SUFFIXES", "run_sast"]

#: The named check the SAST gate contributes to a run's check set.
SAST_CHECK = "sast"
#: The files bandit reads.
PYTHON_SUFFIXES = (".py",)
#: The files either analyser reads.
SAST_SUFFIXES = (
    *PYTHON_SUFFIXES,
    *(".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"),
    *(".cs", ".go", ".java", ".rs"),
)
SAST_TIMEOUT_SECONDS = 300

_RANK = {"low": 0, "medium": 1, "high": 2}
_RULES = Path(__file__).with_name("sast_rules.yaml")
_SEMGREP_LEVEL = {"INFO": "low", "WARNING": "medium", "ERROR": "high"}


def run_sast(
    files: dict[str, str | None], *, analyzer: str = "bandit", severity: str = "high"
) -> GateResult:
    """Analyse ``files`` (``{path: text}`` of the changed files): Python with ``analyzer``,
    the other languages with semgrep.

    ``None`` is a file the caller could not read as a regular file (a symlink, a
    submodule, an unreadable path): it cannot be verified.
    """
    targets = {path: text for path, text in files.items() if path.endswith(SAST_SUFFIXES)}
    unread = [
        f"{path}: not read as a regular file" for path, text in targets.items() if text is None
    ]
    if unread or not targets:
        return gate_result([], reasons=unread)
    results = []
    with tempfile.TemporaryDirectory(prefix="scf-sast-") as tmp:
        root = Path(tmp).resolve() / "change"
        python: dict[str, str] = {}
        other: dict[str, str] = {}
        for path, text in targets.items():
            # semgrep knows TypeScript by .ts and .tsx only
            target = (root / (f"{path}.ts" if path.endswith((".mts", ".cts")) else path)).resolve()
            if not target.is_relative_to(root):
                return gate_result([], reasons=[f"{path}: not a path inside the repository"])
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("x", encoding="utf-8") as file:
                    file.write(text or "")
            except (FileExistsError, NotADirectoryError):  # one would hide the other
                return gate_result([], reasons=[f"{path}: clashes with another changed file"])
            (python if path.endswith(PYTHON_SUFFIXES) else other)[str(target)] = path
        if python:
            results.append(_bandit(root, python, analyzer, _RANK[severity]))
        if other:
            results.append(_semgrep(root, other, _RANK[severity]))
    return gate_result(
        [f for r in results for f in r.findings],
        reasons=[w for r in results for w in r.reasons],
        unavailable=[w for r in results for w in r.unavailable],
        notes=[n for r in results for n in r.notes],
    )


def _report(
    name: str, args: list[str], root: Path, env: dict[str, str] | None = None
) -> dict[str, Any] | str:
    """The JSON report of the analyser ``name``, or why there is none."""
    binary = shutil.which(name)
    if binary is None:
        return f"{name} is not installed on this worker"
    try:
        done = subprocess.run(  # nosec B603  # an analyser with an argv list; no shell
            [binary, *args],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=SAST_TIMEOUT_SECONDS,
        )
        report = json.loads(done.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        return f"{name} did not finish ({type(exc).__name__})"
    if done.returncode not in (0, 1) or not isinstance(report, dict):
        return f"{name} exited {done.returncode}"
    return report


def _bandit(root: Path, written: dict[str, str], analyzer: str, floor: int) -> GateResult:
    # --exclude "": by default bandit skips any path holding ".git", "CVS", "__pycache__"
    args = ["--format", "json", "--quiet", "--ignore-nosec", "--exclude", "", *written]
    report = _report(analyzer, args, root)
    if isinstance(report, str):
        return gate_result([], unavailable=[report])
    errored = [e.get("filename") for e in report.get("errors", [])]
    reasons = [f"{written.get(f, f)}: {analyzer} could not read it" for f in errored]
    skipped = [
        f"{path}: {analyzer} did not analyse it"
        for name, path in written.items()
        if name not in report.get("metrics", {}) and name not in errored
    ]
    findings = [
        GateFinding(
            file=written.get(r["filename"], r["filename"]),
            line=r["line_number"],
            rule=r["test_id"],
            # the rule's name, not its text: bandit's text can quote a hard-coded password
            message=f"{r['issue_severity'].lower()}: {r['test_name']}",
        )
        for r in report.get("results", [])
        if _RANK.get(str(r.get("issue_severity")).lower(), 2) >= floor
    ]
    return gate_result(findings, reasons=reasons, unavailable=skipped)


def _semgrep(root: Path, written: dict[str, str], floor: int) -> GateResult:
    """Its parser lags new syntax: code it skips inside a line is noted, whole lines it
    skips are not verified, which the change's author cannot fix, so a person is asked."""
    args = ["scan", "--json", "--quiet", "--config", str(_RULES), "--metrics=off"]
    args += ["--disable-version-check", "--disable-nosem", "--no-git-ignore"]
    args += ["--max-target-bytes=0", "--x-ignore-semgrepignore-files", *written]
    # none of the worker's secrets, and a home it can write its settings to
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root.parent), "LANG": "C.UTF-8"}
    report = _report("semgrep", args, root, env)
    if isinstance(report, str):
        return gate_result([], unavailable=[report])
    scanned = set((report.get("paths") or {}).get("scanned", []))
    down = [f"{p}: semgrep did not analyse it" for n, p in written.items() if n not in scanned]
    notes = []
    for error in report.get("errors", []):
        path = written.get(str(error.get("path")), "a changed file")
        spans = [(s["start"]["line"], s["end"]["line"]) for s in error.get("spans") or []]
        lines = ", ".join(sorted({str(a) if a == b else f"{a}-{b}" for a, b in spans}))
        if spans and all(a == b for a, b in spans):
            notes.append(f"{path}: semgrep skipped syntax it does not know on line {lines}")
        else:
            down.append(f"{path}: semgrep could not read {f'lines {lines}' if lines else 'it'}")
    findings = [
        GateFinding(
            file=written.get(r["path"], r["path"]),
            line=r["start"]["line"],
            rule=r["check_id"].rsplit(".", 1)[-1],
            message=f"{level}: {r['extra']['message']}",
        )
        for r in report.get("results", [])
        if _RANK[level := _SEMGREP_LEVEL.get(r["extra"]["severity"], "high")] >= floor
    ]
    return gate_result(findings, unavailable=list(dict.fromkeys(down)), notes=notes)
