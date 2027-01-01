"""Supply-chain hygiene of CI (HARD-12, AC10).

Every `uses:` in every workflow must be pinned to a 40-hex commit SHA (a floating
`@v4` tag can be silently repointed to malicious code), and the release workflow
must declare the OIDC/attestation permissions and carry the keyless signing +
provenance steps that make a release verifiable.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))

# owner/repo(/subdir)@ref  — capture the ref; local (./…) and docker:// uses are exempt.
_USES_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s@]+)@([^\s#]+)", re.MULTILINE)
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def test_workflows_exist() -> None:
    names = {p.name for p in WORKFLOWS}
    assert {"ci.yml", "release.yml"} <= names


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_sha_pinned(workflow: Path) -> None:
    text = workflow.read_text(encoding="utf-8")
    unpinned: list[str] = []
    for ref_owner, ref in _USES_RE.findall(text):
        if ref_owner.startswith("./") or ref_owner.startswith("docker://"):
            continue
        if not _SHA_RE.match(ref):
            unpinned.append(f"{ref_owner}@{ref}")
    assert not unpinned, f"{workflow.name}: floating (non-SHA) action pins: {unpinned}"


def test_release_workflow_has_oidc_permissions_and_signing() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "id-token: write" in text, "release.yml must request OIDC id-token for keyless signing"
    assert "attestations: write" in text, "release.yml must request attestations:write"
    assert "contents: write" in text, "release.yml must be able to create the Release"
    assert "attest-build-provenance" in text, "release.yml must generate SLSA provenance"
    assert "cosign sign" in text, "release.yml must keyless-sign the images"
    # Keyless: no private key material must be referenced.
    assert "cosign.key" not in text
    assert "COSIGN_PRIVATE_KEY" not in text
    # #370: a failed push, attestation or signature fails the release.
    assert "continue-on-error" not in text
    assert "|| echo" not in text
    assert "push-to-registry: true" in text, "provenance must be pushed next to the image"


def _gate_job(workflow: str, job: str) -> dict[str, Any]:
    text = (REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"][job]


def _release_step(name: str) -> str:
    return next(
        s["run"]
        for s in _gate_job("release.yml", "release")["steps"]
        if s.get("name", "").startswith(name)
    )


def test_the_release_gate_has_the_services_ci_tests_with() -> None:
    """#938: the suite needs what CI gives it, and pnpm refuses a second version."""
    gate, tests = _gate_job("release.yml", "release"), _gate_job("ci.yml", "python-tests")
    assert gate["services"] == tests["services"]
    assert gate["env"] == tests["env"]
    [pnpm] = [s for s in gate["steps"] if "pnpm/action-setup" in s.get("uses", "")]
    assert "with" not in pnpm


def test_the_release_notes_are_this_versions_changelog_section(tmp_path: Path) -> None:
    """#938: the workflow's own step, on the real CHANGELOG and on one without the section."""
    version = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    def notes(text: str) -> tuple[int, str]:
        (tmp_path / "CHANGELOG.md").write_text(text, encoding="utf-8")
        done = subprocess.run(
            ["bash", "-e", "-c", _release_step("Release notes")],
            cwd=tmp_path,
            env={**os.environ, "GITHUB_REF_NAME": f"v{version}"},
            check=False,
        )
        return done.returncode, (tmp_path / "RELEASE_NOTES.md").read_text(encoding="utf-8")

    older = "\n## v0.0.1\n\nolder\n"
    code, body = notes(changelog + older)
    assert code == 0 and body.strip() and "older" not in body and "\n## " not in body
    assert notes("# Changelog\n" + older)[0] == 1


@pytest.mark.parametrize(
    ("ref_type", "given", "published"),
    [
        ("tag", "", "0.1.0"),
        ("branch", "0.2.0-rc.1", "0.2.0-rc.1"),
        ("branch", "", None),
        ("branch", "0.1.0", None),
    ],
)
def test_a_released_version_is_published_only_from_its_tag(
    tmp_path: Path, ref_type: str, given: str, published: str | None
) -> None:
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho 0.1.0\n")
    uv.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    done = subprocess.run(
        ["bash", "-e", "-c", _release_step("Release version")],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REF_TYPE": ref_type,
            "INPUT_VERSION": given,
        },
        check=False,
    )
    assert (done.returncode == 0) == (published is not None)
    assert output.read_text() == (f"version={published}\n" if published else "")


@pytest.mark.parametrize(
    ("ref", "mode"),
    [
        ("refs/tags/v0.1.0", "--report-only"),
        ("refs/tags/v0.1.1", "--report-only"),
        ("refs/tags/v0.1.2", "--check"),
        ("refs/tags/v0.1.10", "--check"),
        ("refs/heads/v0.1.1", "--check"),
        ("refs/heads/main", "--check"),
    ],
)
def test_only_the_first_two_versions_are_let_past_its_unmet_gates(
    tmp_path: Path, ref: str, mode: str
) -> None:
    """#938: the owner's exception is for the tags v0.1.0 and v0.1.1 and nothing else."""
    steps = _gate_job("release.yml", "release")["steps"]
    [run] = [s["run"] for s in steps if "scf-release-readiness" in s.get("run", "")]
    (tmp_path / "uv").write_text('#!/bin/sh\necho "$@"\n')
    (tmp_path / "uv").chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_REF": ref}
    done = subprocess.run(["bash", "-ec", run], env=env, capture_output=True, text=True, check=True)
    assert f"--bar production {mode} " in done.stdout


def test_ci_workflow_lints_commits_and_runs_readiness() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "cz check" in text, "ci.yml must lint commit messages with cz check"
    assert "scf-release-readiness" in text, "ci.yml must run the readiness report on PRs"


def test_ci_workflow_runs_the_browser_end_to_end_suite() -> None:
    """#223: jsdom cannot see a CSP that blocks hydration; only the browser suite can."""
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    steps = [[str(step.get("run", "")) for step in job.get("steps", [])] for job in jobs.values()]
    e2e = [runs for runs in steps if any("playwright install" in run for run in runs)]
    assert e2e, "ci.yml needs a job that installs the Playwright browser"
    assert any("test:e2e" in run for runs in e2e for run in runs), (
        "the job that installs the browser must run the web test:e2e script"
    )


def test_the_python_test_parts_leave_no_folder_out() -> None:
    """`rest` ignores exactly the folders that the other parts name, each a real one."""
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    runs = {
        p["part"]: p["run"].split() for p in jobs["python-tests"]["strategy"]["matrix"]["include"]
    }
    rest = runs.pop("rest")
    # The API's tests are two parts: what the one ignores is all that the other runs.
    [late] = [arg for arg in runs.pop("api n-z") if arg.startswith("apps/")]
    assert runs["api"][-1] == f"--ignore-glob='{late}'"
    ignored = [arg.removeprefix("--ignore=") for arg in rest if arg.startswith("--ignore=")]
    named = [arg for run in runs.values() for arg in run if arg.startswith(("apps/", "packages/"))]
    assert sorted(named) == sorted(ignored)
    assert all((REPO_ROOT / folder).is_dir() for folder in named)
    assert [arg for arg in rest if not arg.startswith("--ignore=")] == ["uv", "run", "pytest", "-q"]


def _find_previous_release(tmp_path: Path, tag: str | None, private: str = "") -> tuple[str, str]:
    """Run helm-chart.yml's step in a repository of two commits: its log and its output."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "PRIVATE": private,
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    (tmp_path / "output").touch()
    for tool in ("helm", "docker"):
        stub = tmp_path / tool
        stub.write_text(
            '#!/bin/sh\n[ -z "$PRIVATE" ] && exit 0\n'
            'case "$*" in *"$PRIVATE"*) echo "denied" >&2; exit 1 ;; esac\n'
        )
        stub.chmod(0o755)

    def git(*args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        subprocess.run(["git", *identity, *args], cwd=repo, env=env, check=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "one")
    if tag:
        git("tag", tag)
    git("commit", "-q", "--allow-empty", "-m", "two")
    git("tag", "v9.9.9")  # the release being made: not a previous one
    step = next(
        s for s in _gate_job("helm-chart.yml", "previous-release")["steps"] if s.get("id") == "find"
    )
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=repo, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout, (tmp_path / "output").read_text()


def test_the_kind_upgrade_is_skipped_with_a_notice_until_there_is_a_release(tmp_path: Path) -> None:
    log, output = _find_previous_release(tmp_path, None)
    assert log.startswith("::notice ") and "no v* tag" in log
    assert output == ""


def test_the_kind_upgrade_starts_from_the_tag_before_this_commit(tmp_path: Path) -> None:
    log, output = _find_previous_release(tmp_path, "v0.1.0")
    assert output == "tag=v0.1.0\n"
    assert "::" not in log


@pytest.mark.parametrize("private", ["charts/swarm-code-factory", "swarm-code-factory/web"])
def test_the_kind_upgrade_says_so_when_the_packages_are_private(
    tmp_path: Path, private: str
) -> None:
    log, output = _find_previous_release(tmp_path, "v0.1.0", private)
    assert log.startswith("::warning ") and "still private" in log
    assert f"without a login: {private}." in log
    assert output == ""


def test_the_kind_upgrade_job_waits_for_a_release_and_the_smoke_job_does_not() -> None:
    upgrade = _gate_job("helm-chart.yml", "helm-upgrade")
    assert upgrade["needs"] == "previous-release"
    assert upgrade["if"] == "needs.previous-release.outputs.tag != ''"
    assert "needs" not in _gate_job("helm-chart.yml", "helm-kind")
    # The tag is looked for in the history, so a shallow checkout would always skip.
    for workflow, job in (
        ("helm-chart.yml", "previous-release"),
        ("helm-chart.yml", "helm-upgrade"),
        ("deploy-nightly.yml", "upgrade"),
    ):
        assert _gate_job(workflow, job)["steps"][0]["with"]["fetch-depth"] == 0
