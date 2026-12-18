"""A report run reads and measures a repository, and changes nothing (#649)."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from scf_agent.sandbox import LocalSandboxProvider
from scf_agent.sandbox.settings import SandboxSettings
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_contracts import (
    AgentObjective,
    ModelResponse,
    RunStatus,
    SandboxKind,
    SandboxSession,
    SandboxSpec,
)
from scf_worker import agent_runner as agent_runner_module
from scf_worker import run_workspace as run_workspace_module
from scf_worker.agent_runner import _refuse_ungoverned_run, run_agent_task
from scf_worker.report_run import report_workspace

POLICY = """\
repo_id: sample
languages: [go]
commands:
  count: ls README.md && echo counted
  lint: exit 3
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path, policy: str | None = POLICY) -> Path:
    root = tmp_path / "sample"
    (root / ".scf").mkdir(parents=True)
    if policy is not None:
        (root / ".scf" / "policy.yaml").write_text(policy)
    (root / "README.md").write_text("sample\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _repo(tmp_path)


@pytest.fixture
def opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[SandboxSpec]:
    """Every sandbox opened. Its commands run as host processes: no Docker here."""
    specs: list[SandboxSpec] = []

    class _Provider(LocalSandboxProvider):
        async def create(self, spec: SandboxSpec) -> SandboxSession:  # type: ignore[override]
            specs.append(spec)
            return await super().create(spec)

    root = tmp_path / "worktrees"
    root.mkdir()
    # The stack's tier is the weakest one: a report run must not settle for it.
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setenv("SCF_SANDBOX_WORKTREE_ROOT", str(root))
    monkeypatch.setattr(run_workspace_module, "build_sandbox_provider", lambda _s: _Provider())
    return specs


def _run(repo: Path, monkeypatch: pytest.MonkeyPatch, *responses: ModelResponse) -> dict[str, Any]:
    """Run a report run through the worker's task, as the queue does."""
    scripted = ScriptedModelClient(responses=list(responses))
    real = agent_runner_module.build_agent_runner
    monkeypatch.setattr(
        agent_runner_module,
        "build_agent_runner",
        lambda **kw: real(**{**kw, "model_client": scripted}),
    )

    def never(*_a: object, **_kw: object) -> None:
        raise AssertionError("a report run delivers no branch")

    monkeypatch.setattr(agent_runner_module, "_finalize", never)
    return run_agent_task(
        {
            "objective": "Report how many files there are",
            "run_kind": "report",
            "repo_targets": [{"repo": "acme/widgets"}],
            "context": {"repo_path": str(repo)},
        }
    )


def test_a_report_run_delivers_its_report_and_nothing_else(
    repo: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    head, tree = _git(repo, "rev-parse", "main"), _git(repo, "for-each-ref")

    result = _run(
        repo,
        monkeypatch,
        tool_response("run_command", {"name": "count"}),
        finish_response("# Files\n\nOne.", confidence=0.95),
    )

    assert result["status"] == RunStatus.SUCCEEDED.value, result["error"]
    artifacts = result["artifacts"]
    assert artifacts["report"] == {"markdown": "# Files\n\nOne.", "commit": head}
    assert artifacts["sandbox_kind"] == "container"
    assert not artifacts.keys() & {"branch", "head_commit", "wip_commit", "pull_request"}
    assert result["repo_change_sets"] == []
    # The measurement reached the agent.
    observed = next(s["observation"] for s in result["steps"] if s["observation"])
    assert observed.startswith("exit 0 in ") and observed.endswith("README.md\ncounted")
    # The repository is as it was: no branch, no commit, no worktree left.
    assert _git(repo, "for-each-ref") == tree
    assert _git(repo, "worktree", "list").count("\n") == 0


def test_its_checkout_is_read_only_in_a_container_with_the_toolchain_image(
    repo: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(repo, monkeypatch, finish_response("done", confidence=0.95))

    [spec] = opened
    assert spec.read_only_workspace is True
    assert spec.kind is SandboxKind.CONTAINER  # stronger than the stack's worktree tier
    assert spec.image == SandboxSettings().image_go


def test_a_run_that_changes_code_keeps_a_writable_checkout(
    repo: Path, opened: list[SandboxSpec]
) -> None:
    with run_workspace_module.prepared_workspace(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    ):
        pass
    [spec] = opened
    assert spec.read_only_workspace is False


def _tools(repo: Path) -> Any:
    return report_workspace(
        AgentObjective(
            objective="x",
            run_kind="report",
            repo_targets=[{"repo": "acme/widgets"}],  # type: ignore[list-item]
            context={"repo_path": str(repo)},
        ),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )


def test_the_agent_gets_no_tool_that_changes_the_repository(
    repo: Path, opened: list[SandboxSpec]
) -> None:
    with _tools(repo) as workspace:
        assert workspace.tools.names() == ["read_file", "list_dir", "search_code", "run_command"]
        for name in ("write_file", "edit_file", "git_commit", "run_tests"):
            assert workspace.tools.dispatch(name, {}).error == f"unknown_tool: {name}"


def test_the_agent_chooses_a_declared_command_and_never_writes_one(
    repo: Path, opened: list[SandboxSpec], tmp_path: Path
) -> None:
    with _tools(repo) as workspace:
        failed = workspace.tools.dispatch("run_command", {"name": "lint"})
        assert failed.data["exit_code"] == 3 and failed.data["duration_ms"] >= 0
        for name in (f"touch {tmp_path}/ran", ["count"], None):
            refused = workspace.tools.dispatch("run_command", {"name": name})
            assert not refused.ok and "not a declared command" in (refused.error or "")
    assert not (tmp_path / "ran").exists()


def test_a_repository_that_declares_no_command_is_only_read(
    tmp_path: Path, opened: list[SandboxSpec]
) -> None:
    with _tools(_repo(tmp_path, policy=None)) as workspace:
        assert workspace.tools.names() == ["read_file", "list_dir", "search_code"]
        assert workspace.tools.dispatch("read_file", {"path": "README.md"}).output == "sample\n"
    assert opened == []


@pytest.mark.parametrize("output", ["", "  \n"])
def test_a_run_that_writes_no_report_has_failed(
    repo: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    result = _run(repo, monkeypatch, finish_response(output, confidence=0.95))

    assert result["status"] == RunStatus.FAILED.value
    assert result["error"].startswith("no_report")
    assert "report" not in result["artifacts"]


def test_a_report_the_agent_is_not_sure_of_is_not_recorded_as_one(
    repo: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(repo, monkeypatch, finish_response("a guess", confidence=0.01))

    assert result["status"] == RunStatus.ESCALATED.value
    assert "report" not in result["artifacts"]


def test_a_missing_toolchain_fails_the_run(
    tmp_path: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, POLICY + "  bench: scf-no-such-program\n")
    with pytest.raises(run_workspace_module.ToolchainMissing, match="scf-no-such-program"):
        _run(repo, monkeypatch, finish_response("done", confidence=0.95))


def test_outside_development_a_report_run_is_not_refused_as_ungoverned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker refuses a run that changes a repository outside a workflow; not this one."""
    from scf_api.services import agent_dispatch

    monkeypatch.setattr(agent_dispatch, "ungoverned_runs_allowed", lambda: False)
    target = {"objective": "x", "repo_targets": [{"repo": "acme/widgets"}]}

    report = AgentObjective.model_validate({**target, "run_kind": "report"})
    assert _refuse_ungoverned_run(report) is None
    assert _refuse_ungoverned_run(AgentObjective.model_validate(target)) is not None


# --------------------------------------------------------------------------- #
# A local checkout in the workspace's sync directory, in place of a repository  #
# --------------------------------------------------------------------------- #

WORKSPACE = uuid.UUID(int=7)


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    """Every path under ``root`` with its size and modification time."""
    return {
        str(p.relative_to(root)): (p.lstat().st_size, p.lstat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }


@pytest.fixture
def local_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout in the workspace's sync directory, with work not yet committed."""
    from scf_worker import syncer

    sync_root = tmp_path / "sync"
    checkout = _repo(sync_root / str(WORKSPACE))
    (checkout / "NOTES.md").write_text("not committed\n")
    (checkout / ".gitignore").write_text("build/\n")
    (checkout / "build").mkdir()
    (checkout / "build" / "out.bin").write_text("ignored\n")
    monkeypatch.setattr(syncer, "knowledge_sync_root", lambda: str(sync_root))
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    return checkout


def _run_local(
    monkeypatch: pytest.MonkeyPatch, local_root: str, *responses: ModelResponse
) -> dict[str, Any]:
    scripted = ScriptedModelClient(responses=list(responses))
    real = agent_runner_module.build_agent_runner
    monkeypatch.setattr(
        agent_runner_module,
        "build_agent_runner",
        lambda **kw: real(**{**kw, "model_client": scripted}),
    )
    return run_agent_task(
        {
            "objective": "Report what the notes say",
            "run_kind": "report",
            "local_root": local_root,
            "context": {"workspace_id": str(WORKSPACE)},
        }
    )


def test_a_report_run_reads_a_local_checkout_as_it_is_and_leaves_it_untouched(
    local_checkout: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _tree_state(local_checkout)

    result = _run_local(
        monkeypatch,
        "sample",
        tool_response("read_file", {"path": "NOTES.md"}),
        tool_response("list_dir", {"path": "."}),
        tool_response("run_command", {"name": "count"}),
        finish_response("# Notes\n\nNot committed.", confidence=0.95),
    )

    assert result["status"] == RunStatus.SUCCEEDED.value, result["error"]
    assert result["artifacts"]["report"]["markdown"] == "# Notes\n\nNot committed."
    observed = [s["observation"] for s in result["steps"] if s["observation"]]
    assert observed[0] == "not committed\n"  # the working tree, not the last commit
    assert "build" not in observed[1]  # what the checkout ignores is left out
    assert observed[2].startswith("exit 0 in ")
    [spec] = opened
    assert spec.read_only_workspace is True and spec.kind is SandboxKind.CONTAINER
    # Nothing in the checkout changed, its .git included: no index, worktree or ref.
    assert _tree_state(local_checkout) == before


@pytest.mark.parametrize("root", ["../elsewhere", "missing", "/etc"])
def test_a_local_root_outside_the_sync_directory_or_missing_is_refused(
    local_checkout: Path, opened: list[SandboxSpec], monkeypatch: pytest.MonkeyPatch, root: str
) -> None:
    (local_checkout.parent.parent / "elsewhere").mkdir()

    result = _run_local(monkeypatch, root, finish_response("done", confidence=0.95))

    assert result["status"] == RunStatus.FAILED.value
    assert "outside the workspace's sync directory" in result["error"] or (
        "missing or not a directory" in result["error"]
    )
    assert opened == []


def test_without_a_sync_directory_a_local_root_is_refused(
    local_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scf_worker import syncer

    monkeypatch.setattr(syncer, "knowledge_sync_root", lambda: None)

    result = _run_local(monkeypatch, "sample", finish_response("done", confidence=0.95))

    assert result["status"] == RunStatus.FAILED.value
    assert "SCF_KNOWLEDGE_SYNC_ROOT" in result["error"]
