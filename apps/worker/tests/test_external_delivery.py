"""A runner's git bundle, imported and delivered by the worker (#261).

Bundles are built with ``git bundle create``; a local bare repository is the code host.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker, undefer

import scf_worker.agent_runner as agent_runner_module
import scf_worker.external_delivery as external_delivery
import scf_worker.tasks.external_runs as external_tasks
from scf_contracts import AgentRunResult, RunStatus
from scf_contracts.run_events import OBSERVED_BY_SCF
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ApprovalRequest,
    ExternalRun,
    ExternalRunner,
    User,
    Workspace,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, UserRole
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.external_delivery import (
    BundleRefused,
    close_out_external_run,
    import_bundle,
    prepare_external_run,
)
from scf_worker.finalizer import GitHubAppCredentials

WS = uuid.UUID("00000000-0000-0000-0000-000000000261")
OWNER = uuid.UUID("00000000-0000-0000-0000-000000000262")
RUNNER = uuid.UUID("00000000-0000-0000-0000-000000000263")
REPO = "acme/app"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Any:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    for module in (agent_runner_module, external_delivery, external_tasks):
        monkeypatch.setattr(module, "create_session_factory", lambda: sessions)
    with sessions() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        s.add(User(id=OWNER, workspace_id=WS, email="o@a.test", role=UserRole.MEMBER))
        s.flush()
        s.add(ExternalRunner(id=RUNNER, workspace_id=WS, owner_user_id=OWNER, name="laptop"))
        s.commit()
    yield sessions
    engine.dispose()


POLICY = """repo_id: app
write_rules:
  deny: ["infra/**"]
"""
#: Assembled, so that no scanner reads this file as holding one.
FAKE_KEY = "AKIA" + "QZ7X" * 4


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    for name in ("SCF_GITHUB_APP_ID", "SCF_GITHUB_INSTALLATION_ID"):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"  # the runner's own clone
    work.mkdir()
    (work / "README.md").write_text("app\n")
    (work / ".scf").mkdir()
    (work / ".scf" / "policy.yaml").write_text(POLICY)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    path = tmp_path / "mirrors" / str(WS) / "acme" / "app"
    path.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(path))
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(tmp_path / "host.git"))
    return path


@pytest.fixture
def host(tmp_path: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The code host: the branch goes to a bare repository, each pull request is recorded."""
    opened: list[dict[str, Any]] = []

    def deliver(**kw: Any) -> Any:
        branch = kw["branch"]
        _git(kw["repo_path"], "push", "-q", str(tmp_path / "host.git"), f"{branch}:{branch}")
        opened.append(kw)
        return SimpleNamespace(number=7, url="https://code.example/pr/7")

    credentials = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem="k")
    monkeypatch.setattr(agent_runner_module, "workspace_credentials", lambda *_: credentials)
    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", deliver)
    return opened


def _parked(factory: Any, **row: Any) -> uuid.UUID:
    run_id = uuid.uuid4()
    inputs = {
        "objective": "add health",
        "repo_targets": [{"repo": REPO, "base_branch": "main"}],
        "context": {
            "repo_full_name": REPO,
            "workspace_id": str(WS),
            "agent_run_id": str(run_id),
        },
    }
    with factory() as s:
        s.add(AgentRun(id=run_id, workspace_id=WS, inputs=inputs, status=DbRunStatus.PENDING))
        s.flush()
        s.add(ExternalRun(workspace_id=WS, agent_run_id=run_id, started_by=OWNER, repo=REPO, **row))
        s.commit()
    return run_id


def _row(factory: Any, run_id: uuid.UUID) -> ExternalRun:
    with factory() as s:
        row = s.scalar(
            select(ExternalRun)
            .where(ExternalRun.agent_run_id == run_id)
            .options(undefer(ExternalRun.bundle))
        )
        assert row is not None
        return row


def _run(factory: Any, run_id: uuid.UUID) -> AgentRun:
    with factory() as s:
        run = s.get(AgentRun, run_id)
        assert run is not None
        return run


def _commit(work: Path, branch: str, files: dict[str, str]) -> str:
    _git(work, "checkout", "-q", "-B", branch, "main")
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "change")
    return _git(work, "rev-parse", "HEAD")


def _bundle(work: Path, *revs: str) -> bytes:
    file = work.parent / "out.bundle"
    _git(work, "bundle", "create", "-q", str(file), *revs)
    return file.read_bytes()


@pytest.fixture
def handed_in(factory: Any, mirror: Path, tmp_path: Path) -> Callable[..., uuid.UUID]:
    """A prepared run whose runner handed in a commit, or the bundle ``make`` returns."""

    def hand_in(make: Callable[[Path, str], bytes] | None = None) -> uuid.UUID:
        run_id = _parked(factory)
        assert prepare_external_run(run_id)
        work = tmp_path / "work"
        branch = str(_row(factory, run_id).branch)
        if make is None:
            _commit(work, branch, {"health.py": "ok = True\n"})
            bundle = _bundle(work, f"main..{branch}")
        else:
            bundle = make(work, branch)
        result = AgentRunResult(
            run_id=run_id,
            status=RunStatus.SUCCEEDED,
            summary="Added health.py",
            artifacts={"executed_by": f"runner:{RUNNER}"},
        )
        with factory() as s:
            row = s.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run_id))
            row.runner_id, row.ended_at = RUNNER, datetime.now(UTC)
            row.expires_at = datetime.now(UTC)
            row.result, row.bundle = result.model_dump(mode="json"), bundle
            s.get(AgentRun, run_id).status = DbRunStatus.RUNNING
            s.commit()
        return run_id

    return hand_in


def test_preparing_resolves_the_base_from_the_mirror_once(factory: Any, mirror: Path) -> None:
    run_id = _parked(factory)

    assert prepare_external_run(run_id)
    row = _row(factory, run_id)
    assert (row.base_branch, row.base_commit) == ("main", _git(mirror, "rev-parse", "main"))
    assert row.branch and str(run_id)[:8] in row.branch
    assert not prepare_external_run(run_id)


def test_a_repository_scf_cannot_provide_ends_the_run(
    factory: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "none"))
    run_id = _parked(factory)

    assert not prepare_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and run.completed_at
    assert "could not prepare the repository" in run.output["error"]
    assert _row(factory, run_id).ended_at


def test_the_change_is_delivered_once_and_names_the_runner(
    factory: Any, mirror: Path, host: list[Any], handed_in: Any, tmp_path: Path
) -> None:
    run_id = handed_in()

    assert close_out_external_run(run_id)
    assert not close_out_external_run(run_id)  # its bundle is gone

    run, row = _run(factory, run_id), _row(factory, run_id)
    assert run.status is DbRunStatus.SUCCEEDED and run.completed_at
    artifacts = run.output["artifacts"]
    assert artifacts["pull_request"]["status"] == "opened"
    assert artifacts["executed_by"] == f"runner:{RUNNER}"
    assert artifacts["base_commit"] == artifacts["policy_commit"] == row.base_commit
    assert artifacts["governance"] == "none"
    [change] = run.output["repo_change_sets"]
    assert change["changed_files"] == ["health.py"]
    assert _git(tmp_path / "host.git", "rev-parse", str(row.branch)) == artifacts["head_commit"]
    assert row.bundle is None
    [opened] = host
    assert f"runner:{RUNNER}" in opened["body"] and "external runner" in opened["body"]
    assert opened["reuse_existing"] is True
    with factory() as s:  # #263: a person decides on it, whatever any policy says
        [gate] = s.scalars(select(ApprovalRequest)).all()
        assert (gate.gate, gate.status) == (ApprovalGate.PR, ApprovalStatus.PENDING)
        assert (gate.agent_run_id, gate.workspace_id) == (run_id, WS)
        assert gate.payload["executed_by"] == f"runner:{RUNNER}"
    with factory() as s:
        ends = s.scalars(select(AgentRunEvent).where(AgentRunEvent.type == "thread.completed"))
        assert [e.observed_by for e in ends] == [OBSERVED_BY_SCF]


def test_a_gate_that_could_not_open_is_opened_by_the_next_close_out(
    factory: Any, host: list[Any], handed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any) -> None:
        raise RuntimeError("the database went away")

    run_id = handed_in()
    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(external_delivery, "_open_pr_gate", broken)
        close_out_external_run(run_id)
    with factory() as s:
        row = s.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run_id))
        row.closing_since = datetime.now(UTC) - timedelta(days=1)
        s.commit()

    assert close_out_external_run(run_id)
    with factory() as s:
        assert len(s.scalars(select(ApprovalRequest)).all()) == 1
    assert len(host) == 1  # the pull request was not opened again


def test_a_claim_is_held_and_expires(factory: Any, host: list[Any], handed_in: Any) -> None:
    run_id = handed_in()
    assert external_delivery._claim(run_id)

    assert not close_out_external_run(run_id)
    assert host == []
    with factory() as s:  # the worker that held it died
        row = s.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run_id))
        row.closing_since = datetime.now(UTC) - timedelta(days=1)
        row.ended_at = datetime.now(UTC) - timedelta(days=1)
        s.commit()
        assert external_tasks.undone(s, datetime.now(UTC)) == ([], [run_id])
    assert close_out_external_run(run_id)
    assert len(host) == 1


def test_a_close_out_that_never_finishes_ends_failed(
    factory: Any, host: list[Any], handed_in: Any
) -> None:
    run_id = handed_in()
    with factory() as s:
        row = s.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run_id))
        row.close_attempts = external_delivery.MAX_CLOSE_ATTEMPTS
        s.commit()

    assert close_out_external_run(run_id)
    assert _run(factory, run_id).status is DbRunStatus.FAILED
    assert _row(factory, run_id).bundle is None and host == []


def test_the_sweep_prepares_what_a_lost_message_left(factory: Any) -> None:
    run_id = _parked(factory, created_at=datetime.now(UTC) - timedelta(minutes=10))
    _parked(factory)  # its own message may still come

    with factory() as s:
        assert external_tasks.undone(s, datetime.now(UTC)) == ([run_id], [])


def test_no_commits_deliver_nothing(factory: Any, host: list[Any], handed_in: Any) -> None:
    def base_only(work: Path, branch: str) -> bytes:
        _git(work, "branch", "-f", branch, "main")
        return _bundle(work, branch)

    run_id = handed_in(base_only)
    assert close_out_external_run(run_id)
    assert _run(factory, run_id).output["artifacts"]["pull_request"] == {"status": "no_changes"}
    assert host == []


def test_without_credentials_nothing_is_pushed(factory: Any, handed_in: Any) -> None:
    run_id = handed_in()
    assert close_out_external_run(run_id)
    pull_request = _run(factory, run_id).output["artifacts"]["pull_request"]
    assert pull_request == {"status": "not_configured"}


def test_a_run_no_workflow_governs_is_not_delivered_on_temporal(
    factory: Any, host: list[Any], handed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("scf_api.services.workflow_engine.resolve_backend", lambda: "temporal")
    run_id = handed_in()
    assert close_out_external_run(run_id)
    pull_request = _run(factory, run_id).output["artifacts"]["pull_request"]
    assert pull_request == {"status": "ungoverned_refused"}
    assert host == []


def _denied_path(work: Path, branch: str) -> bytes:
    _commit(work, branch, {"infra/main.tf": "x = 1\n", ".scf/policy.yaml": "repo_id: app\n"})
    return _bundle(work, f"main..{branch}")


def _removed_credential(work: Path, branch: str) -> bytes:
    _commit(work, branch, {"a.py": "a = 1\n"})
    for text in (f'key = "{FAKE_KEY}"\n', "a = 2\n"):
        (work / "a.py").write_text(text)
        _git(work, "commit", "-q", "-am", "edit")
    return _bundle(work, f"main..{branch}")


def _credential_in_a_path(work: Path, branch: str) -> bytes:
    _commit(work, branch, {f"{FAKE_KEY}.txt": "x\n"})
    return _bundle(work, f"main..{branch}")


@pytest.mark.parametrize(
    ("make", "gate"),
    [
        (_denied_path, "scope"),
        (_removed_credential, "secret_scan"),
        (_credential_in_a_path, "secret_scan"),
    ],
)
def test_a_change_the_policy_refuses_is_not_pushed(
    factory: Any, host: list[Any], handed_in: Any, make: Any, gate: str
) -> None:
    run_id = handed_in(make)

    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and host == []
    assert run.output["error"] == f"not delivered: diff gates did not pass: {gate}"
    assert "pull_request" not in run.output["artifacts"]
    checks = {c["id"]: c["passed"] for c in run.output["artifacts"]["diff_gates"]["checks"]}
    assert [name for name, passed in checks.items() if not passed] == [gate]
    assert FAKE_KEY not in str(run.output)


def test_a_weakened_test_asks_for_a_person(factory: Any, host: list[Any], handed_in: Any) -> None:
    def skipped(work: Path, branch: str) -> bytes:
        _commit(work, branch, {"tests/test_a.py": "@pytest.mark.skip\ndef test_a(): ...\n"})
        return _bundle(work, f"main..{branch}")

    run_id = handed_in(skipped)
    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.ESCALATED and host == []
    assert run.output["error"].startswith("not delivered: tests_weakened: ")


def test_a_change_with_an_unrelated_root_is_refused(
    factory: Any, host: list[Any], handed_in: Any
) -> None:
    def unrelated_root(work: Path, branch: str) -> bytes:  # a commit with no parent to diff
        _git(work, "checkout", "-q", "--orphan", "other")
        _git(work, "commit", "-q", "--allow-empty", "-m", "elsewhere")
        _git(work, "checkout", "-q", "-B", branch, "main")
        _git(work, "merge", "-q", "--allow-unrelated-histories", "-s", "ours", "other")
        return _bundle(work, f"main..{branch}")

    run_id = handed_in(unrelated_root)
    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and host == []
    assert run.output["error"] == "runner bundle refused: it holds a commit with no parent"


def test_a_change_no_gate_can_read_is_not_pushed(
    factory: Any, host: list[Any], handed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*_: Any, **__: Any) -> Any:
        raise RuntimeError("a detail that stays in the log")

    monkeypatch.setattr(external_delivery, "diff_gate_checks", unreadable)
    run_id = handed_in()
    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and host == []
    assert run.output["error"] == "not delivered: could not verify the change (RuntimeError)"


@pytest.mark.parametrize("limit", ["MAX_OBJECT_BYTES", "MAX_UNPACKED_BYTES"])
def test_a_bundle_that_unpacks_too_large_is_refused(
    factory: Any,
    mirror: Path,
    host: list[Any],
    handed_in: Any,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    def inflating(work: Path, branch: str) -> bytes:
        _commit(work, branch, {f"{n}.txt": f"{n}" * 60_000 for n in range(3)})
        bundle = _bundle(work, f"main..{branch}")
        assert len(bundle) < 5_000
        return bundle

    monkeypatch.setattr(external_delivery, limit, 50_000 if "OBJECT" in limit else 100_000)
    refs = _git(mirror, "for-each-ref")
    run_id = handed_in(inflating)

    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and host == []
    assert run.output["error"].startswith("runner bundle refused: it ")
    assert "bytes" in run.output["error"] and _git(mirror, "for-each-ref") == refs


def _tree(work: Path, *entries: str) -> str:
    return subprocess.run(
        ["git", "mktree"],
        cwd=work,
        input="".join(f"{e}\n" for e in entries),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.mark.parametrize("leaf", ["file", "empty directory"])
def test_a_small_bundle_that_names_one_tree_under_many_paths_is_refused(
    factory: Any, mirror: Path, host: list[Any], handed_in: Any, leaf: str
) -> None:
    def nested(work: Path, branch: str) -> bytes:
        tree = _tree(work)
        if leaf == "file":
            (work / "leaf").write_text("x\n")
            blob = _git(work, "hash-object", "-w", "leaf")
            tree = _tree(work, f"100644 blob {blob}\tleaf")
        for _ in range(12):  # 10**12 paths: no step may ever list them
            tree = _tree(work, *(f"040000 tree {tree}\t{n}" for n in range(10)))
        commit = _git(work, "commit-tree", "-p", "main", "-m", "many", tree)
        _git(work, "branch", "-f", branch, commit)
        bundle = _bundle(work, f"main..{branch}")
        assert len(bundle) < 5_000
        return bundle

    refs = _git(mirror, "for-each-ref")
    run_id = handed_in(nested)

    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED and host == []
    assert run.output["error"].startswith("runner bundle refused: a commit adds more than ")
    assert _git(mirror, "for-each-ref") == refs


def test_a_normal_change_on_a_large_base_is_delivered(
    factory: Any,
    mirror: Path,
    host: list[Any],
    handed_in: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The base alone is over both limits: only what a commit adds to it counts."""
    monkeypatch.setattr(external_delivery, "MAX_ADDED_PATHS", 5)
    monkeypatch.setattr(external_delivery, "MAX_UNPACKED_BYTES", 10_000)
    work = tmp_path / "work"
    for n in range(50):
        (work / f"f{n}.txt").write_text(f"{n}" * 1_000)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "large")
    _git(work, "push", "-q", str(mirror), "main")

    run_id = handed_in()
    assert close_out_external_run(run_id)
    assert _run(factory, run_id).status is DbRunStatus.SUCCEEDED and len(host) == 1


def test_a_bundle_with_too_many_commits_is_refused(
    factory: Any, host: list[Any], handed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def three(work: Path, branch: str) -> bytes:
        _commit(work, branch, {"a.py": "a = 1\n"})
        for _ in range(2):
            _git(work, "commit", "-q", "--allow-empty", "-m", "again")
        return _bundle(work, f"main..{branch}")

    monkeypatch.setattr(external_delivery, "MAX_NEW_COMMITS", 2)
    run_id = handed_in(three)
    assert close_out_external_run(run_id)
    error = _run(factory, run_id).output["error"]
    assert error == "runner bundle refused: it holds more than 2 commits" and host == []


def test_a_path_that_is_not_ascii_is_recorded_as_it_is(
    factory: Any, host: list[Any], handed_in: Any
) -> None:
    def accented(work: Path, branch: str) -> bytes:
        _commit(work, branch, {"café.txt": "x\n"})
        return _bundle(work, f"main..{branch}")

    run_id = handed_in(accented)
    assert close_out_external_run(run_id)
    assert _run(factory, run_id).output["repo_change_sets"][0]["changed_files"] == ["café.txt"]
    assert len(host) == 1


def _garbage(work: Path, branch: str) -> bytes:
    return b"# v2 git bundle\nnot a bundle"


def _cut_short(work: Path, branch: str) -> bytes:
    _commit(work, branch, {"health.py": "ok = True\n" * 500})
    return _bundle(work, f"main..{branch}")[:-40]


def _other_history(work: Path, branch: str) -> bytes:
    _git(work, "checkout", "-q", "--orphan", branch)
    _git(work, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    return _bundle(work, branch)


def _second_ref(work: Path, branch: str) -> bytes:
    _commit(work, branch, {"health.py": "ok = True\n"})
    _git(work, "branch", "extra", branch)
    return _bundle(work, branch, "extra")


def _tag(work: Path, branch: str) -> bytes:
    _commit(work, branch, {"health.py": "ok = True\n"})
    _git(work, "tag", "v1", branch)
    return _bundle(work, branch, "v1")


def _wrong_branch(work: Path, branch: str) -> bytes:
    _commit(work, "main2", {"health.py": "ok = True\n"})
    return _bundle(work, "main..main2")


def _unknown_base(work: Path, branch: str) -> bytes:
    middle = _commit(work, "middle", {"a.py": "a\n"})
    _git(work, "checkout", "-q", "-B", branch)
    _git(work, "commit", "-q", "--allow-empty", "-m", "on top")
    return _bundle(work, f"{middle}..{branch}")


@pytest.mark.parametrize(
    "make",
    [_garbage, _cut_short, _other_history, _second_ref, _tag, _wrong_branch, _unknown_base],
)
def test_a_bundle_that_is_not_the_leased_change_fails_the_run(
    factory: Any, mirror: Path, host: list[Any], handed_in: Any, make: Any
) -> None:
    refs = _git(mirror, "for-each-ref")
    run_id = handed_in(make)

    assert close_out_external_run(run_id)
    run = _run(factory, run_id)
    assert run.status is DbRunStatus.FAILED
    assert run.output["error"].startswith("runner bundle refused: ")
    assert "pull_request" not in run.output["artifacts"]
    assert host == [] and _git(mirror, "for-each-ref") == refs
    assert _row(factory, run_id).bundle is None


def test_nothing_the_bundle_carries_runs(
    factory: Any, mirror: Path, handed_in: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter and hooks that would run on a checkout, and a submodule a fetch would visit."""
    ran = tmp_path / "ran"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for hook in ("post-checkout", "reference-transaction", "post-merge"):
        (hooks / hook).write_text(f"#!/bin/sh\ntouch {ran}\n")
        (hooks / hook).chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[core]\n\thooksPath = {hooks}\n[filter "evil"]\n\tsmudge = touch {ran}\n'
        f"\tclean = cat\n\trequired = true\n[fetch]\n\trecurseSubmodules = true\n"
    )
    calls: list[list[str]] = []
    real = subprocess.run

    def recording(args: Any, **kw: Any) -> Any:
        calls.append([str(a) for a in args])
        return real(args, **kw)

    def make(work: Path, branch: str) -> bytes:
        _commit(
            work,
            branch,
            {
                ".gitmodules": f'[submodule "s"]\n\tpath = s\n\turl = {tmp_path / "sub"}\n',
                ".gitattributes": "* filter=evil\n",
                "health.py": "ok = True\n",
            },
        )
        return _bundle(work, f"main..{branch}")

    run_id = handed_in(make)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setattr(external_delivery.subprocess, "run", recording)
    row = _row(factory, run_id)
    assert row.bundle and row.branch and row.base_commit

    head = import_bundle(mirror, row.bundle, branch=row.branch, base_commit=row.base_commit)

    assert _git(mirror, "rev-parse", row.branch) == head
    assert not ran.exists()
    verbs = {a for call in calls for a in call}
    assert not verbs & {
        "checkout",
        "submodule",
        "worktree",
        "reset",
        "merge",
        str(tmp_path / "sub"),
    }


def test_a_repeated_import_changes_nothing_and_another_bundle_cannot_move_the_branch(
    factory: Any, mirror: Path, handed_in: Any, tmp_path: Path
) -> None:
    row = _row(factory, handed_in())
    assert row.bundle and row.branch and row.base_commit
    first = import_bundle(mirror, row.bundle, branch=row.branch, base_commit=row.base_commit)
    assert first == import_bundle(
        mirror, row.bundle, branch=row.branch, base_commit=row.base_commit
    )
    _commit(tmp_path / "work", row.branch, {"other.py": "x\n"})
    other = _bundle(tmp_path / "work", f"main..{row.branch}")
    with pytest.raises(BundleRefused):
        import_bundle(mirror, other, branch=row.branch, base_commit=row.base_commit)
    assert _git(mirror, "rev-parse", row.branch) == first
