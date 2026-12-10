"""A run reads its policy from one place: its base branch, at one commit (#681).

The repository's default branch (``main``) and the run's base branch
(``integration``) declare different policies; every reader takes the base's.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import scf_api.services.agent_dispatch as agent_dispatch
import scf_api.services.workflow_engine as workflow_engine
import scf_worker.agent_runner as agent_runner
from scf_agent.sandbox.settings import SandboxSettings
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_contracts import AcceptanceCriterion, AgentObjective, RepoTarget, SandboxKind
from scf_db.base import Base
from scf_db.models import RepositoryConnection, Workspace
from scf_worker.agent_runner import failure_result, with_tests_command
from scf_worker.review_rules import POLICY_COMMIT_KEY, pin_policy_commit, policy_at, policy_ref
from scf_worker.run_workspace import (
    REVISION_BRANCH_KEY,
    ToolchainMissing,
    _repo_policy,
    prepared_workspace,
)

MAIN_POLICY = "repo_id: app\ntests_command: main-tests\n"
BASE_POLICY = "repo_id: app\ntests_command: python -m pytest\ncommands:\n  t: no-such-tool-xyz\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit_policy(repo: Path, text: str, message: str) -> None:
    (repo / ".forge" / "policy.yaml").write_text(text)
    _git(repo, "commit", "-q", "-am", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """``main`` (the default) and ``integration`` (the run's base) differ in policy."""
    root = tmp_path / "app"
    (root / ".forge").mkdir(parents=True)
    (root / ".forge" / "policy.yaml").write_text(MAIN_POLICY)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "checkout", "-q", "-b", "integration")
    _commit_policy(root, BASE_POLICY, "the integration branch's policy")
    _git(root, "checkout", "-q", "main")
    return root


def _objective(repo: Path, **context: object) -> AgentObjective:
    return AgentObjective(
        objective="change",
        repo_targets=[{"repo": "acme/app", "base_branch": "integration"}],  # type: ignore[list-item]
        acceptance_criteria=[AcceptanceCriterion(id="AC1", text="works")],
        context={"repo_path": str(repo), **context},
    )


def test_the_policy_commit_is_the_base_branchs_and_holds_when_it_moves(repo: Path) -> None:
    objective = pin_policy_commit(_objective(repo))
    pinned = objective.context[POLICY_COMMIT_KEY]
    assert pinned == _git(repo, "rev-parse", "integration")

    _git(repo, "checkout", "-q", "integration")
    _commit_policy(repo, "repo_id: app\ntests_command: later\n", "the base moves on")

    policy = policy_at(repo, policy_ref(objective))
    assert policy is not None
    assert policy.tests_command == "python -m pytest"


def test_a_missing_base_branch_is_named_with_its_repository(repo: Path) -> None:
    objective = _objective(repo)
    _git(repo, "branch", "-q", "-D", "integration")

    missing = f"^{repo.parent.name}/app has no branch or commit integration$"
    with pytest.raises(subprocess.CalledProcessError, match=missing):  # what callers catch
        pin_policy_commit(objective)
    with pytest.raises(subprocess.CalledProcessError, match=missing):
        policy_at(repo, policy_ref(objective))


def test_tests_command_comes_from_the_base_branch_not_the_default(repo: Path) -> None:
    objective = with_tests_command(pin_policy_commit(_objective(repo)))

    assert objective.context["tests_command"] == "python -m pytest"


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (
            "repo_id: app\nmax_iterations: word-1\nflaky_reruns: [word-1]\n",
            "policy file is not valid: flaky_reruns (int_type), max_iterations (int_parsing)",
        ),
        # A check over the whole file, whose message quotes the value.
        (
            "repo_id: app\nschema_version: 2\nrules:\n"
            + "  - {id: word-1, effect: deny, reason: r}\n" * 2,
            "policy file is not valid: policy (value_error)",
        ),
        # A parse error, whose message quotes the line.
        ("repo_id: app\nname: word-1: [\n", "policy file is not a valid YAML mapping"),
        ("repo_id: app\nname: !word-1 x\n", "policy file is not a valid YAML mapping"),
        ("repo_id: app\nmax_iterations: !!int word-1\n", "policy file is not a valid YAML mapping"),
        ("word-1\n", "policy file is not a valid YAML mapping"),
    ],
)
def test_a_run_names_the_failing_field_of_its_policy_not_the_value(
    repo: Path, policy: str, reason: str
) -> None:
    _git(repo, "checkout", "-q", "integration")
    _commit_policy(repo, policy, "a policy that does not load")
    objective = pin_policy_commit(_objective(repo))

    with (
        pytest.raises(ValueError) as caught,
        prepared_workspace(
            objective,
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            settings=SandboxSettings(kind=SandboxKind.WORKTREE),
        ),
    ):
        pytest.fail("the policy does not load")
    assert failure_result(uuid.uuid4(), None, caught.value).error == f"ValueError: {reason}"
    with pytest.raises(ValueError) as caught:
        _repo_policy(repo)
    assert str(caught.value) == reason


def test_the_preflight_checks_the_base_branchs_policy_not_a_revisions(repo: Path) -> None:
    """A revision works on the agent's own branch; its policy there loosens nothing."""
    _git(repo, "checkout", "-q", "-b", "forge/run-1", "integration")
    _commit_policy(repo, "repo_id: app\n", "the agent drops the declared command")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    objective = pin_policy_commit(
        _objective(repo, **{REVISION_BRANCH_KEY: {"branch": "forge/run-1", "head": head}})
    )

    with (
        pytest.raises(ToolchainMissing, match="no-such-tool-xyz"),
        prepared_workspace(
            objective,
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            settings=SandboxSettings(kind=SandboxKind.WORKTREE),
        ),
    ):
        pytest.fail("the base branch's policy declares a missing tool")


# --------------------------------------------------------------------------- #
# The base branch itself: the registered default when none is given           #
# --------------------------------------------------------------------------- #


def test_a_direct_run_with_no_base_checks_out_and_opens_its_pr_against_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct run naming no base, on a repository registered with ``dev``."""
    ws = uuid.uuid4()
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setenv("SCF_ALLOW_SCRIPTED_AGENT", "1")
    for name in ("SCF_MODEL_PROVIDER", "SCF_RECORD_RUNS", "SCF_GITHUB_APP_ID"):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    (work / "README.md").write_text("app\n")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "checkout", "-q", "-b", "dev")
    (work / "DEV").write_text("only on dev\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "dev moves ahead of main")
    mirror = tmp_path / "mirrors" / str(ws) / "acme" / "app"
    mirror.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(mirror))

    # The API's dispatch resolves the base from the registered connection.
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Workspace(id=ws, name="Acme", slug="acme"))
        session.flush()
        session.add(
            RepositoryConnection(
                workspace_id=ws, repo_id="acme/app", name="acme/app", default_branch="dev"
            )
        )
        session.commit()
        objective = agent_dispatch.with_default_branches(
            session,
            ws,
            AgentObjective(
                objective="add a file",
                repo_targets=[RepoTarget(repo="acme/app", branch_prefix="scf")],
                context={"repo_full_name": "acme/app", "workspace_id": str(ws)},
            ),
        )
    script = [
        tool_response("write_file", {"path": "done.txt", "content": "yes\n"}),
        tool_response("git_commit", {"message": "Add done.txt"}),
        finish_response("done", confidence=0.9),
    ]
    monkeypatch.setattr(
        agent_runner, "_scripted_client", lambda: ScriptedModelClient(responses=list(script))
    )
    opened: list[dict[str, object]] = []

    def _open(**kwargs: object) -> SimpleNamespace:
        opened.append(kwargs)
        return SimpleNamespace(number=1, url="https://example.invalid/pull/1")

    monkeypatch.setattr(agent_dispatch, "ungoverned_runs_allowed", lambda: True)
    monkeypatch.setattr(workflow_engine, "resolve_backend", lambda *_: "celery")
    monkeypatch.setattr(agent_runner, "workspace_credentials", lambda *_: object())
    monkeypatch.setattr(agent_runner, "push_and_open_pr", _open)

    run, refused = agent_runner.prepare_run(objective)
    assert refused is None
    result = agent_runner.execute_run(run, persist_recording=False)
    agent_runner._finalize(
        run.objective, result, branch=str(result.artifacts["branch"]), run_id=run.run_id
    )

    dev = _git(mirror, "rev-parse", "refs/heads/dev")
    assert result.artifacts["base_commit"] == result.artifacts[POLICY_COMMIT_KEY] == dev
    assert [o["base_branch"] for o in opened] == ["dev"]
