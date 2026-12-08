"""Drive a running SCF instance as a forge-factory-bench solver (FR-015, #197, #301).

By default the adapter targets a development instance's direct run path. It submits a
case's issue text to ``POST /agent/runs`` against a repository connected to the
instance, waits for the run to finish, and collects the change from the branch the
run pushed (``artifacts["branch"]``), read from a local clone of that repository.
Each case's repository tree must already be on its base branch, ``bench/<case id>``
by default.

With ``governed=True`` it scores a governed instance, the configuration outside
development (#301). For each case it creates a board task, or reuses the one labelled
with the suite version and case id, and starts a governed run for it. It follows the
workflow run rather than one agent run, since a retried step gets a new agent run id.
A bench approver (``approver_token``) approves the spec and plan gates the run stops
at; without one a person approves them in SCF. The pull request gate is never
approved: a case ends at a pull request awaiting review (FR-018), and its change is
collected from that pull request's branch.

A run that does not succeed, or that made no commits, yields an empty patch, so the
case is scored not resolved. An instance that cannot be reached, refuses a request,
times out, or stops the run where only a person can move it on raises
:class:`ScfInstanceError`, so the harness records an infrastructure error with the
reason.
"""

from __future__ import annotations

import itertools
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from scf_eval.golden import GoldenCase

#: Run statuses after which a run changes no more.
_TERMINAL = frozenset({"succeeded", "failed", "escalated", "cancelled"})
#: Workflow states a governed run stops in without a pull request.
_STOPPED = frozenset({"needs_human_input", "failed", "cancelled", "closed", "merged"})
#: Why a governed run parks when its own change failed: scored not resolved.
_NOT_RESOLVED = frozenset({"agent failed", "retry budget exhausted"})


class ScfInstanceError(RuntimeError):
    """The instance could not score a case; ``reason`` names why."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class ScfInstanceSolver:
    """A :class:`~scf_eval.sweval.bench.Solver` backed by a running SCF instance.

    A governed run refuses a ``model`` field: it runs the model the instance is
    configured with. On a governed instance ``model`` names the model expected, and a
    run on another is an infrastructure error.
    """

    name = "scf-instance"

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        repository: str,
        clone_dir: str | Path,
        base_branch: str = "bench/{case_id}",
        model: str | None = None,
        governed: bool = False,
        suite_version: str = "",
        approver_token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        poll_interval_s: float = 10.0,
        timeout_s: float = 3600.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if governed and not suite_version:
            raise ValueError("a governed instance keys each case's task by suite_version")
        self.models: tuple[str, ...] = (model,) if model else ()
        self.last_cost_usd: float | None = None
        #: Results from another instance or repository are never reused on resume.
        self.key = f"{base_url.rstrip('/')} {repository}"
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._repository = repository
        self._clone = Path(clone_dir)
        self._base_branch = base_branch
        self._model = model
        self._governed = governed
        self._suite_version = suite_version
        self._approver_token = approver_token
        self._transport = transport
        self._poll_interval_s = poll_interval_s
        self._timeout_s = timeout_s
        self._sleep = sleep

    def __call__(self, case: GoldenCase) -> dict[str, str]:
        base = self._base_branch.format(case_id=case.id)
        target = {"repo": self._repository, "base_branch": base, "role": "primary"}
        headers = {"Authorization": f"Bearer {self._token}"}
        with httpx.Client(
            base_url=self._base_url, transport=self._transport, headers=headers, timeout=30.0
        ) as client:
            run = self._governed_run if self._governed else self._direct_run
            branch = run(client, case, target)
        if not branch:
            return {}
        self._git("fetch", "--quiet", "origin", base, branch)
        # shortcut: a deleted file cannot be expressed as a file write, so it is dropped;
        # extend the solve contract if a case ever needs a deletion.
        changed = self._git(
            "diff",
            "--name-only",
            "--no-renames",
            "--diff-filter=AM",
            f"origin/{base}...origin/{branch}",
        )
        return {path: self._git("show", f"origin/{branch}:{path}") for path in changed.splitlines()}

    def _direct_run(
        self, client: httpx.Client, case: GoldenCase, target: dict[str, str]
    ) -> str | None:
        """A development instance's run, followed by its agent run id; its branch."""
        body: dict[str, Any] = {"objective": case.query, "repo_targets": [target]}
        if self._model:
            body["model"] = self._model
        created = client.post("/agent/runs", json=body)
        if created.status_code == httpx.codes.CONFLICT:
            raise ScfInstanceError(
                _detail(created), "the instance refused a direct run; pass governed=True"
            )
        run_id = _ok(created).json()["run_id"]
        deadline = time.monotonic() + self._timeout_s
        while True:
            resp = client.get(f"/agent/runs/{run_id}")
            # A governed run's agent run reads as not found until the workflow's gates pass.
            if resp.status_code != httpx.codes.NOT_FOUND:
                run: dict[str, Any] = _ok(resp).json()
                if run.get("status") in _TERMINAL:
                    break
            if time.monotonic() > deadline:
                raise ScfInstanceError("timeout", f"run {run_id} after {self._timeout_s:.0f}s")
            self._sleep(self._poll_interval_s)
        artifacts = run.get("artifacts") or {}
        self.last_cost_usd = (artifacts.get("model_usage") or {}).get("cost_usd")
        # A run that made no commits never pushes its branch: nothing to collect.
        no_changes = (artifacts.get("pull_request") or {}).get("status") == "no_changes"
        if run.get("status") != "succeeded" or no_changes:
            return None
        branch: str | None = artifacts.get("branch")
        return branch

    def _governed_run(
        self, client: httpx.Client, case: GoldenCase, target: dict[str, str]
    ) -> str | None:
        """A governed run on the case's task, followed to its pull request; its branch."""
        body = {
            "objective": case.query,
            "task_id": self._task(client, case, target),
            "repo_targets": [target],
        }
        workflow_run_id = _ok(client.post("/agent/runs", json=body)).json().get("workflow_run_id")
        if not workflow_run_id:
            raise ScfInstanceError("ungoverned_run", "the instance ran the case outside a workflow")
        deadline = time.monotonic() + self._timeout_s
        while True:
            run = _ok(client.get(f"/workflow/runs/{workflow_run_id}")).json()
            context: dict[str, Any] = run.get("context") or {}
            state = str(run.get("current_state"))
            branch: str | None = (context.get("pull_request") or {}).get("branch")
            if branch:
                break
            if state in ("spec_review", "plan_review"):
                self._approve(client, workflow_run_id, gate=state.removesuffix("_review"))
            elif state in _STOPPED:
                last = (context.get("transitions") or [{}])[-1]
                why = (last.get("payload") or {}).get("reason") or state
                if state == "needs_human_input" and why in _NOT_RESOLVED:
                    break
                raise ScfInstanceError(f"run_{state}", f"workflow run {workflow_run_id}: {why}")
            if time.monotonic() > deadline:
                raise ScfInstanceError(
                    "timeout",
                    f"workflow run {workflow_run_id} still {state} after {self._timeout_s:.0f}s",
                )
            self._sleep(self._poll_interval_s)
        self._account(client, uuid.UUID(workflow_run_id), context)
        return branch

    def _task(self, client: httpx.Client, case: GoldenCase, target: dict[str, str]) -> str:
        """The case's board task, keyed by suite version and case id; created when absent."""
        label = f"bench:{self._suite_version}:{case.id}"
        found = _ok(client.get("/board/tasks", params={"label": label})).json()
        if found:
            return str(found[0]["id"])
        task = {
            "title": f"Bench case {case.id} ({self._suite_version})",
            "description": case.query,
            "repo_targets": [target],
            "labels": [label],
        }
        return str(_ok(client.post("/board/tasks", json=task)).json()["id"])

    def _approve(self, client: httpx.Client, workflow_run_id: str, *, gate: str) -> None:
        """Approve the run's pending ``gate`` as the bench approver; never a ``pr`` gate."""
        if self._approver_token is None:
            return  # a person approves it in SCF
        headers = {"Authorization": f"Bearer {self._approver_token}"}
        query = {"status": "pending", "gate_type": gate}
        for summary in _ok(client.get("/approvals", params=query, headers=headers)).json():
            path = f"/approvals/{summary['id']}"
            request = _ok(client.get(path, headers=headers)).json()
            if request.get("workflow_run_id") != workflow_run_id:
                continue
            decision = {"decision": "approve", "note": "bench approver"}
            resp = client.post(f"{path}/decision", json=decision, headers=headers)
            if resp.status_code == httpx.codes.CONFLICT and "already" in _detail(resp):
                continue  # decided meanwhile; the next poll sees where the run went
            _ok(resp)

    def _account(
        self, client: httpx.Client, workflow_run_id: uuid.UUID, context: dict[str, Any]
    ) -> None:
        """Sum the cost of every attempt's agent run; record the models the run named."""
        cost: float | None = None
        for attempt in itertools.count():
            resp = client.get(f"/agent/runs/{_agent_run_id(workflow_run_id, attempt)}")
            if resp.status_code == httpx.codes.NOT_FOUND:
                break
            usage = (_ok(resp).json().get("artifacts") or {}).get("model_usage") or {}
            if usage.get("cost_usd") is not None:
                cost = (cost or 0.0) + usage["cost_usd"]
        # shortcut: a reviewer's agent run keeps its usage outside the run's artifacts, so
        # GET /agent/runs/{id} does not return it; add it here once the API does.
        self.last_cost_usd = cost
        reviews = context.get("reviews") or []
        builders = {r["builder_model"] for r in reviews if r.get("builder_model")}
        if self._model and builders - {self._model}:
            raise ScfInstanceError(
                "model_mismatch", f"the instance ran {sorted(builders)}, not {self._model}"
            )
        named = [r.get(key) for r in reviews for key in ("builder_model", "reviewer_model")]
        self.models = tuple(dict.fromkeys([*self.models, *filter(None, named)]))

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self._clone, check=True, capture_output=True, text=True
        ).stdout


def _agent_run_id(workflow_run_id: uuid.UUID, attempt: int) -> uuid.UUID:
    """The id a workflow run's agent step gives the agent run of ``attempt``.

    Mirrors ``scf_workflow.temporal.ids.agent_run_id``; a test pins the two together.
    """
    return uuid.uuid5(workflow_run_id, f"{workflow_run_id}:run_agent:{attempt}")


def _ok(resp: httpx.Response) -> httpx.Response:
    """``resp``, else :class:`ScfInstanceError` naming the API's reason for the error."""
    if resp.is_error:
        where = f"{resp.request.method} {resp.request.url.path} answered {resp.status_code}"
        raise ScfInstanceError(_detail(resp), where)
    return resp


def _detail(resp: httpx.Response) -> str:
    """The API's reason for an error response (its ``detail``), else the raw body."""
    try:
        detail = resp.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return resp.text
    # A structured detail names its reason under ``error``.
    return str(detail.get("error", detail) if isinstance(detail, dict) else detail)


__all__ = ["ScfInstanceError", "ScfInstanceSolver"]
