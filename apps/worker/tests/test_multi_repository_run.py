"""One governed run over several repositories (#381): each keeps its own checks and pull
request, and they are linked and held together at the pr gate.

git is real (a mirror and a "remote" per repository); only the code host is a fake, and
the model of the reviewer is scripted. Database rules run on SQLite and on Postgres.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from scf_agent.testing import ScriptedModelClient, finish_response
from scf_agent.tools import Tool, ToolRegistry, ToolResult
from scf_api.services.attestation_service import attestation_for
from scf_contracts import AgentRunResult, PullRequest, PullRequestRequest
from scf_contracts.attestation import decode_statement
from scf_contracts.orchestration_config import AgentRole, Effort
from scf_db.models import (
    AgentRepoWorkspace,
    AgentRun,
    PRGroup,
    Project,
    RepositoryConnection,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_db.models.role_config import AgentRoleConfig
from scf_worker import multi_repo_run, temporal_services
from scf_worker.multi_repo_run import claim_repositories, record_workspaces, repository_tools
from scf_worker.temporal_services import (
    _failing_checks,
    guard_inputs_service,
    open_pr_service,
    run_checks_service,
)
from scf_workflow.temporal.payloads import (
    ChecksResult,
    GuardInputsRequest,
    OpenPrInput,
    OpenPrResult,
    RunChecksInput,
)

Factory = sessionmaker[Session]

WS = uuid.UUID("00000000-0000-0000-0000-000000000381")
APP, WEB, DOCS = "acme/app", "acme/web", "acme/docs"
BRANCH = "scf/run-0123456789ab"
#: ``web`` calls what ``app`` serves, so ``app`` merges first; ``docs`` comes last.
TARGETS = [
    {"repo": WEB, "base_branch": "main", "role": "secondary", "depends_on": [APP]},
    {"repo": APP, "base_branch": "main", "role": "primary"},
    {"repo": DOCS, "base_branch": "main", "role": "secondary", "depends_on": [WEB]},
]


@pytest.fixture
def factory(db_engine: Engine) -> Factory:
    return sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Repos:
    """A mirror and a remote per repository; the run branch adds ``<name>.txt`` to two."""

    def __init__(self, root: Path, blocks: Callable[[str], dict[str, Any]]) -> None:
        self.root = root
        self.entries: list[dict[str, Any]] = []
        for repo in (APP, WEB, DOCS):
            name = repo.partition("/")[2]
            work = root / "work" / name
            (work / ".scf").mkdir(parents=True)
            (work / ".scf" / "policy.yaml").write_text(
                f'repo_id: {name}\ntests_command: "sh"\ncommands:\n'
                f'  {name}_made: "test -f {name}.txt"\n'
                'write_rules:\n  allow: ["*"]\n'
                + "".join(f"{key}: {json.dumps(block)}\n" for key, block in blocks(name).items())
            )
            _git(work, "init", "-q", "-b", "main")
            _git(work, "add", "-A")
            _git(work, "commit", "-q", "-m", "init")
            for bare in (self.mirror(repo), self.remote(repo)):
                bare.parent.mkdir(parents=True, exist_ok=True)
                _git(root, "clone", "-q", "--bare", str(work), str(bare))
            base = _git(work, "rev-parse", "HEAD")
            _git(work, "checkout", "-q", "-b", BRANCH)
            if repo != DOCS:
                (work / f"{name}.txt").write_text("made by the agent\n")
                _git(work, "add", "-A")
                _git(work, "commit", "-q", "-m", "agent change")
            _git(work, "push", "-q", str(self.mirror(repo)), BRANCH)
            self.entries.append(
                {
                    "repo": repo,
                    "role": "primary" if repo == APP else "secondary",
                    "base_branch": "main",
                    "worktree_path": f"/worktrees/{name}",
                    "branch": BRANCH,
                    "base_commit": base,
                    "head_commit": _git(work, "rev-parse", "HEAD"),
                    "changed": repo != DOCS,
                }
            )

    def mirror(self, repo: str) -> Path:
        return self.root / "mirrors" / str(WS) / repo

    def remote(self, repo: str) -> Path:
        return self.root / "remotes" / f"{repo}.git"

    def head(self, repo: str) -> str:
        return next(str(e["head_commit"]) for e in self.entries if e["repo"] == repo)


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Repos:
    """A test may give each repository's policy more blocks, by indirect parametrization."""
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    for name in ("SCF_ALLOW_FAKE_ACTIVITIES", "SCF_GITHUB_APP_ID"):
        monkeypatch.delenv(name, raising=False)
    return Repos(tmp_path, getattr(request, "param", lambda _name: {}))


class FakeHost:
    """A code host with one list of pull requests per repository."""

    def __init__(self, repos: Repos) -> None:
        self.repos = repos
        self.prs: dict[str, list[PullRequest]] = {}
        self.bodies: dict[str, str] = {}
        self.updates: list[str] = []
        self.comments: list[tuple[str, str]] = []
        self.refuse: set[str] = set()

    def token(self, repo: str, permissions: Mapping[str, str]) -> str:
        return "fake-token"

    def git_remote(self, repo: str) -> str:
        return self.repos.remote(repo).as_uri()

    def git_env(self, token: str) -> dict[str, str]:
        return {}

    def find_pr(self, repo: str, head: str, *, token: str) -> PullRequest | None:
        return next((pr for pr in self.prs.get(repo, []) if pr.head == head), None)

    def open_pr(self, request: PullRequestRequest, *, token: str) -> PullRequest:
        repo = request.repo
        if repo in self.refuse:
            raise RuntimeError("the code host is down")
        number = len(self.prs.setdefault(repo, [])) + 1
        pr = PullRequest(repo=repo, number=number, url=f"fake://{repo}/{number}")
        self.prs[repo].append(pr.model_copy(update={"head": request.head}))
        self.bodies[repo] = str(request.body)
        return pr

    def update_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        self.updates.append(repo)
        self.bodies[repo] = body

    def comment_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        self.comments.append((repo, body))


@pytest.fixture
def host(repos: Repos, monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    fake = FakeHost(repos)
    monkeypatch.setattr(temporal_services, "run_code_host", lambda *_a, **_k: fake)
    monkeypatch.setattr(multi_repo_run, "run_code_host", lambda *_a, **_k: fake)
    return fake


def _seed(factory: Factory, repos: Repos | None = None, **task_fields: Any) -> uuid.UUID:
    """A run on the three repositories whose builder recorded its commit in each."""
    with factory() as s:
        if s.get(Workspace, WS) is None:
            s.add(Workspace(id=WS, name="Acme", slug="acme"))
            s.flush()
            for repo in (APP, WEB, DOCS):
                s.add(RepositoryConnection(workspace_id=WS, repo_id=repo, name=repo))
            roles = ((AgentRole.REVIEWER, "gpt-6-astra"), (AgentRole.ADVERSARY, "off"))
            for role, model in roles:
                s.add(
                    AgentRoleConfig(
                        workspace_id=WS, role=role, model_or_tier=model, effort=Effort.HIGH
                    )
                )
            s.add(Project(id=uuid.uuid5(WS, "core"), workspace_id=WS, name="Core", key="CORE"))
            s.flush()
        fields = {"title": "Rename a field", "repo_targets": TARGETS, **task_fields}
        task = Task(
            workspace_id=WS,
            project_id=uuid.uuid5(WS, "core"),
            key=f"CORE-{uuid.uuid4().hex[:8]}",
            **fields,
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.flush()
        if repos is not None:
            _builder(s, run, repos.entries)
        s.commit()
        return run.id


def _builder(s: Session, run: WorkflowRun, entries: list[dict[str, Any]], attempt: int = 0) -> None:
    primary = next(e for e in entries if e["role"] == "primary")
    kept = ("branch", "head_commit", "base_commit")
    checks = {"AC-1": "app_made", "AC-2": "web_made"}
    proof = {c: {"kind": "check", "check": check} for c, check in checks.items()}
    s.add(
        AgentRun(
            id=uuid.uuid5(run.id, f"{run.id}:run_agent:{attempt}"),
            workspace_id=WS,
            workflow_run_id=run.id,
            task_id=run.task_id,
            status=RunStatus.SUCCEEDED,
            model="claude-opus-5-5",
            inputs={
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "the API serves the new name"},
                    {"id": "AC-2", "text": "the page reads the new name"},
                ]
            },
            output={
                "status": "succeeded",
                "artifacts": {
                    **{k: primary[k] for k in kept},
                    "criterion_proof": {**proof, "AC-2": {**proof["AC-2"], "repo": WEB}},
                    "repositories": entries,
                },
            },
        )
    )


class Reviewer:
    """Approves each change; keeps what each review was shown."""

    def __init__(self) -> None:
        self.clients: list[ScriptedModelClient] = []

    def __call__(self, _model: str) -> ScriptedModelClient:
        reply = finish_response('{"verdict": "approve", "findings": []}', confidence=0.9)
        self.clients.append(ScriptedModelClient([reply]))
        return self.clients[-1]


def _verifier(_model: str) -> ScriptedModelClient:
    holds = '{"would_still_pass": "no", "reason": "it reads the file"}'
    return ScriptedModelClient([], default=finish_response(holds, confidence=0.9))


def _checks(
    factory: Factory, run_id: uuid.UUID, *, attempt: int = 0, reviewer: Reviewer | None = None
) -> ChecksResult:
    service = run_checks_service(factory, reviewer=reviewer or Reviewer(), verifier=_verifier)
    key = f"checks:{attempt}"
    inp = RunChecksInput(
        workflow_run_id=run_id, workspace_id=WS, attempt=attempt, idempotency_key=key
    )
    result = service(inp)
    assert isinstance(result, ChecksResult)
    return result


def _open(factory: Factory, run_id: uuid.UUID, *, attempt: int = 0) -> OpenPrResult:
    inp = OpenPrInput(
        workflow_run_id=run_id,
        workspace_id=WS,
        branch_name=None,
        idempotency_key="pr",
        attempt=attempt,
    )
    result = open_pr_service(factory)(inp)
    assert isinstance(result, OpenPrResult)
    return result


def _context(factory: Factory, run_id: uuid.UUID) -> dict[str, Any]:
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        return dict(run.context)


# --- the agent's tools and rows ------------------------------------------------- #


def test_each_tool_acts_on_the_repository_it_names() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def belt(repo: str) -> ToolRegistry:
        def run(arguments: dict[str, Any]) -> ToolResult:
            seen.append((repo, arguments))
            return ToolResult(ok=True, output=repo)

        registry = ToolRegistry()
        schema = {"type": "object", "properties": {"path": {}}, "required": ["path"]}
        registry.register(
            Tool(name="read_file", description="read", handler=run, input_schema=schema)
        )
        return registry

    [tool] = [repository_tools({APP: belt(APP), WEB: belt(WEB)}).get("read_file")]
    assert tool is not None and tool.input_schema is not None
    assert tool.input_schema["required"] == ["repo", "path"]
    assert tool.input_schema["properties"]["repo"]["enum"] == [APP, WEB]

    assert tool.run({"repo": WEB, "path": "a"}).output == WEB
    assert seen == [(WEB, {"path": "a"})]
    for arguments in ({"path": "a"}, {"repo": "acme/other", "path": "a"}):
        refused = tool.run(arguments)
        assert not refused.ok and "repo is required" in str(refused.error)
    assert len(seen) == 1, "a call that names no repository of the run reaches none"


def test_a_retried_agent_step_keeps_one_workspace_row_per_repository(
    factory: Factory, repos: Repos
) -> None:
    run_id = _seed(factory, repos)
    agent_run_id = uuid.uuid5(run_id, f"{run_id}:run_agent:0")
    result = AgentRunResult(status="succeeded", artifacts={"repositories": repos.entries})
    for _ in range(2):
        with factory() as s:
            record_workspaces(s, WS, agent_run_id, result)
            s.commit()
    with factory() as s:
        rows = s.scalars(select(AgentRepoWorkspace)).all()
    assert {(r.repo_id, r.role.value, r.head_commit_sha) for r in rows} == {
        (e["repo"], e["role"], e["head_commit"]) for e in repos.entries
    }
    assert len(rows) == 3


def test_two_runs_do_not_work_in_the_same_repositories(factory: Factory) -> None:
    """All or nothing: the refused run holds no claim in the repository it could have had."""
    first, second = _seed(factory), _seed(factory, repo_targets=TARGETS[:2])
    third = _seed(factory, repo_targets=[{**TARGETS[1], "repo": DOCS}, TARGETS[0]])

    def claim(run_id: uuid.UUID) -> None:
        with factory() as s:
            run = s.get(WorkflowRun, run_id)
            assert run is not None
            task = s.get(Task, run.task_id)
            assert task is not None
            claim_repositories(s, run, task)
            s.commit()

    claim(second)
    claim(second)  # a retry, or the run's next attempt
    with pytest.raises(ApplicationError, match=f"claim_conflict: workflow run {second}"):
        claim(first)
    # A target set whose edge names a repository outside it is refused, not worked on.
    with pytest.raises(ApplicationError, match="depends_on unknown repo"):
        claim(third)


# --- the checks ----------------------------------------------------------------- #


def test_each_repository_is_checked_on_its_own_commit_by_its_own_policy(
    factory: Factory, repos: Repos
) -> None:
    run_id = _seed(factory, repos)
    reviewer = Reviewer()

    result = _checks(factory, run_id, reviewer=reviewer)

    assert result.all_passed and result.pause_reason is None
    assert result.results[f"{APP}: app_made"] and result.results[f"{WEB}: web_made"]
    assert result.results[f"{WEB}: criterion_proof"]
    assert not [name for name in result.results if name.startswith(DOCS)], "it changed nothing"
    context = _context(factory, run_id)
    assert [(a["repository"], a["head_commit"]) for a in context["checks"]] == [
        (APP, repos.head(APP)),
        (WEB, repos.head(WEB)),
    ]
    assert [[c["id"] for c in a["criteria"]] for a in context["checks"]] == [["AC-1"], ["AC-2"]]
    assert [(r["repository"], r["verdict"]) for r in context["reviews"]] == [
        (APP, "approve"),
        (WEB, "approve"),
    ]
    # Each reviewer read its own repository's diff and the criteria proven there.
    app, web = (str(client.requests[0].system) for client in reviewer.clients)
    assert "app.txt" in app and "web.txt" not in app and "AC-2" not in app
    assert "web.txt" in web and "app.txt" not in web and "AC-1" not in web


def _journeys_and_mutants(name: str) -> dict[str, Any]:
    """Each repository's own end-to-end check, and a mutation report with one survivor."""
    mutant = {"id": "1", "mutatorName": f"{name}Mutator", "status": "Survived"}
    mutant |= {"location": {"start": {"line": 1}}}
    report = {"schemaVersion": "2", "files": {f"{name}.txt": {"mutants": [mutant]}}}
    write = f"mkdir -p out && echo '{json.dumps(report)}' > out/mutation.json"
    return {
        "e2e": {"command": f"test -f {name}.txt", "paths": [f"{name}.txt"]},
        "mutation": {"command": write, "report_path": "out/mutation.json", "timeout_seconds": 60},
    }


def _web_journeys_skipped(name: str) -> dict[str, Any]:
    blocks = _journeys_and_mutants(name)
    if name == "web":
        blocks["e2e"]["paths"] = ["pages/**"]  # the change touches none, so they do not run
    return blocks


@pytest.mark.parametrize(
    ("repos", "web_ran"),
    [(_journeys_and_mutants, True), (_web_journeys_skipped, False)],
    ids=["both-ran", "web-skipped"],
    indirect=["repos"],
)
def test_journeys_and_mutants_count_for_their_own_repository(
    factory: Factory, repos: Repos, web_ran: bool
) -> None:
    """``e2e`` proves a criterion (#404) only where it ran; survivors (#401) reach the
    reviewer of the repository they are in."""
    run_id = _seed(factory, repos)
    with factory() as s:
        [builder] = s.scalars(select(AgentRun).where(AgentRun.workflow_run_id == run_id))
        artifacts = (builder.output or {})["artifacts"]
        proof = {"kind": "check", "check": "e2e"}
        proofs = {"AC-1": proof, "AC-2": {**proof, "repo": WEB}}
        builder.output = {**builder.output, "artifacts": {**artifacts, "criterion_proof": proofs}}
        s.commit()
    reviewer = Reviewer()

    result = _checks(factory, run_id, reviewer=reviewer)

    assert result.all_passed is web_ran
    assert result.results[f"{APP}: e2e"] and result.results[f"{APP}: criterion_proof"]
    assert result.results[f"{WEB}: criterion_proof"] is web_ran
    assert (f"{WEB}: e2e" in result.results) is web_ran
    app, web = _context(factory, run_id)["checks"]
    assert [s["mutator"] for s in app["mutation"]["survivors"]] == ["appMutator"]
    prompts = [str(client.requests[0].system) for client in reviewer.clients]
    assert "appMutator" in prompts[0] and "webMutator" not in prompts[0]
    if web_ran:
        assert [s["mutator"] for s in web["mutation"]["survivors"]] == ["webMutator"]
        assert "webMutator" in prompts[1] and "appMutator" not in prompts[1]
    else:  # it failed before its review, which is what the survivors are for
        assert "mutation" not in web and len(prompts) == 1


def test_a_failure_in_one_repository_fails_the_run_and_names_it(
    factory: Factory, repos: Repos, host: FakeHost
) -> None:
    run_id = _seed(factory, repos)
    _checks(factory, run_id)
    _open(factory, run_id)
    # The next attempt (a revision) breaks the secondary's check.
    entries = [
        {**e, "head_commit": e["base_commit"]} if e["repo"] == WEB else e for e in repos.entries
    ]
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        _builder(s, run, entries, attempt=1)
        s.commit()

    for _ in range(2):  # and a retry of the same step
        result = _checks(factory, run_id, attempt=1)

    assert not result.all_passed
    assert result.results[f"{WEB}: web_made"] is False and result.results[f"{APP}: app_made"]
    failing = _failing_checks(_context(factory, run_id), 2)
    assert [f["id"] for f in failing] == [f"{WEB}: web_made"]
    # Both open pull requests hear of it, once, and stay open.
    assert sorted(repo for repo, _ in host.comments) == [APP, WEB]
    assert all(f"{WEB}: web_made" in body and str(run_id) in body for _, body in host.comments)


# --- the pull requests ---------------------------------------------------------- #


def test_one_linked_pull_request_opens_per_changed_repository(
    factory: Factory, repos: Repos, host: FakeHost
) -> None:
    run_id = _seed(factory, repos)
    _checks(factory, run_id)

    first = _open(factory, run_id)
    again = _open(factory, run_id)

    assert first == again == OpenPrResult(pr_number=1, pr_url=f"fake://{APP}/1")
    assert {repo: len(prs) for repo, prs in host.prs.items()} == {APP: 1, WEB: 1}
    assert host.updates == [APP, WEB], "a retry leaves the descriptions alone"
    for repo in (APP, WEB):
        body = host.bodies[repo]
        assert body.index(f"1. `{APP}` #1: fake://{APP}/1") < body.index(f"2. `{WEB}` #1")
        assert f"Left unchanged: `{DOCS}`." in body
        assert "Independent review: `approve`" in body
        assert _git(repos.remote(repo), "rev-parse", BRANCH) == repos.head(repo)
    context = _context(factory, run_id)
    assert [(p["repository"], p["head"]) for p in context["pull_requests"]] == [
        (APP, repos.head(APP)),
        (WEB, repos.head(WEB)),
    ]
    assert context["pull_request"]["url"] == f"fake://{APP}/1"
    with factory() as s:
        [group] = s.scalars(select(PRGroup)).all()
        assert (group.workflow_run_id, group.repo_count) == (run_id, 2)
        assert group.merge_order == [APP, WEB]
        for repo in (APP, WEB):  # each commit has its own signed statement (#175)
            row = attestation_for(s, WS, run_id, repository=repo, head_commit=repos.head(repo))
            assert row is not None
            verification = decode_statement(row.envelope["payload"]).predicate["verification"]
            assert verification["reviewer"]["verdict"] == "approve"
            assert repo.partition("/")[2] + "_made" in [c["id"] for c in verification["checks"]]


def test_a_pull_request_that_cannot_open_is_told_on_the_others_and_retried_alone(
    factory: Factory, repos: Repos, host: FakeHost
) -> None:
    run_id = _seed(factory, repos)
    _checks(factory, run_id)
    host.refuse = {WEB}

    for _ in range(2):
        with pytest.raises(RuntimeError, match="the code host is down"):
            _open(factory, run_id)

    [(repo, comment)] = host.comments
    assert repo == APP and f"`{WEB}` could not be opened" in comment
    with factory() as s:
        assert s.scalars(select(PRGroup)).all() == []

    host.refuse = set()
    _open(factory, run_id)
    assert {repo: len(prs) for repo, prs in host.prs.items()} == {APP: 1, WEB: 1}


def test_only_a_secondary_changed_opens_only_its_pull_request(
    factory: Factory, repos: Repos, host: FakeHost
) -> None:
    for entry in repos.entries:
        if entry["repo"] == APP:
            entry |= {"changed": False, "head_commit": entry["base_commit"]}
    run_id = _seed(factory, repos)

    assert _open(factory, run_id).pr_url == f"fake://{WEB}/1"

    assert list(host.prs) == [WEB]
    context = _context(factory, run_id)
    assert "pull_request" not in context, "readers match that record with the primary repository"
    assert [p["repository"] for p in context["pull_requests"]] == [WEB]


def test_a_revisions_reviewer_is_independent_of_the_fallback_that_wrote_a_secondary(
    factory: Factory, repos: Repos, host: FakeHost
) -> None:
    """#944: only the second repository changed, so its pull request is the only record of
    the commit the first builder's fallback model wrote."""
    for entry in repos.entries:
        if entry["repo"] == APP:
            entry |= {"changed": False, "head_commit": entry["base_commit"]}
    run_id = _seed(factory, repos)
    _open(factory, run_id)
    revised = multi_repo_run.revision_branches(_context(factory, run_id))
    assert list(revised) == [WEB]
    work = repos.root / "work" / "web"
    _git(work, "commit", "-q", "--allow-empty", "-m", "revision")
    _git(work, "push", "-q", str(repos.mirror(WEB)), BRANCH)
    head = _git(work, "rev-parse", "HEAD")
    entries = [e | {"head_commit": head} if e["repo"] == WEB else e for e in repos.entries]
    with factory() as s:
        [first] = s.scalars(select(AgentRun).where(AgentRun.workflow_run_id == run_id))
        output = dict(first.output or {})
        fell_back = {"from": first.model, "to": "gpt-6.1-sol"}
        first.output = {**output, "artifacts": {**output["artifacts"], "model_fallback": fell_back}}
        run = s.get_one(WorkflowRun, run_id)
        _builder(s, run, entries, attempt=1)
        s.flush()
        revision = s.get_one(AgentRun, uuid.uuid5(run_id, f"{run_id}:run_agent:1"))
        revision.inputs = {**(revision.inputs or {}), "context": {"revision_branches": revised}}
        s.commit()
    reviewer = Reviewer()

    result = _checks(factory, run_id, attempt=1, reviewer=reviewer)

    assert result.pause_reason == "reviewer_same_family"
    assert reviewer.clients == []


# --- the pr gate ---------------------------------------------------------------- #


def test_the_gate_waits_for_ci_on_every_changed_repository(
    factory: Factory, repos: Repos, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _seed(factory, repos)
    _checks(factory, run_id)
    _open(factory, run_id)
    green: set[str] = {APP}
    read: list[tuple[str, str]] = []

    def commit_ci(repo: str, head: str, **_: Any) -> tuple[bool, str, list[Any]]:
        read.append((repo, head))
        return (True, "ci_passed", []) if repo in green else (False, "ci_pending: tests", [])

    monkeypatch.setattr(temporal_services, "commit_ci", commit_ci)
    ask = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
    inputs = guard_inputs_service(factory)

    waiting = inputs(ask)
    assert waiting.ci_status_green is False and waiting.spec_validated is True
    assert read == [(APP, repos.head(APP)), (WEB, repos.head(WEB))]
    guard = _context(factory, run_id)["merge_guard"]
    assert guard["ci_status_green"] is False
    assert any(WEB in reason for reason in guard["blocking"])

    green.add(WEB)
    assert inputs(ask).ci_status_green is True
    guard = _context(factory, run_id)["merge_guard"]
    assert guard["blocking"] == []
    assert [(r["repository"], r["ci_status_green"]) for r in guard["repositories"]] == [
        (APP, True),
        (WEB, True),
    ]


def test_the_gate_stays_closed_when_a_repository_was_not_approved_by_the_reviewer(
    factory: Factory, repos: Repos, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _seed(factory, repos)
    _checks(factory, run_id)
    _open(factory, run_id)
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        reviews = [
            {**r, "verdict": "request_changes"} if r["repository"] == WEB else r
            for r in run.context["reviews"]
        ]
        run.context = {**run.context, "reviews": reviews}
        s.commit()
    monkeypatch.setattr(temporal_services, "commit_ci", lambda *_a, **_k: (True, "ci_passed", []))

    ask = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
    assert guard_inputs_service(factory)(ask).ci_status_green is False


def test_the_gate_wants_the_tasks_criteria_proven_on_every_repositorys_head(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    approved_spec: Callable[[uuid.UUID, list[str]], uuid.UUID],
) -> None:
    """#828 over several repositories: each criterion on the head of the one it is proven in."""
    spec_id = approved_spec(WS, ["AC-1", "AC-2", "AC-3", "AC-4"])
    carried = [{"id": c, "text": c} for c in ("AC-1", "AC-2", "AC-3")]
    run_id = _seed(factory, spec_id=spec_id, acceptance_criteria=carried)
    unchanged = {"repo": DOCS, "role": "secondary", "head_commit": "docs-0", "changed": False}
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        output = {"artifacts": {"repositories": [unchanged]}}
        s.add(AgentRun(workspace_id=WS, workflow_run_id=run_id, task_id=run.task_id, output=output))
        s.commit()
    monkeypatch.setattr(temporal_services, "commit_ci", lambda *_a, **_k: (True, "ci_passed", []))

    def merge(web_head: str, *checks: tuple[int, str, dict[str, str]]) -> tuple[bool, str]:
        heads = {APP: "app-1", WEB: web_head}
        with factory() as s:
            run = s.get(WorkflowRun, run_id)
            assert run is not None
            run.context = {
                "pull_requests": [
                    {"repository": r, "branch": BRANCH, "head": h, "number": 1}
                    for r, h in heads.items()
                ],
                "checks": [
                    {
                        "attempt": attempt,
                        "head_commit": head,
                        "spec_version": 0,
                        "criteria": [{"id": c, "verdict": v} for c, v in proof.items()],
                    }
                    for attempt, head, proof in checks
                ],
            }
            s.commit()
        ask = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
        validated = guard_inputs_service(factory)(ask).spec_validated
        return validated, _context(factory, run_id)["merge_guard"]["spec_source"]

    app, web = (0, "app-1", {"AC-1": "proven"}), (0, "web-1", {"AC-2": "proven"})
    docs = (0, "docs-0", {"AC-3": "proven"})  # left unchanged, so it has no pull request
    rest = "carried by no task: AC-4"
    assert merge("web-1", app, web, docs) == (True, f"spec_rollup; {rest}")
    assert merge("web-1", app, docs) == (False, f"spec_rollup: not validated: AC-2; {rest}")
    stale = f"spec_rollup: proven on another commit: AC-2; {rest}"
    assert merge("web-2", app, web, docs) == (False, stale)

    # The builder's next attempt puts AC-2 in ``app``: that later check is the one that counts.
    failed = (0, "web-1", {"AC-2": "unproven"})
    assert merge("web-1", app, failed, docs)[0] is False
    moved = (1, "app-1", {"AC-1": "proven", "AC-2": "proven"})
    assert merge("web-1", app, failed, docs, moved)[0] is True
    lost = (1, "app-1", {"AC-1": "proven", "AC-2": "unproven"})
    assert merge("web-1", app, web, docs, lost)[0] is False
