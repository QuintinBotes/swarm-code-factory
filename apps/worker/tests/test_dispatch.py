"""Dispatcher (spec G §4a): mirrors stay fresh; tasks map onto objectives."""

from __future__ import annotations

import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from scf_contracts import ExecutionMode
from scf_db.models import Task
from scf_worker import dispatch as dispatch_module
from scf_worker.dispatch import MirrorFetchFailed, ensure_mirror, objective_for_task


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("1\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    return src


def test_mirror_is_cloned_then_fetched(upstream: Path, tmp_path: Path) -> None:
    root = tmp_path / "mirrors"
    path = ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    assert path == root / "acme" / "widgets"
    first = _git(path, "rev-parse", "main")

    (upstream / "a.txt").write_text("2\n")
    _git(upstream, "commit", "-q", "-am", "two")
    ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    assert _git(path, "rev-parse", "main") == _git(upstream, "rev-parse", "main") != first


# The old prefix: a run branch made before the rename, still left alone until 0.2.0.
@pytest.mark.parametrize("prefix", ["scf", "forge"])
def test_fetch_keeps_unpushed_run_branches(upstream: Path, tmp_path: Path, prefix: str) -> None:
    root = tmp_path / "mirrors"
    path = ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    _git(path, "branch", f"{prefix}/run-unpushed", "main")
    ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    assert _git(path, "branch", "--list", f"{prefix}/run-unpushed")


@pytest.mark.parametrize("name", ["widgets", "acme/", "/widgets", "../x", "acme/.."])
def test_mirror_rejects_bad_repository_names(name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ensure_mirror(name, root=tmp_path, remote_url="unused")


def test_mirror_token_reaches_git_through_env_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        dispatch_module.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw["env"])) or subprocess.CompletedProcess(argv, 0),
    )
    ensure_mirror(
        "acme/widgets", root=tmp_path, remote_url="https://x/acme/widgets.git", token="ghs_SECRET"
    )
    ((argv, env),) = calls
    assert "ghs_SECRET" not in " ".join(argv)
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"


def test_task_maps_onto_an_objective(tmp_path: Path) -> None:
    workspace_id = uuid.uuid4()
    task = Task(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        project_id=uuid.uuid4(),
        key="TASK-12",
        title="Add rate limiting",
        description="Limit login attempts",
        execution_mode=ExecutionMode.SINGLE_AGENT,
        repo_targets=[{"repo": "acme/widgets", "base_branch": "main"}],
        acceptance_criteria=[{"id": "A1", "text": "5 attempts per minute"}],
        allowed_actions=["read_repo", "write_code", "run_tests"],
        restricted_actions=["open_pr"],
    )
    run_id = uuid.uuid4()
    objective = objective_for_task(
        task, repo_path=tmp_path, agent_run_id=run_id, repo_full_name="acme/widgets"
    )
    assert objective.key == "TASK-12"
    assert objective.objective == "Add rate limiting"
    assert [c.id for c in objective.acceptance_criteria] == ["A1"]
    assert objective.allowed_actions == ["read_repo", "write_code", "run_tests"]
    assert objective.primary_repo_target is not None
    assert objective.primary_repo_target.repo == "acme/widgets"
    assert objective.context == {
        "repo_path": str(tmp_path),
        "repo_full_name": "acme/widgets",
        "workspace_id": str(workspace_id),
        "agent_run_id": str(run_id),
    }


def test_agent_runs_from_a_bare_mirror(upstream: Path, tmp_path: Path) -> None:
    from scf_agent.sandbox.settings import SandboxSettings
    from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
    from scf_contracts import RunStatus, SandboxKind
    from scf_worker.agent_runner import build_agent_runner, run_objective
    from scf_worker.run_workspace import prepared_workspace

    mirror = ensure_mirror("acme/widgets", root=tmp_path / "m", remote_url=str(upstream))
    task = Task(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        key="TASK-1",
        title="Write b.txt",
        execution_mode=ExecutionMode.SINGLE_AGENT,
        repo_targets=[{"repo": "acme/widgets"}],
        acceptance_criteria=[],
        allowed_actions=[],
        restricted_actions=[],
    )
    run_id = uuid.uuid4()
    objective = objective_for_task(
        task, repo_path=mirror, agent_run_id=run_id, repo_full_name="acme/widgets"
    )
    script = [
        tool_response("write_file", {"path": "b.txt", "content": "b\n"}),
        tool_response("git_commit", {"message": "Add b"}),
        finish_response("done", confidence=0.95),
    ]
    with prepared_workspace(
        objective,
        run_id=run_id,
        workspace_id=task.workspace_id,
        settings=SandboxSettings(kind=SandboxKind.WORKTREE),
    ) as workspace:
        assert workspace is not None
        runner = build_agent_runner(
            model_client=ScriptedModelClient(responses=script),
            tools=workspace.tools,
            repo_root=workspace.path,
        )
        result = run_objective(runner, objective)
        branch = workspace.branch
    assert result.status == RunStatus.SUCCEEDED
    assert _git(mirror, "show", f"{branch}:b.txt") == "b"


def test_a_repository_whose_default_branch_is_not_main_runs_from_it(tmp_path: Path) -> None:
    """#515: the task names the repository only; the run branches from its default."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from scf_agent.sandbox.settings import SandboxSettings
    from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
    from scf_contracts import RepoTarget, RunStatus, SandboxKind
    from scf_db.base import Base
    from scf_db.default_branch import with_default_branch
    from scf_db.models import RepositoryConnection, Workspace
    from scf_worker.agent_runner import build_agent_runner, run_objective
    from scf_worker.run_workspace import prepared_workspace

    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "develop")
    (src / "a.txt").write_text("1\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    mirror = ensure_mirror("acme/widgets", root=tmp_path / "m", remote_url=str(src))

    workspace_id = uuid.uuid4()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Workspace(id=workspace_id, name="W", slug="w"))
        session.add(
            RepositoryConnection(
                workspace_id=workspace_id,
                repo_id="acme/widgets",
                name="acme/widgets",
                default_branch="develop",
            )
        )
        session.commit()
        target = with_default_branch(session, workspace_id, RepoTarget(repo="acme/widgets"))
    engine.dispose()

    task = Task(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        project_id=uuid.uuid4(),
        key="TASK-1",
        title="Write b.txt",
        execution_mode=ExecutionMode.SINGLE_AGENT,
        repo_targets=[target.model_dump(mode="json")],
        acceptance_criteria=[],
        allowed_actions=[],
        restricted_actions=[],
    )
    run_id = uuid.uuid4()
    objective = objective_for_task(
        task, repo_path=mirror, agent_run_id=run_id, repo_full_name="acme/widgets"
    )
    script = [
        tool_response("write_file", {"path": "b.txt", "content": "b\n"}),
        tool_response("git_commit", {"message": "Add b"}),
        finish_response("done", confidence=0.95),
    ]
    with prepared_workspace(
        objective,
        run_id=run_id,
        workspace_id=workspace_id,
        settings=SandboxSettings(kind=SandboxKind.WORKTREE),
    ) as workspace:
        assert workspace is not None
        runner = build_agent_runner(
            model_client=ScriptedModelClient(responses=script),
            tools=workspace.tools,
            repo_root=workspace.path,
        )
        result = run_objective(runner, objective)
        branch = workspace.branch
    assert result.status == RunStatus.SUCCEEDED
    assert _git(mirror, "rev-parse", f"{branch}~1") == _git(mirror, "rev-parse", "develop")


def test_mirrors_default_to_the_new_directory_and_read_the_old_one_while_only_it_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scf_worker import dispatch

    new, old = tmp_path / "scf" / "mirrors", tmp_path / "forge" / "mirrors"
    monkeypatch.delenv("SCF_REPO_MIRRORS_DIR", raising=False)
    monkeypatch.setattr(dispatch, "DEFAULT_MIRRORS_DIR", new)
    monkeypatch.setattr(dispatch, "LEGACY_MIRRORS_DIR", old)
    assert dispatch.mirrors_dir() == new
    old.mkdir(parents=True)
    assert dispatch.mirrors_dir() == old  # a host set up before the rename
    new.mkdir(parents=True)
    assert dispatch.mirrors_dir() == new
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "set"))
    assert dispatch.mirrors_dir() == tmp_path / "set"


def _move_branches(upstream: Path, count: int) -> None:
    """Move ``count`` upstream branches to a new commit, so a fetch updates every ref."""
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "next")
    for i in range(count):
        _git(upstream, "branch", "-f", f"b{i}")


def _fetch_together(upstream: Path, root: Path, runs: int) -> list[BaseException]:
    errors: list[BaseException] = []
    start = threading.Barrier(runs)

    def fetch() -> None:
        start.wait()
        try:
            ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
        except BaseException as exc:  # collected for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=fetch) for _ in range(runs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_runs_started_together_on_one_repository_all_fetch(upstream: Path, tmp_path: Path) -> None:
    """#643: concurrent fetches into one mirror race on its ref locks unless serialised."""
    root = tmp_path / "mirrors"
    _move_branches(upstream, 200)
    ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    for _ in range(3):
        _move_branches(upstream, 200)
        assert _fetch_together(upstream, root, runs=6) == []
    path = root / "acme" / "widgets"
    assert _git(path, "rev-parse", "b199") == _git(upstream, "rev-parse", "main")


def test_one_clone_or_fetch_of_a_mirror_runs_at_a_time(
    upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#643: the second run's git waits for the first's, the clone included."""
    real, running, peak, guard = subprocess.run, [0], [0], threading.Lock()

    def slow(argv: list[str], **kwargs: Any) -> Any:
        if not {"clone", "fetch"} & set(argv):
            return real(argv, **kwargs)
        with guard:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        try:
            return real(argv, **kwargs)
        finally:
            with guard:
                running[0] -= 1

    monkeypatch.setattr(dispatch_module.subprocess, "run", slow)
    assert _fetch_together(upstream, tmp_path / "mirrors", runs=4) == []
    assert peak[0] == 1


def test_a_failed_fetch_says_why_without_the_token(upstream: Path, tmp_path: Path) -> None:
    """#643: git's stderr is kept in the error, with the token redacted."""
    root = tmp_path / "mirrors"
    ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    token = "ghs_" + "Q" * 36
    with pytest.raises(MirrorFetchFailed) as caught:
        ensure_mirror(
            "acme/widgets", root=root, remote_url=str(tmp_path / f"gone-{token}"), token=token
        )
    assert isinstance(caught.value, subprocess.CalledProcessError)  # callers catch this
    assert "does not appear to be a git repository" in str(caught.value)
    assert token not in str(caught.value)


def test_fetch_leaves_run_branches_of_any_prefix_and_checked_out_branches(
    upstream: Path, tmp_path: Path
) -> None:
    """#643: run branches of every prefix, and branches a worktree holds, are not fetched."""
    root = tmp_path / "mirrors"
    run = "scf/ENG-7/run-0123456789ab"
    for branch in (run, "feature"):
        _git(upstream, "branch", branch, "main")
    path = ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))
    _git(path, "worktree", "add", "-q", str(tmp_path / "wt"), "feature")
    kept = _git(path, "rev-parse", "main")
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "moved")
    for branch in (run, "feature"):
        _git(upstream, "branch", "-f", branch, "main")

    ensure_mirror("acme/widgets", root=root, remote_url=str(upstream))

    assert _git(path, "rev-parse", run) == kept  # only ever pushed from here
    assert _git(path, "rev-parse", "feature") == kept  # checked out: git refuses that fetch
    assert _git(path, "rev-parse", "main") == _git(upstream, "rev-parse", "main") != kept


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        ("p/run-0123456789ab", "p"),  # a remote branch named like a run branch's prefix
        ("p/run-0123456789ab", "p/run-0123456789ab/more"),  # one nested under a run branch
    ],
)
def test_a_remote_branch_that_clashes_with_a_run_branch_is_skipped(
    ours: str, theirs: str, upstream: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#700: git can't hold ``p`` and ``p/...`` together; the fetch skips theirs and says so."""
    root = tmp_path / "mirrors"
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(upstream), str(remote))
    path = ensure_mirror("acme/widgets", root=root, remote_url=str(remote))
    _git(path, "branch", ours, "main")
    run_tip = _git(path, "rev-parse", ours)
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "moved")
    _git(upstream, "push", "-q", str(remote), f"main:refs/heads/{theirs}", "main")

    with caplog.at_level("WARNING", logger="scf_worker.dispatch"):
        ensure_mirror("acme/widgets", root=root, remote_url=str(remote))

    assert _git(path, "rev-parse", ours) == run_tip  # the run branch is intact
    assert _git(path, "rev-parse", "main") == _git(upstream, "rev-parse", "main")  # rest fetched
    assert f"refs/heads/{theirs}" in caplog.text
    assert f"refs/heads/{ours}" in caplog.text


def test_a_ref_lock_error_keeps_both_ref_names_but_not_the_token() -> None:
    """#700: ref names explain a clash and aren't secrets; tokens and userinfo still go."""
    token = "ghs_" + "Q" * 36
    ours = "refs/heads/scf-337-theme-import/run-9e1149241b53"
    theirs = "refs/heads/scf-337-theme-import"
    userinfo = ":".join(("user", "hunter2pass"))  # joined, so secret scanners see no URL login
    stderr = (
        f"error: cannot lock ref '{theirs}': '{ours}' exists; cannot create '{theirs}'\n"
        f"From https://x-access-token:{token}@github.com/acme/widgets\n"
        f"fatal: https://{userinfo}@github.com/acme/widgets {token}\n"
    )
    failed = subprocess.CalledProcessError(1, ["git", "fetch", "--stdin"], stderr=stderr)

    def fail(argv: list[str], **kwargs: Any) -> Any:
        raise failed

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dispatch_module.subprocess, "run", fail)
        with pytest.raises(MirrorFetchFailed) as caught:
            dispatch_module._mirror_git(["git", "fetch", "--stdin"], token)

    message = str(caught.value)
    assert f"'{ours}' exists" in message and f"cannot create '{theirs}'" in message
    assert token not in message and "hunter2pass" not in message and "x-access-token" not in message
