"""The adapter that drives a running SCF instance as a bench solver (#197, #301).

The instance is a stubbed HTTP transport; the repository it pushed to is a local git repo.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from scf_agent.sandbox import LocalSandboxProvider
from scf_eval.golden import GoldenCase
from scf_eval.sweval import (
    BenchRunReport,
    CaseOutcome,
    ScfInstanceError,
    ScfInstanceSolver,
    run_suite,
)
from scf_eval.sweval.scf_solver import _agent_run_id
from scf_workflow.temporal.ids import agent_run_id

SUITE = (
    Path(__file__).resolve().parents[2]
    / "scf_eval"
    / "benchmarks"
    / "forge-factory-bench"
    / "1.0.0"
)

_BASE = "def add(a, b):\n    return a - b\n"
_FIXED = "def add(a, b):\n    return a + b\n"
_CASE = GoldenCase(id="case-1", query="add() subtracts", expected_ids=["REQ-1"], kind="agent_task")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _repository(tmp_path: Path) -> Path:
    """A clone whose origin has the case's base branch and the branch the run pushed."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "bench/case-1")
    (origin / "calc.py").write_text(_BASE, encoding="utf-8")
    (origin / "gone.py").write_text("x = 1\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "base")
    _git(origin, "checkout", "-q", "-b", "scf/case-1")
    (origin / "calc.py").write_text(_FIXED, encoding="utf-8")
    (origin / "NOTES.md").write_text("fixed\n", encoding="utf-8")
    _git(origin, "rm", "-q", "gone.py")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "fix")
    _git(tmp_path, "clone", "-q", str(origin), "clone")
    return tmp_path / "clone"


def _solver(
    clone: Path,
    responses: list[httpx.Response],
    sent: list[httpx.Request],
    base_url: str = "http://scf.test/api/v1",
) -> ScfInstanceSolver:
    replies = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return next(replies)

    return ScfInstanceSolver(
        base_url=base_url,
        token="test-token",
        repository="acme/bench",
        clone_dir=clone,
        model="model-a",
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
    )


def test_submits_the_issue_and_collects_the_pushed_change(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    finished = {
        "status": "succeeded",
        "artifacts": {"branch": "scf/case-1", "model_usage": {"cost_usd": 0.42}},
    }
    solver = _solver(
        _repository(tmp_path),
        [
            httpx.Response(202, json={"run_id": "run-1", "status": "pending"}),
            httpx.Response(404),  # a governed run's agent run is not created yet
            httpx.Response(200, json={"status": "running"}),
            httpx.Response(200, json=finished),
        ],
        sent,
    )

    assert solver(_CASE) == {"calc.py": _FIXED, "NOTES.md": "fixed\n"}
    assert solver.last_cost_usd == 0.42
    assert solver.models == ("model-a",)

    post = sent[0]
    assert (post.method, post.url.path) == ("POST", "/api/v1/agent/runs")
    assert post.headers["Authorization"] == "Bearer test-token"
    body = json.loads(post.content)
    assert body["objective"] == "add() subtracts"
    assert body["model"] == "model-a"
    assert body["repo_targets"] == [
        {"repo": "acme/bench", "base_branch": "bench/case-1", "role": "primary"}
    ]
    assert [r.url.path for r in sent[1:]] == ["/api/v1/agent/runs/run-1"] * 3


def test_a_run_that_did_not_succeed_yields_an_empty_patch(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    solver = _solver(
        tmp_path / "no-clone-needed",
        [
            httpx.Response(202, json={"run_id": "run-2"}),
            httpx.Response(200, json={"status": "failed", "artifacts": {}}),
        ],
        sent,
    )
    assert solver(_CASE) == {}
    assert solver.last_cost_usd is None


def test_a_run_with_no_commits_yields_an_empty_patch(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    finished = {
        "status": "succeeded",
        "artifacts": {"branch": "scf/case-1", "pull_request": {"status": "no_changes"}},
    }
    solver = _solver(
        tmp_path / "never-fetched",
        [httpx.Response(202, json={"run_id": "run-3"}), httpx.Response(200, json=finished)],
        sent,
    )
    assert solver(_CASE) == {}


def test_a_refused_run_raises_naming_the_reason(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    refused = httpx.Response(409, json={"detail": "governed_run_requires_task"})
    solver = _solver(tmp_path, [refused], sent)
    with pytest.raises(RuntimeError, match="governed_run_requires_task"):
        solver(_CASE)


def test_refused_runs_are_infrastructure_errors_kept_apart_per_instance(tmp_path: Path) -> None:
    results = tmp_path / "results.jsonl"
    refusal = {"detail": "ungoverned_run_refused: development only"}

    def run(base_url: str) -> BenchRunReport:
        solver = _solver(tmp_path, [httpx.Response(409, json=refusal)] * 20, [], base_url)
        return asyncio.run(
            run_suite(SUITE, solver, sandbox_provider=LocalSandboxProvider(), results_path=results)
        )

    report = run("http://scf.test/api/v1")
    for case in report.cases:
        assert case.outcome is CaseOutcome.INFRASTRUCTURE_ERROR
        assert "ungoverned_run_refused" in (case.reason or "")
    with pytest.raises(ValueError, match="another"):
        run("http://other.test/api/v1")


# --------------------------------------------------------------------------- #
# A governed instance (#301)                                                  #
# --------------------------------------------------------------------------- #

_WF = uuid.UUID("00000000-0000-4000-8000-000000000301")
_TASK = "00000000-0000-4000-8000-0000000000aa"
_SUITE_VERSION = "forge-factory-bench@1.0.0"
_RUN = f"/workflow/runs/{_WF}"
Routes = dict[tuple[str, str], list[httpx.Response]]


def _wf(state: str, **context: object) -> httpx.Response:
    return httpx.Response(200, json={"id": str(_WF), "current_state": state, "context": context})


def _delivered(*reviews: dict[str, str]) -> httpx.Response:
    pr = {"number": 7, "branch": "scf/case-1", "head": "abc"}
    return _wf("awaiting_review", pull_request=pr, reviews=list(reviews))


def _stopped(state: str, reason: str) -> httpx.Response:
    return _wf(state, transitions=[{"event": "e", "payload": {"reason": reason}}])


def _cost(usd: float) -> httpx.Response:
    return httpx.Response(200, json={"artifacts": {"model_usage": {"cost_usd": usd}}})


def _attempt(n: int) -> str:
    return f"/agent/runs/{agent_run_id(_WF, n)}"


def _started() -> Routes:
    """An instance where the case's task exists and its governed run starts."""
    created = {"run_id": str(agent_run_id(_WF)), "workflow_run_id": str(_WF)}
    return {
        ("GET", "/board/tasks"): [httpx.Response(200, json=[{"id": _TASK, "title": "t"}])],
        ("POST", "/agent/runs"): [httpx.Response(202, json=created)],
        ("GET", _attempt(0)): [_cost(0.5)],
        ("GET", _attempt(1)): [httpx.Response(404)],
    }


def _governed(
    clone: Path,
    routes: Routes,
    sent: list[httpx.Request],
    *,
    model: str | None = None,
    approver_token: str | None = "approver-token",
    timeout_s: float = 3600.0,
) -> ScfInstanceSolver:
    """A solver whose instance answers each route from its list, the last answer repeating.

    A request to any other route fails the test, so the adapter cannot decide a gate it
    was not shown.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        replies = routes[(request.method, request.url.path.removeprefix("/api/v1"))]
        return replies.pop(0) if len(replies) > 1 else replies[0]

    return ScfInstanceSolver(
        base_url="http://scf.test/api/v1",
        token="run-token",
        repository="acme/bench",
        clone_dir=clone,
        model=model,
        governed=True,
        suite_version=_SUITE_VERSION,
        approver_token=approver_token,
        transport=httpx.MockTransport(handler),
        timeout_s=timeout_s,
        sleep=lambda _s: None,
    )


def test_the_adapter_names_agent_runs_as_the_workflow_does() -> None:
    for attempt in range(3):
        assert _agent_run_id(_WF, attempt) == agent_run_id(_WF, attempt)


def test_a_governed_case_runs_on_a_new_task_through_its_gates_to_a_pull_request(
    tmp_path: Path,
) -> None:
    sent: list[httpx.Request] = []
    other, spec, plan = "a-other", "a-spec", "a-plan"
    reviews = [
        {"verdict": "request_changes", "builder_model": "model-a"},
        {"verdict": "approve", "builder_model": "model-a", "reviewer_model": "model-b"},
    ]
    ours = httpx.Response(200, json={"workflow_run_id": str(_WF)})
    routes = _started() | {
        ("GET", "/board/tasks"): [httpx.Response(200, json=[])],
        ("POST", "/board/tasks"): [httpx.Response(201, json={"id": _TASK})],
        ("GET", _RUN): [
            _wf("spec_review"),
            _wf("plan_review"),
            _wf("executing"),
            _delivered(*reviews),
        ],
        ("GET", "/approvals"): [
            httpx.Response(200, json=[{"id": other}, {"id": spec}]),
            httpx.Response(200, json=[{"id": plan}]),
        ],
        ("GET", f"/approvals/{other}"): [httpx.Response(200, json={"workflow_run_id": "x"})],
        ("GET", f"/approvals/{spec}"): [ours],
        ("GET", f"/approvals/{plan}"): [ours],
        ("POST", f"/approvals/{spec}/decision"): [httpx.Response(200, json={})],
        ("POST", f"/approvals/{plan}/decision"): [httpx.Response(200, json={})],
        # A retried step: the first attempt failed its checks, the second delivered.
        ("GET", _attempt(1)): [_cost(0.25)],
        ("GET", _attempt(2)): [httpx.Response(404)],
    }
    solver = _governed(_repository(tmp_path), routes, sent, model="model-a")

    assert solver(_CASE) == {"calc.py": _FIXED, "NOTES.md": "fixed\n"}
    assert solver.last_cost_usd == 0.75
    assert solver.models == ("model-a", "model-b")

    task = json.loads(next(r for r in sent if r.method == "POST").content)
    assert task["labels"] == [f"bench:{_SUITE_VERSION}:case-1"]
    assert task["repo_targets"] == [
        {"repo": "acme/bench", "base_branch": "bench/case-1", "role": "primary"}
    ]
    run = json.loads(next(r for r in sent if r.url.path.endswith("/agent/runs")).content)
    assert run["task_id"] == _TASK
    assert "model" not in run  # a governed run runs the instance's configured model
    lists = [r for r in sent if r.url.path.endswith("/approvals")]
    assert [r.url.params["gate_type"] for r in lists] == ["spec", "plan"]
    decisions = [r for r in sent if r.url.path.endswith("/decision")]
    assert [r.url.path.split("/")[-2] for r in decisions] == [spec, plan]
    for request in [*lists, *decisions]:
        assert request.headers["Authorization"] == "Bearer approver-token"
    assert all(json.loads(r.content)["decision"] == "approve" for r in decisions)


def test_a_reused_task_without_an_approver_waits_for_a_person(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    routes = _started() | {("GET", _RUN): [_wf("spec_review"), _delivered()]}
    solver = _governed(_repository(tmp_path), routes, sent, approver_token=None)

    assert solver(_CASE) == {"calc.py": _FIXED, "NOTES.md": "fixed\n"}
    assert solver.last_cost_usd == 0.5
    assert not [r for r in sent if r.method == "POST" and "/board/" in r.url.path]
    assert not [r for r in sent if "/approvals" in r.url.path]


def test_a_governed_run_whose_change_failed_yields_an_empty_patch(tmp_path: Path) -> None:
    routes = _started() | {("GET", _RUN): [_stopped("needs_human_input", "retry budget exhausted")]}
    solver = _governed(tmp_path / "never-fetched", routes, [])
    assert solver(_CASE) == {}
    assert solver.last_cost_usd == 0.5


_APPROVER_REFUSED: Routes = {
    ("GET", _RUN): [_wf("spec_review")],
    ("GET", "/approvals"): [httpx.Response(200, json=[{"id": "a"}])],
    ("GET", "/approvals/a"): [httpx.Response(200, json={"workflow_run_id": str(_WF)})],
    ("POST", "/approvals/a/decision"): [httpx.Response(403, json={"detail": "not an approver"})],
}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            {
                ("POST", "/agent/runs"): [
                    httpx.Response(409, json={"detail": "governed_run_active"})
                ]
            },
            "governed_run_active",
        ),
        ({("GET", _RUN): [_stopped("cancelled", "pr_gate_rejected")]}, "run_cancelled"),
        (
            {("GET", _RUN): [_stopped("needs_human_input", "reviewer_absent")]},
            "run_needs_human_input",
        ),
        ({("GET", _RUN): [_wf("executing")]}, "timeout"),
        (_APPROVER_REFUSED, "not an approver"),
        ({("GET", _RUN): [_delivered({"builder_model": "model-z"})]}, "model_mismatch"),
    ],
    ids=["refused", "gate-rejected", "paused", "timeout", "approver-refused", "other-model"],
)
def test_a_governed_run_that_cannot_be_scored_names_the_reason(
    tmp_path: Path, change: Routes, reason: str
) -> None:
    solver = _governed(tmp_path, _started() | change, [], model="model-a", timeout_s=-1.0)
    with pytest.raises(ScfInstanceError) as raised:
        solver(_CASE)
    assert raised.value.reason == reason


def test_a_governed_instance_needs_the_suite_version(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="suite_version"):
        ScfInstanceSolver(
            base_url="http://scf.test", token="t", repository="r", clone_dir=tmp_path, governed=True
        )
