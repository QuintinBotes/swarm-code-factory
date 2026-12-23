"""Version single-source-of-truth guard (HARD-12, AC2).

Asserts that the root ``[project].version`` (the one true version), every member
``pyproject.toml`` version, both ``package.json`` versions, every package
``__init__.__version__``, and the compose ``SCF_VERSION`` default are all
byte-identical — and that ``[tool.commitizen].version_files`` lists exactly that
file set so ``cz bump`` can never silently leave one behind. Every other line of the
repository that names SCF's own version (image tags, the chart, compose files, docs) is
found by its shape and must be bumped too, or its file is in ``NOT_BUMPED``.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest
from rename_env_prefix import without_fallbacks

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOT_PYPROJECT = REPO_ROOT / "pyproject.toml"


# How a line names SCF's own version ({v}), as opposed to a dependency's version or prose
# such as "read until 0.2.0".
OWN_VERSION = (
    r"swarm-code-factory\S*[:-]{v}\b",  # an image, or a chart's label
    r"swarm-code-factory.*--version {v}\b",
    r"\bSCF_VERSION\b.*[^\w.]{v}\b",
    r"^(version|appVersion): \"?{v}\b",  # Chart.yaml
    r"\btag: \"?{v}\b",
    r"/(api|worker|web|mcp-gateway|file-reader):{v}\b",
    r"^(__version__|version) = \"{v}\"",
    r"\bversion=\"{v}\"",
    r"^  \"version\": \"{v}\"",  # package.json
    r"\"name\": \"[a-z-]*-mcp\", \"version\": \"{v}\"",
)
# Files that a bump leaves alone although they name the version, and why.
NOT_BUMPED = {
    "pyproject.toml": "the version provider: cz sets it",
    "uv.lock": "the pre_bump_hooks entry",
    "CHANGELOG.md": "history",
    "RELEASE_READINESS.md": "generated, with the version it was generated for",
    "deploy/build-manifest.json": "a record of one build, with its digests",
    "*.cdx.json": "generated for one build",
    "docs/benchmarks/*": "history",
    "docs/runbooks/release.md": "the owner's steps for one release",
    "docs/self-hosting/rename-to-swarm-code-factory.md": "history",
    "docs/superpowers/*": "history",
    "specs/*": "history",
    "apps/*/tests/*": "made-up input",
    "packages/*/tests/*": "made-up input",
    "packages/evaluation/scf_eval/benchmarks/*": "frozen data",
    "tests/test_changelog_and_commits.py": "made-up input",
    "tests/test_ci_supplychain.py": "made-up input",
    "tests/test_rename_env_prefix.py": "made-up input",
}


def _root_version() -> str:
    data = tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _member_pyprojects() -> list[Path]:
    return sorted(
        [*REPO_ROOT.glob("packages/*/pyproject.toml"), *REPO_ROOT.glob("apps/*/pyproject.toml")]
    )


def _package_inits() -> list[Path]:
    inits: list[Path] = []
    for base in ("packages", "apps"):
        for init in (REPO_ROOT / base).glob("*/scf_*/__init__.py"):
            if "__version__" in init.read_text(encoding="utf-8"):
                inits.append(init)
    return sorted(inits)


def _pyproject_version(path: Path) -> str:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _init_version(path: Path) -> str | None:
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', path.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else None


def _packagejson_version(path: Path) -> str:
    return str(json.loads(path.read_text(encoding="utf-8"))["version"])


def _compose_versions() -> list[str]:
    text = without_fallbacks(
        (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    )
    return re.findall(r"\$\{SCF_VERSION:-([^}]+)\}", text)


def _collect() -> dict[str, str]:
    """Map every version-bearing file (repo-relative) to its declared version."""

    versions: dict[str, str] = {"pyproject.toml": _root_version()}
    for p in _member_pyprojects():
        versions[str(p.relative_to(REPO_ROOT))] = _pyproject_version(p)
    for p in _package_inits():
        v = _init_version(p)
        assert v is not None, f"{p} matched the scan but has no parseable __version__"
        versions[str(p.relative_to(REPO_ROOT))] = v
    for name in ("package.json", "apps/web/package.json"):
        versions[name] = _packagejson_version(REPO_ROOT / name)
    for i, cv in enumerate(_compose_versions()):
        versions[f"deploy/docker-compose.yml#{i}"] = cv
    return versions


def test_all_versions_are_identical() -> None:
    root = _root_version()
    versions = _collect()
    mismatched = {f: v for f, v in versions.items() if v != root}
    assert not mismatched, f"version drift from root {root!r}: {mismatched}"


def test_commitizen_version_files_cover_every_version_bearing_file() -> None:
    data = tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))
    version_files = data["tool"]["commitizen"]["version_files"]
    covered = {entry.split(":", 1)[0] for entry in version_files}

    required: set[str] = set()
    for p in (*_member_pyprojects(), *_package_inits()):
        required.add(str(p.relative_to(REPO_ROOT)))
    required.add("package.json")
    required.add("apps/web/package.json")
    required.add("deploy/docker-compose.yml")
    # The root pyproject is the pep621 version PROVIDER, so it must NOT be a
    # version_files entry (cz bumps it directly).
    assert "pyproject.toml" not in covered

    missing = required - covered
    assert not missing, f"version_files is missing: {sorted(missing)}"


def test_commitizen_version_files_have_no_dead_entries() -> None:
    data = tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))
    version_files = data["tool"]["commitizen"]["version_files"]
    for entry in version_files:
        path = entry.split(":", 1)[0]
        assert (REPO_ROOT / path).is_file(), f"version_files points at a missing file: {path}"


def test_deliberate_desync_is_detected(tmp_path: Path) -> None:
    # Prove the guard actually catches drift: mutate a copied version and assert
    # the equality logic flags it.
    versions = _collect()
    root = _root_version()
    assert all(v == root for v in versions.values())  # sanity
    desynced = dict(versions)
    desynced["packages/db/pyproject.toml"] = "9.9.9"
    mismatched = {f: v for f, v in desynced.items() if v != root}
    assert mismatched == {"packages/db/pyproject.toml": "9.9.9"}


def test_expected_file_counts() -> None:
    # 23 packages + 4 apps = 27 member pyprojects, and one __version__ per package.
    assert len(_member_pyprojects()) == 27
    assert len(_package_inits()) == 27


def _bumped_lines() -> dict[str, dict[int, str]]:
    """The lines each version_files entry matches, by file and line number."""
    data = tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))
    found: dict[str, dict[int, str]] = {}
    for entry in data["tool"]["commitizen"]["version_files"]:
        path, _, regex = entry.partition(":")
        lines = (REPO_ROOT / path).read_text(encoding="utf-8").splitlines()
        matched = {n: line for n, line in enumerate(lines, 1) if re.search(regex, line)}
        assert any(_root_version() in line for line in matched.values()), f"{entry} bumps nothing"
        found.setdefault(path, {}).update(matched)
    return found


def _names_own_version(line: str, version: str) -> bool:
    return any(re.search(shape.replace("{v}", re.escape(version)), line) for shape in OWN_VERSION)


@pytest.mark.parametrize(
    ("line", "own"),
    [
        ("image: ghcr.io/quintinbotes/swarm-code-factory/api:99.9.9", True),
        ("SCF_VERSION=99.9.9", True),
        ("labels: {helm.sh/chart: swarm-code-factory-99.9.9}", True),
        ('  image: { repository: web, tag: "99.9.9" }', True),
        ('appVersion: "99.9.9"', True),
        ("The old names are read until 99.9.9.", False),
        ("image: otel/opentelemetry-collector-contrib:99.9.9", False),
        ("image: ghcr.io/quintinbotes/swarm-code-factory/api:99.9.91", False),
        ("ruff==99.9.9", False),
    ],
)
def test_the_scan_knows_scfs_own_version(line: str, own: bool) -> None:
    assert _names_own_version(line, "99.9.9") is own


def test_a_bump_reaches_every_line_that_names_scfs_version() -> None:
    version = _root_version()
    bumped = _bumped_lines()
    listed = subprocess.run(
        ["git", "grep", "-lIF", version], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    left_behind = [
        f"{path}:{n}"
        for path in listed.stdout.splitlines()
        if not any(fnmatch(path, pattern) for pattern in NOT_BUMPED)
        for n, line in enumerate((REPO_ROOT / path).read_text(encoding="utf-8").splitlines(), 1)
        if _names_own_version(line, version) and n not in bumped.get(path, {})
    ]
    assert not left_behind, f"add these to version_files in pyproject.toml: {left_behind}"


def test_a_bump_touches_no_other_version() -> None:
    # cz replaces the version as text, so 0.1.1 would also be found inside 10.1.1.
    version = _root_version()
    others = {
        f"{path}:{n}": sorted(set(re.findall(r"\d+\.\d+\.\d+", line)) - {version})
        for path, lines in _bumped_lines().items()
        for n, line in lines.items()
        if set(re.findall(r"\d+\.\d+\.\d+", line)) - {version}
    }
    assert not others, f"version_files also matches lines with other versions: {others}"
