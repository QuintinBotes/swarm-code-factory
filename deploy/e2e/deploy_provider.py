"""Deploy a sample application through the webhook provider, and break it (#612).

``deploy/scripts/deploy-provider-e2e.sh`` runs this on its own compose stack:

    app     the sample application, its webhook and its repository as GitHub serves
            it, standard library only
    drive   inside the API's container: check that the repository's policy decides,
            deploy a good commit, then a bad one as a canary, and check that the bad
            one is aborted, the good one restored, and the two changes judged
            ``worked`` and ``failed``

What a deployment does not make itself (the two landed changes, the bad one's risk
class and a second person) is written to the database; the rest goes through the API.
"""

from __future__ import annotations

import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

GOOD, BAD = "a" * 40, "bad" + "0" * 37
#: A header value for a throwaway stack: it opens nothing.
HOOK_SECRET = "sample-app-webhook"
DEPLOY_SECONDS = 3
REPO = "scf-e2e/sample-app"
API, APP = "http://localhost:8000", "http://sample-app:8080"


# ------------------------------------------------------------ the sample app
class App(BaseHTTPRequestHandler):
    """Serves the commit it was last deployed at, and is unhealthy at ``BAD``."""

    live: str | None = None
    #: The repository's ``deploy_rules``; ``None`` while its policy cannot be read.
    rules: dict[str, Any] | None = {}  # noqa: RUF012
    deploys: dict[str, str] = {}  # noqa: RUF012 - one application per process

    def do_POST(self) -> None:
        if self.path.startswith("/app/installations/"):
            return self._answer(201, {"token": "sample"})
        if self.path == "/rules":
            App.rules = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["rules"]
            return self._answer(200, {})
        if self.headers.get("X-Forge-Signature") != HOOK_SECRET:
            return self._answer(403, {})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        deploy_id = str(uuid.uuid4())
        App.deploys[deploy_id] = "in_progress"

        def finish() -> None:
            App.live, App.deploys[deploy_id] = body["commit_sha"], "success"

        threading.Timer(DEPLOY_SECONDS, finish).start()
        return self._answer(200, {"id": deploy_id})

    def do_GET(self) -> None:
        if self.path == "/health":
            return self._answer(503 if App.live == BAD else 200, {"commit": App.live})
        if self.path == f"/repos/{REPO}/contents/.forge/policy.yaml":
            if App.rules is None:
                return self._answer(503, {"message": "Service Unavailable"})
            policy = json.dumps({"repo_id": REPO, "deploy_rules": App.rules})
            content = base64.b64encode(policy.encode()).decode()
            return self._answer(200, {"encoding": "base64", "content": content})
        if self.path.startswith(f"/repos/{REPO}/commits/"):
            run = {"name": "build", "status": "completed", "conclusion": "success"}
            return self._answer(200, {"check_runs": [run]})
        state = App.deploys.get(self.path.removeprefix("/deploys/"))
        return self._answer(200 if state else 404, {"state": state})

    def _answer(self, status: int, body: dict[str, Any]) -> None:
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


# ----------------------------------------------------------------- the driver
def call(method: str, url: str, body: Any = None, *, key: str = "") -> Any:
    request = urllib.request.Request(
        url,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {url} -> {exc.code}: {exc.read().decode()[:500]}") from exc


def check(what: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {what}", flush=True)
    if not ok:
        raise SystemExit(1)


def wait_for(what: str, read: Callable[[], Any], done: Callable[[Any], bool]) -> Any:
    deadline = time.monotonic() + 240
    while not done(value := read()):
        if time.monotonic() > deadline:
            raise SystemExit(f"FAIL {what}: still {value}")
        time.sleep(2)
    return value


def seed() -> tuple[str, str, str]:
    """The demo workspace with the two changes; its project id and two people's keys."""
    from sqlalchemy import select

    from scf_api.auth.service import AuthService
    from scf_api.scripts.seed import seed as seed_workspace
    from scf_contracts import GateRequirements, RiskClass
    from scf_contracts.enums import UserRole
    from scf_db.models import (
        AgentRun,
        ChangeOutcome,
        Project,
        RepositoryConnection,
        RiskClassification,
        RunStatus,
        User,
        Workspace,
    )
    from scf_db.session import create_session_factory

    seed_workspace()
    with create_session_factory()() as session:
        workspace = session.scalars(select(Workspace)).one().id
        project = session.scalars(select(Project)).one()
        # A window of under ten seconds, so that a verdict is decided within the run.
        project.settings = {**(project.settings or {}), "outcome_window_days": 0.0001}
        requester = session.scalars(select(User)).one()
        approver = User(
            workspace_id=workspace, email="approver@scf.local", name="Approver", role="admin"
        )
        session.add(approver)
        session.add(RepositoryConnection(workspace_id=workspace, repo_id="1", name=REPO))
        runs = [AgentRun(workspace_id=workspace, status=RunStatus.SUCCEEDED) for _ in range(2)]
        session.add_all(runs)
        session.flush()
        for pr_number, (run, commit) in enumerate(zip(runs, (GOOD, BAD), strict=True), 1):
            session.add(
                ChangeOutcome(
                    workspace_id=workspace,
                    agent_run_id=run.id,
                    repo_full_name=REPO,
                    pr_number=pr_number,
                    outcome="landed",
                    outcome_at=datetime.now(UTC),
                    merge_commit_sha=commit,
                )
            )
        gated = GateRequirements(
            risk_class=RiskClass.HIGH,
            approvals=1,
            deploy_mode="gated",
            red_team=False,
            self_eval=False,
        )
        session.add(
            RiskClassification(
                workspace_id=workspace,
                commit_sha=BAD,
                derived_class=RiskClass.HIGH,
                final_class=RiskClass.HIGH,
                enforcement_mode="enforcing",
                class_requirements={"high": gated.model_dump(mode="json")},
            )
        )
        session.commit()
        people = [requester.id, approver.id]
        project_id = str(project.id)
    auth = AuthService()
    keys = [
        auth.bootstrap_key(workspace_id=workspace, name="e2e", role=UserRole.ADMIN, user_id=person)[
            1
        ]
        for person in people
    ]
    return project_id, keys[0], keys[1]


def app_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


def drive() -> None:
    project, key, approver = seed()
    call(
        "PUT",
        f"{API}/integration/github/app-credentials",
        {"app_id": "1", "installation_id": "1", "private_key": app_key()},
        key=key,
    )
    call(
        "POST",
        f"{API}/auth/secrets",
        {"name": "deploy_sample_app", "secret": HOOK_SECRET, "kind": "integration_token"},
        key=key,
    )
    webhook = {
        "provider": "webhook",
        "url": f"{APP}/deploys",
        "status_url": f"{APP}/deploys/{{id}}",
        "secret_name": "deploy_sample_app",
        "can_restore": True,
    }
    http = {"kind": "http", "url": f"{APP}/health", "retries": 2, "interval_s": 1}
    version = 1

    def configure(provider: dict[str, Any], health: dict[str, Any]) -> None:
        nonlocal version
        environment = {
            "name": "production",
            "rank": 0,
            "requires_approval": False,
            "gate_config": {"required_checks": ["ci_green"]},
            "provider_config": provider,
            "health_check": health,
        }
        body = {"repo_id": REPO, "version": version, "environments": [environment]}
        version = call("PUT", f"{API}/projects/{project}/pipeline", body, key=key)["version"]

    def deploy(commit: str) -> dict[str, Any]:
        body = {"environment": "production", "commit_sha": commit}
        result: dict[str, Any] = call(
            "POST", f"{API}/projects/{project}/deployments", body, key=key
        )
        return result

    def approve(deployment: dict[str, Any]) -> dict[str, Any]:
        url = f"{API}/deployments/{deployment['id']}/decision"
        result: dict[str, Any] = call("POST", url, {"decision": "approve"}, key=approver)
        return result

    def settled(deployment: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = wait_for(
            "the deployment to settle",
            lambda: call("GET", f"{API}/deployments/{deployment['id']}", key=key),
            lambda d: d["state"] in ("succeeded", "failed", "rolled_back"),
        )
        steps = [t["to_state"] for t in result["transitions"]]
        print(f"     {deployment['commit_sha'][:7]}: {' > '.join(steps)}")
        return result

    for what, provider, health, reason in (
        ("no provider", {"provider": "null"}, http, "deploy_provider_not_configured"),
        ("no health check", webhook, {"kind": "none"}, "health_check_not_configured"),
    ):
        configure(provider, health)
        refused = deploy(GOOD)
        check(
            f"in production, {what} is refused: {refused['failure_reason']}",
            refused["state"] == "gate_rejected" and reason in refused["failure_reason"],
        )

    configure(webhook, http)
    for what, rules, reason in (
        ("does not declare the environment", {"environments": ["staging"]}, "not declared"),
        ("cannot be read", None, "could not be read"),
    ):
        call("POST", f"{APP}/rules", {"rules": rules})
        refused = deploy(GOOD)
        check(
            f"a policy that {what} refuses: {refused['failure_reason']}",
            refused["state"] == "gate_rejected" and reason in refused["failure_reason"],
        )
    call("POST", f"{APP}/rules", {"rules": {"restricted_environments": ["production"]}})
    good = deploy(GOOD)
    check("an environment it restricts waits for a person", good["state"] == "awaiting_approval")
    good = approve(good)
    check("the deploy is in progress when the API answers", good["state"] == "deploying")
    call("POST", f"{APP}/rules", {"rules": {}})
    good = settled(good)
    check("the worker finishes the good deploy", good["state"] == "succeeded")
    live = call("GET", f"{APP}/health")["commit"]
    check("the sample app serves the good commit", live == GOOD)

    bad = deploy(BAD)
    check("the bad change waits for a person", bad["state"] == "awaiting_approval")
    bad = settled(approve(bad))
    rollout = call("GET", f"{API}/deployments/{bad['id']}/rollout", key=key)
    check(f"its canary is aborted: {bad['failure_reason']}", rollout["decision"] == "aborted")
    check("and rolled back", bad["state"] == "rolled_back")
    live = call("GET", f"{APP}/health")["commit"]
    check("the sample app serves the good commit again", live == GOOD)

    def verdicts() -> dict[int, Any]:
        found = call("GET", f"{API}/observability/analytics/outcomes", key=key)
        return {v["pr_number"]: v for v in found}

    final = wait_for(
        "the verdicts",
        verdicts,
        lambda v: {n: c["verdict"] for n, c in v.items()} == {1: "worked", 2: "failed"},
    )
    for pr_number, name in ((1, "good"), (2, "bad")):
        signals = [e["signal"] for e in final[pr_number]["evidence"]]
        check(f"the {name} change's verdict is {final[pr_number]['verdict']}: {signals}", True)
    print("PASS")


if __name__ == "__main__":
    if sys.argv[1:] == ["app"]:
        ThreadingHTTPServer(("", 8080), App).serve_forever()
    elif sys.argv[1:] == ["drive"]:
        drive()
    else:
        raise SystemExit(__doc__)
