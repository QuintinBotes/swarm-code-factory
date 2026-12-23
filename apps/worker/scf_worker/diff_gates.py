"""The gates on a governed run's diff, beside its declared checks (#187, #316, #390, #396).

``scf.run_checks`` judges the change from the merge base with the base branch to
the head commit: ``secret_scan``, ``dependency_check`` and ``sast`` (``scf_policy``'s
secret, dependency and SAST gates), ``test_integrity``, which finds tests the change
deletes, skips or hooks into, and ``scope``, which holds every changed path to the
default branch's ``write_rules`` and the task's ``allowed_paths``. Each is one check,
failed on a finding or when it could not verify, and recorded with the run as the
declared checks are. The
secret scan reads every commit and commit message, as the pull request carries them
all. What the gates allow comes from the default branch's policy, so a change cannot
loosen its own gates. They read the diff and the files; nothing from the change runs.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx

from scf_contracts import Policy
from scf_contracts.dtos import DiffGateRules, WriteRules
from scf_contracts.run_context import (
    INSTRUCTION_FILES_KEY,
    SCOPE_KEY,
    TEST_INTEGRITY_KEY,
    TESTS_MODIFIED_KEY,
)
from scf_policy.dependency_gate import (
    DEPENDENCY_CHECK,
    AdvisorySource,
    Ecosystem,
    RegistryClient,
    check_dependencies,
    is_manifest,
)
from scf_policy.diff_gate import (
    GateFinding,
    GateResult,
    added_lines,
    gate_result,
    is_test_file,
)
from scf_policy.evaluator import first_match
from scf_policy.sast_gate import SAST_CHECK, SAST_SUFFIXES, run_sast
from scf_policy.secret_gate import SECRET_SCAN_CHECK, scan_secrets
from scf_worker.held_out_check import changed_test_hooks
from scf_worker.run_workspace import CheckRun

__all__ = [
    "OUT_OF_SCOPE",
    "SCOPE_CHECK",
    "TESTS_WEAKENED",
    "TEST_INTEGRITY_CHECK",
    "PublicRegistry",
    "diff_gate_checks",
]

#: The check that finds tests a change deletes, skips or hooks into (#390).
TEST_INTEGRITY_CHECK = "test_integrity"
#: The pause reason when it finds any and the policy holds the run.
TESTS_WEAKENED = "tests_weakened"
#: The check of every changed path against ``write_rules`` and the task's paths (#396).
SCOPE_CHECK = "scope"
#: The pause reason when the change touches a path outside the task's ``allowed_paths``.
OUT_OF_SCOPE = "out_of_scope"
#: Files agents load as instructions, matched lower-cased (#396): a change to one
#: changes what later sessions are told, so the reviewer reads it first.
_INSTRUCTION_FILES = (
    "**/agents.md",
    "**/claude.md",
    "**/gemini.md",
    ".claude/**",
    ".cursor/rules/**",
    ".github/copilot-instructions.md",
    "contributing.md",
    ".github/contributing.md",
    "docs/contributing.md",
)

_GIT_TIMEOUT = 60.0


def _git(repo: Path, *args: str) -> str:
    """Git's output, with bytes that are not UTF-8 replaced: a binary file is content."""
    done = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(repo),
            "-c",
            "core.quotepath=false",
            *args,
        ],
        check=True,
        capture_output=True,
        timeout=_GIT_TIMEOUT,
    )
    return done.stdout.decode("utf-8", "replace")


def _at(repo: Path, ref: str, path: str) -> str | None:
    """``path`` at ``ref``, or ``None`` when it cannot be read (a gate cannot verify it)."""
    try:
        return _git(repo, "show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return None


def _blob(repo: Path, ref: str, path: str, mode: str) -> str | None:
    """``path`` at ``ref`` with git ``mode``: empty when absent, ``None`` unless a regular
    file (a symlink's blob is its target's name, not what an installer reads)."""
    if mode == "000000":
        return ""
    return _at(repo, ref, path) if mode in ("100644", "100755") else None


#: --text: a .gitattributes in the change cannot hide a file's lines as binary.
PATCH_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0")


def _secret_scan(
    mirror: Path, fork: str, head: str, rules: DiffGateRules, masked: set[str]
) -> GateResult:
    """Each commit's added lines, message and added paths: the pull request pushes them all.

    A path that holds a credential is added to ``masked``, to be kept out of what is stored.
    """
    findings: list[GateFinding] = []
    allowed: list[GateFinding] = []
    for commit in _git(mirror, "rev-list", "--reverse", f"{fork}..{head}").split():
        note = {"message": f"in commit {commit[:12]}"}
        message = _git(mirror, "log", "-1", "--format=%B", commit).split("\n")
        listing = _git(
            mirror, "diff", "--name-only", "--diff-filter=ACR", "-z", f"{commit}^", commit
        )
        paths = [p for p in listing.split("\0") if p]
        in_paths = scan_secrets({"file path": list(enumerate(paths, start=1))})  # no allowance
        masked.update(paths[f.line - 1] for f in in_paths.findings)
        for result in (
            scan_secrets(
                added_lines(_git(mirror, "diff", *PATCH_FLAGS, f"{commit}^", commit)),
                allowed_files=rules.secret_allowed_files,
            ),
            scan_secrets({"commit message": list(enumerate(message, start=1))}),  # no allowance
            in_paths,
        ):
            findings += [f.model_copy(update=note) for f in result.findings]
            allowed += [f.model_copy(update=note) for f in result.allowed]
    return gate_result(findings, allowed=allowed)


#: A Python test function, and a JavaScript or TypeScript ``it(...)`` or ``test(...)`` name.
_TEST_NAMES = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)"
    r"|(?<![.\w$])(?:it|test)[ \t]*\([ \t]*(['\"`])(.*?)\2",
    re.M,
)
#: Skip, expected-failure and focus markers, matched anywhere on an added line: in a
#: string or a comment too, as a false hold costs less than a missed weakening.
_MARKERS = re.compile(
    r"mark\.skip|skipif|xfail|pytest\.skip\(|unittest\.skip|\.skipTest\("
    r"|\b(?:it|describe|test)\.skip\b|\.only\(|\bxit\(|@Disabled"
)


#: What ``test_integrity`` finds, one rule each: the attestation counts each (#390).
_RULES = ("deleted_test_file", "removed_test", "skip_marker", "test_hook")


def _test_names(text: str) -> dict[str, list[int]]:
    """Each test name in ``text``, with the line of each test of that name."""
    names: dict[str, list[int]] = {}
    for m in _TEST_NAMES.finditer(text):
        names.setdefault(m.group(1) or m.group(3), []).append(text.count("\n", 0, m.start()) + 1)
    return names


def _test_integrity(
    mirror: Path, fork: str, head: str, raw: dict[str, list[str]], commands: list[str]
) -> tuple[list[GateFinding], list[str]]:
    """What ``fork...head`` does to the tests: its findings, and the test files it
    changes without a finding (the reviewer reads those first)."""
    findings: list[GateFinding] = []
    tests = {p: h[4] for p, h in raw.items() if is_test_file(p)}
    for path, status in tests.items():
        if status == "D":
            findings.append(GateFinding(file=path, line=0, rule="deleted_test_file"))
        elif status != "A":
            after = _test_names(_at(mirror, head, path) or "")
            findings += [
                GateFinding(file=path, line=lines[0], rule="removed_test", message=name)
                for name, lines in _test_names(_at(mirror, fork, path) or "").items()
                if len(lines) > len(after.get(name, []))
            ]
    for path, lines in added_lines(_git(mirror, "diff", *PATCH_FLAGS, fork, head)).items():
        if path in tests:
            findings += [
                GateFinding(file=path, line=n, rule="skip_marker", message=m.group())
                for n, text in lines
                if (m := _MARKERS.search(text))
            ]
    findings += [
        GateFinding(file=path, line=0, rule="test_hook")
        for path in changed_test_hooks(mirror, fork, head, commands)
    ]
    weakened = {f.file for f in findings}
    return findings, [p for p, s in tests.items() if s == "M" and p not in weakened]


def _masked(text: str, paths: set[str]) -> str:
    for path in sorted(paths, key=len, reverse=True):
        text = text.replace(path, "<a path holding a credential>")
    return text


def diff_gate_checks(
    mirror: Path,
    *,
    base: str,
    head: str,
    policy: Policy,
    registry: RegistryClient,
    advisories: AdvisorySource,
    allowed_paths: Sequence[str] = (),
) -> tuple[list[CheckRun], str | None, dict[str, Any]]:
    """Run the gates on ``base...head`` in ``mirror``, one check each.

    Also returns why to pause for a person, and what the check attempt records beside
    the checks. A gate the worker could not run (no analyser, no registry) is no fault
    of the builder's. Weakened tests pause too, unless ``diff_gates.test_integrity`` is
    ``report``: a builder that loosened its own tests is not asked to try again. So
    does a path outside the task's ``allowed_paths`` (#396): the builder cannot widen
    its own scope. The instruction files the change touches are recorded for the
    reviewer to read first.
    """
    rules = policy.diff_gates
    fork = _git(mirror, "merge-base", base, head).strip()
    listing = _git(mirror, "diff", "--raw", "--no-renames", "-z", fork, head).split("\0")
    # ":<old mode> <new mode> <old sha> <new sha> <status>", then the path
    raw = {path: header.split() for header, path in zip(listing[0::2], listing[1::2], strict=False)}
    # a symlink's blob is its target's name, and a type change is not the file it was
    regular = {p for p, h in raw.items() if h[1] in ("100644", "100755") and h[4] != "T"}
    manifests = {
        p: (_blob(mirror, fork, p, h[0][1:]), _blob(mirror, head, p, h[1]))
        for p, h in raw.items()
        if is_manifest(p)
    }
    if "pyproject.toml" not in manifests:  # the root's sources, unchanged: the same at both ends
        tree = _git(mirror, "ls-tree", "-z", head, "--", "pyproject.toml").split()
        root = _blob(mirror, head, "pyproject.toml", tree[0] if tree else "000000")
        manifests["pyproject.toml"] = (root, root)
    # NuGet's central versions, unchanged: what a changed project's versionless reference installs
    above = {
        str(d / "Directory.Packages.props") for p in manifests for d in PurePosixPath(p).parents
    }
    for path in above - manifests.keys():
        if tree := _git(mirror, "ls-tree", "-z", head, "--", path).split():
            central = _blob(mirror, head, path, tree[0])
            manifests[path] = (central, central)
    masked: set[str] = set()
    weakened, modified = _test_integrity(mirror, fork, head, raw, list(policy.commands.values()))
    hold = rules.test_integrity == "hold"
    scope, outside = _scope(list(raw), policy.write_rules, allowed_paths)
    gates: dict[str, Callable[[], GateResult]] = {
        SECRET_SCAN_CHECK: lambda: _secret_scan(mirror, fork, head, rules, masked),
        DEPENDENCY_CHECK: lambda: check_dependencies(
            list(raw),
            manifests,
            registry,
            advisories,
            min_age_days=rules.min_dependency_age_days,
            allowed_packages=rules.allowed_packages,
            vulnerability_severity=rules.vulnerability_severity,
            now=datetime.now(UTC),
        ),
        SAST_CHECK: lambda: run_sast(
            {
                p: _at(mirror, head, p) if p in regular else None
                for p, h in raw.items()
                if h[4] != "D" and p.endswith(SAST_SUFFIXES)
            },
            analyzer=rules.sast_analyzer,
            severity=rules.sast_severity,
        ),
        TEST_INTEGRITY_CHECK: lambda: (
            gate_result(weakened) if hold else gate_result([], allowed=weakened)
        ),
        SCOPE_CHECK: lambda: scope,
    }
    checks = []
    pause = None
    for name, gate in gates.items():
        started_at = datetime.now(UTC)
        result = gate()
        checks.append(
            CheckRun(
                id=name,
                exit_code=0 if result.passed else 1,
                timed_out=False,
                started_at=started_at,
                duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
                output_tail=_masked(result.report(), masked),
            )
        )
        if result.unavailable and pause is None:
            pause = _masked(f"could_not_verify: {name}: {'; '.join(result.unavailable)}", masked)
    if weakened and hold:
        pause = _masked(f"{TESTS_WEAKENED}: {_named(f.file for f in weakened)}", masked)
    if outside:
        pause = _masked(f"{OUT_OF_SCOPE}: {_named(outside)}", masked)
    counts = Counter(f.rule for f in weakened)
    verdict = "passed" if not weakened else "held" if hold else "reported"
    in_scope = "passed" if allowed_paths else "undeclared"  # undeclared: write_rules alone
    instructions = [
        p for p in raw if any(PurePosixPath(p.lower()).full_match(g) for g in _INSTRUCTION_FILES)
    ]
    return (
        checks,
        pause,
        {
            TEST_INTEGRITY_KEY: {"verdict": verdict, **{k: counts[k] for k in _RULES}},
            TESTS_MODIFIED_KEY: [_masked(p, masked) for p in modified],
            SCOPE_KEY: OUT_OF_SCOPE if outside else in_scope if scope.passed else scope.status,
            INSTRUCTION_FILES_KEY: [_masked(p, masked) for p in instructions],
        },
    )


def _named(files: Iterable[str]) -> str:
    """At most ten of ``files``, once each, and how many more."""
    unique = list(dict.fromkeys(files))
    return ", ".join(unique[:10]) + (f" and {len(unique) - 10} more" if len(unique) > 10 else "")


def _scope(
    paths: list[str], rules: WriteRules, allowed_paths: Sequence[str]
) -> tuple[GateResult, list[str]]:
    """Each changed path against the default branch's ``write_rules`` (deny, then allow,
    else denied; no allow rules at all allows every path not denied) and, when the task
    declares them, its ``allowed_paths``; and the paths outside the latter. A builder
    cannot widen its own scope, so those go to a person."""
    findings = []
    for path in paths:
        if denied := first_match(path, rules.deny):
            findings.append(GateFinding(file=path, line=0, rule=f"write_rules.deny:{denied}"))
        elif rules.allow and first_match(path, rules.allow) is None:
            findings.append(GateFinding(file=path, line=0, rule="write_rules.default_deny"))
    outside = [p for p in paths if allowed_paths and first_match(p, allowed_paths) is None]
    findings += [GateFinding(file=p, line=0, rule=OUT_OF_SCOPE) for p in outside]
    return gate_result(findings), outside


class PublicRegistry:
    """PyPI's and npm's public registries: the worker's :class:`RegistryClient`.

    On PyPI a version's time is its newest file not yanked (PyPI takes new files for an
    old release, and the installer picks the best match), and a range's the newest
    such file of any release, pre-releases included. On npm a version's time is its
    publication, and a range's its newest final release's. A PyPI pin matches its release ignoring
    trailing ``.0`` (``2.31`` is ``2.31.0``; shortcut: not full PEP 440 normalisation,
    which needs ``packaging``). A 404 is an unknown package; any other failure raises.
    """

    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, timeout: float = 10.0
    ) -> None:
        self._transport, self._timeout = transport, timeout

    def _get(self, url: str) -> Any:
        with httpx.Client(transport=self._transport, timeout=self._timeout) as http:
            response = http.get(url)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def published(self, ecosystem: Ecosystem, name: str, version: str | None) -> datetime | None:
        if ecosystem == "pypi":
            data = self._get(f"https://pypi.org/pypi/{quote(name, safe='')}/json")
            releases: dict[str, list[dict[str, Any]]] = (data or {}).get("releases", {})
            # a range: every release, as pip and uv fall back to a pre-release
            files = [
                f
                for v, fs in releases.items()
                if not version or _trimmed(v) == _trimmed(version)
                for f in fs
            ]
            # yanked files count only for a pin, the one case pip installs them
            files = [f for f in files if not f.get("yanked")] or (files if version else [])
            uploads = [datetime.fromisoformat(f["upload_time_iso_8601"]) for f in files]
            return max(uploads, default=None)
        data = self._get(f"https://registry.npmjs.org/{quote(name, safe='@')}") or {}
        versions = data.get("versions", {})
        times = {
            v: datetime.fromisoformat(t) for v, t in data.get("time", {}).items() if v in versions
        }
        if version:
            return times.get(version)
        return max((t for v, t in times.items() if _SEMVER_FINAL.fullmatch(v)), default=None)


_SEMVER_FINAL = re.compile(r"\d+\.\d+\.\d+")


def _trimmed(version: str) -> str:
    return re.sub(r"(?:\.0+)+$", "", version.lower())
