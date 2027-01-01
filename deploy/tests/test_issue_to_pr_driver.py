"""The issue-to-pull-request driver (#369, #383) against a stand-in for GitHub and SCF.

The stand-in accepts a call only when SCF's own app has the route and takes the body, so
a change of the API fails here and not first in the install test, which spends tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator

from scf_api.main import create_app
from scf_api.routers.integration import GitHubAppCredentialsIn
from scf_contracts.env import names

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))
import issue_to_pr as driver

REAL_CLOCK = {"monotonic": time.monotonic, "sleep": time.sleep}
REPO = "octo/sandbox"
TAG = "scf-e2e-kind-0a1b2c3d"
RUN = str(uuid.uuid4())
ATTEMPT = str(uuid.uuid4())
IDS = {
    name: str(uuid.uuid4()) for name in ("repository", "project", "connection", "secret", "task")
}
BRANCH = f"scf/octo-sandbox-7/run-{uuid.UUID(ATTEMPT).hex[:12]}"
ADMIN = "scf_admin-key-for-the-test"
PEM = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    .decode()
)
SECRETS = {
    "SCF_GITHUB_APP_ID": "482915",
    "SCF_GITHUB_INSTALLATION_ID": "7719302",
    "SCF_GITHUB_WEBHOOK_SECRET": "webhook-secret-value",
    "SCF_GITHUB_TEST_REPO": REPO,
    "SCF_GITHUB_APP_PRIVATE_KEY": PEM,
    "ANTHROPIC_API_KEY": "anthropic-key-value",
    "OPENAI_API_KEY": "openai-key-value",
}


class FakeGitHub:
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.branches = ["scf/octo-sandbox-17/run-0123456789ab"]  # another test's
        self.token_body: dict[str, Any] = {}

    def deliver_pull_request(self) -> None:
        issue = self.issues[-1]
        url = f"https://github.com/{REPO}/pull/8"
        pull = {
            "number": 8,
            "title": f"{REPO}#{issue['number']}: {issue['title']}",
            "body": "",
            "state": "open",
            "html_url": url,
            "changed_files": 2,
            "base": {"ref": "main"},
            "head": {"ref": BRANCH, "sha": "c" * 40},
        }
        self.branches.append(BRANCH)
        self.pulls.append(pull)
        text = f"Pull request: {url}\n<!-- scf:run:{RUN} -->"
        self.comments.append({"id": 91, "body": text})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/access_tokens"):
            self.token_body = body
            return httpx.Response(201, json={"token": "ghs_" + "a1" * 18})
        if method == "GET" and path == "":
            repo = {"default_branch": "main", "owner": {"type": "User", "login": "octo"}}
            return httpx.Response(200, json=repo)
        if method == "POST" and path == "/issues":
            self.issues.append({**body, "number": 7, "state": "open"})
            return httpx.Response(201, json=self.issues[-1])
        if method == "POST" and path == "/issues/7/labels":
            return httpx.Response(200, json=[])
        if method == "GET" and path == "/issues/7/comments":
            return httpx.Response(200, json=self.comments)
        if method == "GET" and path == "/issues":
            return httpx.Response(200, json=self.issues)
        if method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[p for p in self.pulls if p["state"] == "open"])
        if method == "GET" and path == "/pulls/8":
            return httpx.Response(200, json=self.pulls[0])
        if method == "PATCH":
            for row in self.pulls if path == "/pulls/8" else self.issues:
                row.update(body)
            return httpx.Response(200, json={})
        if method == "GET" and path == "/git/matching-refs/heads/scf/":
            return httpx.Response(200, json=[{"ref": f"refs/heads/{b}"} for b in self.branches])
        if method == "DELETE" and path.startswith("/git/refs/heads/"):
            self.branches.remove(path.removeprefix("/git/refs/heads/"))
            return httpx.Response(204)
        return httpx.Response(500, text=f"the stand-in has no {method} {path}")


class FakeSCF:
    """An install that takes the issue through the gates in ``gates``."""

    api = create_app().openapi()

    def __init__(self, github: FakeGitHub, gates: tuple[str, ...] = ("spec", "pr")) -> None:
        self.github = github
        self.gates = list(gates)
        self.webhook_secret = "made by the server"
        self.budgets: list[dict[str, Any]] = []
        self.ready = True
        self.dispatched = True
        self.sandbox_kind = "container"
        self.scenarios = [{"id": str(uuid.uuid4()), "state": s} for s in ("draft", "rejected")]

    def _check(self, request: httpx.Request) -> None:
        method, path = request.method.lower(), request.url.path
        fits = [
            template
            for template, methods in self.api["paths"].items()
            if method in methods and re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", template), path)
        ]
        assert fits, f"SCF has no {method} {path}"
        route = self.api["paths"][min(fits, key=lambda template: template.count("{"))][method]
        known = {param["name"] for param in route.get("parameters", [])}
        assert set(request.url.params) <= known, request.url
        if "requestBody" in route:
            schema = route["requestBody"]["content"]["application/json"]["schema"]
            document = {**schema, "components": self.api["components"]}
            Draft202012Validator(document).validate(json.loads(request.content))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {ADMIN}"
        self._check(request)
        return httpx.Response(200, json=self._answer(request))

    def _answer(self, request: httpx.Request) -> Any:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/integration/github/app-credentials":
            GitHubAppCredentialsIn.model_validate(body)
        if path == "/integration/repositories":
            return {"id": IDS["repository"], "default_branch": "main"}
        if path == "/integration/routes/map":
            return [{"kind": "project", "board_id": IDS["project"]}]
        if path == "/observability/analytics/budgets":
            self.budgets.append(body)
        if path == "/integrations/pm/connections":
            return {"id": IDS["connection"]}
        if path == "/auth/secrets":
            name = f"pm-webhook:github_issues:{REPO}"
            return [{"id": IDS["secret"], "name": name}]
        if path.endswith("/rotate"):
            self.webhook_secret = body["secret"]
        if path.endswith("/readiness"):
            gaps = [] if self.ready else [{"code": "no_policy", "detail": "no policy file"}]
            return {"ready": self.ready, "gaps": gaps}
        if path.startswith("/integrations/pm/webhooks/"):
            digest = hmac.new(self.webhook_secret.encode(), request.content, hashlib.sha256)
            assert request.headers["x-hub-signature-256"] == f"sha256={digest.hexdigest()}"
            assert request.headers["x-github-event"] == "issues"
            assert (body["action"], body["label"]["name"]) == ("labeled", "scf:run")
        if path == "/observability/audit":
            return [{"action": "pm_dispatch_skipped", "status": "no_route"}]
        if path == "/workflow/runs":
            title = self.github.issues[-1]["title"]
            return {"items": [{"id": RUN, "title": title}] if self.dispatched else []}
        if path == "/approvals":
            if self.gates[0] == "pr" and not self.github.pulls:
                self.github.deliver_pull_request()
            if self.gates[0] in ("coding", "failed"):
                return []
            gate = {
                "id": str(uuid.uuid4()),
                "gate_type": self.gates[0],
                "workflow_run_id": RUN,
                "task_id": IDS["task"],
            }
            return [gate, {**gate, "workflow_run_id": str(uuid.uuid4())}]
        if path == f"/tasks/{IDS['task']}/held-out-scenarios":
            return self.scenarios
        if path == f"/tasks/{IDS['task']}/held-out-scenarios/{self.scenarios[0]['id']}/approve":
            self.scenarios[0]["state"] = "approved"
        if path.endswith("/decision"):
            assert all(row["state"] != "draft" for row in self.scenarios)
            self.gates.pop(0)
        if path == f"/workflow/runs/{RUN}":
            state = {"pr": "awaiting_review", "failed": "failed"}.get(self.gates[0], "coding")
            reason = [{"payload": {"reason": "the build broke"}}]
            return {"current_state": state, "context": {"transitions": reason}}
        if path == f"/workflow/runs/{RUN}/evidence":
            return {"agent_run_id": ATTEMPT, "note": f"key {ADMIN}"}
        if path == f"/agent/runs/{ATTEMPT}":
            return {"artifacts": {"sandbox_kind": self.sandbox_kind}}
        if path.endswith("/trace"):
            return {"steps": [PEM, json.dumps(PEM), PEM.splitlines()[3], "sk-" + "b" * 30]}
        return {}


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    for name in driver.REQUIRED:
        for alias in filter(None, names(name)):
            monkeypatch.delenv(alias, raising=False)
        monkeypatch.setenv(name, SECRETS[name])
    clock = [0.0]  # moves only while the driver waits
    monkeypatch.setattr(driver.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(driver.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    return driver.load_settings()


def _run(settings: Any, github: FakeGitHub, scf: FakeSCF, folder: Path) -> dict[str, Any]:
    return driver.issue_to_pull_request(
        "http://scf.test",
        ADMIN,
        settings,
        TAG,
        driver.Artifacts(folder, driver.known_secrets(settings)),
        scf_transport=httpx.MockTransport(scf),
        github_transport=httpx.MockTransport(github),
    )


def test_an_issue_becomes_a_pull_request_and_is_cleaned_up(settings: Any, tmp_path: Path) -> None:
    github = FakeGitHub()
    scf = FakeSCF(github)
    seen = _run(settings, github, scf, tmp_path)
    assert (seen["result"], seen["pull_request"], seen["issue"]) == ("passed", 8, 7)
    assert seen["gates_approved"] == ["spec"] and seen["sandbox_kind"] == "container"
    [budget] = scf.budgets
    assert budget["hard_cap"] is True and budget["amount"] == driver.MAX_USD
    assert github.token_body["repositories"] == ["sandbox"]

    # Nothing CI uploads holds a secret, however it was written.
    written = "".join(path.read_text() for path in tmp_path.iterdir())
    assert "[SCF_GITHUB_APP_PRIVATE_KEY]" in written and "[admin token]" in written
    lines = [line for line in PEM.splitlines() if "-----" not in line]
    others = [value for name, value in SECRETS.items() if "PRIVATE" not in name]
    secret_values = [*lines, *others, ADMIN, "ghs_", "sk-bbb"]
    assert [value for value in secret_values if value in written] == []

    transport = httpx.MockTransport(github)
    done = driver.cleanup(settings, TAG, transport=transport)
    assert done == ["closed pull request #8", f"deleted branch {BRANCH}", "closed issue #7"]
    assert github.pulls[0]["state"] == github.issues[0]["state"] == "closed"
    assert github.branches == ["scf/octo-sandbox-17/run-0123456789ab"]
    assert driver.cleanup(settings, TAG, transport=transport) == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"ready": False}, "not ready for a run: no_policy: no policy file"),
        ({"dispatched": False}, r"no run for the issue.*\['no_route'\]"),
        ({"gates": ["spec", "failed"]}, "ended as failed: .*the build broke"),
        ({"gates": ["deploy"]}, "waits at a deploy gate"),
        ({"gates": ["coding"]}, "no pull request gate after 1200 seconds: the run is in coding"),
        ({"sandbox_kind": "worktree"}, "used a worktree sandbox"),
    ],
)
def test_a_wrong_outcome_fails_and_says_why(
    settings: Any, tmp_path: Path, change: dict, why: str
) -> None:
    github = FakeGitHub()
    scf = FakeSCF(github)
    for name, value in change.items():
        setattr(scf, name, value)
    with pytest.raises(driver.ScenarioError, match=why):
        _run(settings, github, scf, tmp_path)
    assert json.loads((tmp_path / "evidence.json").read_text())["result"].startswith("failed: ")
    if change == {"ready": False}:
        assert github.issues == [], "nothing is spent on a repository that is not ready"


@pytest.mark.parametrize(
    ("pull", "why"),
    [
        ({"changed_files": 0}, "changes no file"),
        ({"base": {"ref": "release"}}, "targets release, not main"),
        ({"title": "Unrelated", "body": ""}, "does not name the issue"),
    ],
)
def test_a_wrong_pull_request_fails(settings: Any, tmp_path: Path, pull: dict, why: str) -> None:
    github = FakeGitHub()
    deliver = github.deliver_pull_request

    def wrong() -> None:
        deliver()
        github.pulls[0].update(pull)

    github.deliver_pull_request = wrong  # type: ignore[method-assign]
    with pytest.raises(driver.ScenarioError, match=why):
        _run(settings, github, FakeSCF(github), tmp_path)


def test_two_comments_for_one_run_fail(settings: Any, tmp_path: Path) -> None:
    github = FakeGitHub()
    deliver = github.deliver_pull_request

    def twice() -> None:
        deliver()
        github.comments *= 2

    github.deliver_pull_request = twice  # type: ignore[method-assign]
    with pytest.raises(driver.ScenarioError, match="2 comments name the run"):
        _run(settings, github, FakeSCF(github), tmp_path)


def test_check_names_each_missing_secret_and_shows_no_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert driver.main(["check"]) == 0
    monkeypatch.setenv("SCF_GITHUB_WEBHOOK_SECRET", "")  # what an unset secret gives
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    capsys.readouterr()
    assert driver.main(["check"]) == 1
    out = capsys.readouterr().out
    assert "(repository secret OPENAI_API_KEY)" in out
    assert f"(repository secret {names('SCF_GITHUB_WEBHOOK_SECRET')[1]})" in out
    assert "is this repository" in out
    assert not [value for value in SECRETS.values() if value in out]
    with pytest.raises(driver.ScenarioError, match="OPENAI_API_KEY is not set"):
        driver.load_settings()


def test_the_local_clis_stand_in_for_the_model_keys_and_spend_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SCF_E2E_LOCAL_CLI", "1")
    chosen = driver.load_settings()
    assert (chosen.anthropic_key, chosen.openai_key) == ("", "")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert driver.problems() == []

    for name in ("claude", "codex"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    for name, real in REAL_CLOCK.items():  # the bridge is a real process
        monkeypatch.setattr(driver.time, name, real)
    with driver.cli_bridge(tmp_path / "bridge.log") as given:
        port = given["SCF_CLI_BRIDGE_URL"].rsplit(":", 1)[1]
        local = f"http://127.0.0.1:{port}"
        assert httpx.post(f"{local}/v1/complete", json={}).status_code == 401
    with pytest.raises(httpx.TransportError):
        httpx.get(f"{local}/health")

    (tmp_path / "codex").unlink()
    with (
        pytest.raises(driver.ScenarioError, match="both be installed"),
        driver.cli_bridge(tmp_path / "bridge.log"),
    ):
        pass


def test_the_settings_never_show_a_secret(settings: Any) -> None:
    shown = repr(settings)
    assert not re.search("PRIVATE KEY|-value", shown), shown
