"""Take one GitHub issue to a pull request through an installed SCF (#369, #383).

The install tests call :func:`issue_to_pull_request` with the address of a running
install and an admin key; everything else goes through SCF's public API and GitHub's.
The driver knows nothing about how SCF is installed, so kind and Compose share it.

    uv run python deploy/e2e/issue_to_pr.py check     # names each missing setting
    uv run python deploy/e2e/issue_to_pr.py cleanup   # removes what SCF_E2E_TAG left

It needs the settings in ``REQUIRED`` and a disposable repository: see
docs/self-hosting/testing-installs.md. It spends model tokens, up to ``MAX_USD``,
or with ``SCF_E2E_LOCAL_CLI=1`` the allowance of this machine's ``claude`` and ``codex``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from scf_contracts.env import getenv, names
from scf_integrations.github_auth import build_app_jwt

GITHUB = "https://api.github.com"
REQUIRED = (
    "SCF_GITHUB_APP_ID",
    "SCF_GITHUB_INSTALLATION_ID",
    "SCF_GITHUB_WEBHOOK_SECRET",
    "SCF_GITHUB_TEST_REPO",
    "SCF_GITHUB_APP_PRIVATE_KEY",
    "ANTHROPIC_API_KEY",
    # SCF refuses a reviewer of the builder's own model family.
    "OPENAI_API_KEY",
)
MODEL_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
BUILDER_MODEL = "claude-sonnet-5-5"
REVIEWER_MODEL = "gpt-6.1-sol"
#: Tokens one agent run may use, for the install's SCF_AGENT_RUN_TOKEN_BUDGET.
TOKEN_BUDGET = 100_000
#: What the install's workspace may spend: SCF makes no further model call after it.
MAX_USD = 3
RUN_LABEL = "scf:run"
#: Gates a person passes before the pull request; any other one stops the test.
EARLY_GATES = {"spec", "plan"}
ENDED = {"failed", "cancelled", "closed", "merged", "needs_human_input"}


class ScenarioError(AssertionError):
    """The install did not do what the scenario asks."""


@dataclass(frozen=True)
class Settings:
    app_id: str
    installation_id: str
    repo: str
    webhook_secret: str = field(repr=False)
    private_key: str = field(repr=False)
    anthropic_key: str = field(repr=False)
    openai_key: str = field(repr=False)


def _setting(name: str) -> str:
    return (getenv(name) or "").strip()


def local_cli() -> bool:
    """Whether the signed-in ``claude`` (builder) and ``codex`` (reviewer) of this machine
    stand in for the two model keys."""
    return getenv("SCF_E2E_LOCAL_CLI") == "1"


@contextmanager
def cli_bridge(log: Path) -> Iterator[dict[str, str]]:
    """The settings of a CLI bridge of this test's own, for an install on this machine.

    It listens on loopback only, with a port and a token of its own, so it is never the one
    another stack uses.
    """
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    token = secrets.token_urlsafe(32)
    shared = {"SCF_CLI_BRIDGE_TOKEN": token, "SCF_LOCAL_CLI_PREFERENCE": "claude,codex"}
    # The last two name the folder of a sign-in that is not in the home folder.
    passed = ("PATH", "HOME", "USER", "TMPDIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
    own = {name: os.environ[name] for name in passed if name in os.environ}
    with log.open("w") as out:
        bridge = subprocess.Popen(
            [sys.executable, "-m", "scf_cli_bridge.main"],
            env={**own, **shared, "SCF_CLI_BRIDGE_PORT": str(port)},
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:

            def health() -> dict[str, Any] | None:
                if bridge.poll() is not None:
                    raise ScenarioError(f"the CLI bridge stopped: {log.read_text()[-500:]}")
                try:
                    return dict(httpx.get(f"http://127.0.0.1:{port}/health").json())
                except httpx.TransportError:
                    return None

            clis = _wait("CLI bridge", 60, health, log.read_text, every=1)["clis"]
            if clis != ["claude", "codex"]:
                raise ScenarioError(f"claude and codex must both be installed, found {clis}")
            yield {
                **shared,
                "SCF_MODEL_PROVIDER": "local_cli",
                "SCF_CLI_BRIDGE_URL": f"http://host.docker.internal:{port}",
            }
        finally:
            bridge.terminate()
            bridge.wait(timeout=30)


def problems() -> list[str]:
    """Why the scenario cannot start. The repository's secrets keep the old prefix (their
    values cannot be read back to rename them), so a missing one is named both ways."""
    found = []
    for name in REQUIRED:
        if not _setting(name) and not (local_cli() and name in MODEL_KEYS):
            _, secret = names(name)
            found.append(f"{name} is not set (repository secret {secret or name})")
    repo, key = _setting("SCF_GITHUB_TEST_REPO"), _setting("SCF_GITHUB_APP_PRIVATE_KEY")
    if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        found.append("SCF_GITHUB_TEST_REPO is not owner/name")
    if repo and repo.lower() == (getenv("GITHUB_REPOSITORY") or "").lower():
        found.append("SCF_GITHUB_TEST_REPO is this repository; it must be a disposable one")
    if key and "PRIVATE KEY-----" not in key:
        found.append("SCF_GITHUB_APP_PRIVATE_KEY is not a PEM private key")
    return found


def load_settings() -> Settings:
    if found := problems():
        raise ScenarioError("cannot run the scenario: " + "; ".join(found))
    return Settings(
        app_id=_setting("SCF_GITHUB_APP_ID"),
        installation_id=_setting("SCF_GITHUB_INSTALLATION_ID"),
        repo=_setting("SCF_GITHUB_TEST_REPO"),
        webhook_secret=_setting("SCF_GITHUB_WEBHOOK_SECRET"),
        private_key=_setting("SCF_GITHUB_APP_PRIVATE_KEY"),
        # With the local CLIs a key that is set must not be used, or spent, by accident.
        anthropic_key="" if local_cli() else _setting("ANTHROPIC_API_KEY"),
        openai_key="" if local_cli() else _setting("OPENAI_API_KEY"),
    )


# --------------------------------------------------------------------------- #
# Artifacts                                                                   #
# --------------------------------------------------------------------------- #
#: Credentials made during a run, which no setting names.
_TOKENS = re.compile(
    r"gh[a-z]_[\w.-]{16,}|github_pat_\w+|sk-[\w-]{16,}"
    r"|-----BEGIN[^-]*KEY-----[\s\S]*?(?:-----END[^-]*-----|\Z)"
)


def scrub(text: str, known: Mapping[str, str]) -> str:
    """``text`` without any value of ``known`` (name -> secret), nor any known token form."""
    for name, value in known.items():
        # A key is logged whole, as JSON or line by line: its lines cover all three.
        for part in re.split(r"\\n|\s+", value):
            if len(part) >= 4 and "-----" not in part:
                text = text.replace(part, f"[{name}]")
    return _TOKENS.sub("[credential]", text)


class Artifacts:
    """The one way a test writes a file that CI uploads: scrubbed."""

    def __init__(self, folder: Path, known: Mapping[str, str]) -> None:
        self.folder = folder
        self.known = dict(known)
        folder.mkdir(parents=True, exist_ok=True)

    def write(self, name: str, content: str | dict[str, Any]) -> None:
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        (self.folder / name).write_text(scrub(text, self.known), encoding="utf-8")


def known_secrets(settings: Settings, **more: str) -> dict[str, str]:
    values = (settings.app_id, settings.installation_id, settings.webhook_secret, settings.repo)
    values += (settings.private_key, settings.anthropic_key, settings.openai_key)
    return {**dict(zip(REQUIRED, values, strict=True)), **more}


# --------------------------------------------------------------------------- #
# The two APIs                                                                #
# --------------------------------------------------------------------------- #
class Api:
    """``call(method, path, body)``: the parsed answer, or an error with SCF's or GitHub's why."""

    def __init__(self, base_url: str, token: str, **client: Any) -> None:
        self._base = base_url.rstrip("/")
        headers = {"Authorization": f"Bearer {token}"}
        # The readiness check asks a worker, for up to 120 seconds.
        self._http = httpx.Client(headers=headers, timeout=150, **client)

    def call(self, method: str, path: str, body: Any = None, **request: Any) -> Any:
        resp = self._http.request(method, self._base + path, json=body, **request)
        if resp.is_error:
            raise ScenarioError(f"{method} {path} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json() if resp.content else None

    def poll(self, path: str) -> Any:
        """``GET path``, or ``None`` when the server is briefly away: the caller asks again."""
        try:
            resp = self._http.get(self._base + path)
        except httpx.TransportError:
            return None
        if resp.status_code == 429 or resp.status_code >= 500:
            return None
        if resp.is_error:
            raise ScenarioError(f"GET {path} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json()


def github_token(settings: Settings, **client: Any) -> str:
    """An installation token for the test repository only; GitHub ends it after an hour."""
    app = Api(GITHUB, build_app_jwt(settings.app_id, settings.private_key), **client)
    minted = app.call(
        "POST",
        f"/app/installations/{settings.installation_id}/access_tokens",
        {
            "repositories": [settings.repo.split("/")[1]],
            # GitHub refuses, and names it, when the App lacks one of these.
            "permissions": {
                "contents": "write",
                "pull_requests": "write",
                "issues": "write",
                "checks": "read",
                "metadata": "read",
            },
        },
    )
    return str(minted["token"])


def _sender(github: Api, repo: str) -> str:
    """A person who may write to the repository: SCF asks GitHub before it starts a run."""
    owner = github.call("GET", f"/repos/{repo}")["owner"]
    if owner["type"] == "User":
        return str(owner["login"])
    for person in github.call("GET", f"/repos/{repo}/collaborators?per_page=100"):
        if person["type"] == "User" and person["permissions"].get("push"):
            return str(person["login"])
    raise ScenarioError("no person can write to the test repository")


# --------------------------------------------------------------------------- #
# The scenario                                                                #
# --------------------------------------------------------------------------- #
def _connect(scf: Api, settings: Settings, pm_token: str) -> str:
    """Set the install up as its administrator would; returns the issue connection's id."""
    repo = settings.repo
    scf.call(
        "PUT",
        "/integration/github/app-credentials",
        {
            "app_id": settings.app_id,
            "installation_id": settings.installation_id,
            "private_key": settings.private_key,
        },
    )
    repository = scf.call("POST", "/integration/repositories", {"path": repo})
    for role in ("reviewer", "adversary"):
        reviewer = "local-cli:codex" if local_cli() else REVIEWER_MODEL
        wanted = {"model_or_tier": reviewer, "effort": "medium"}
        scf.call("PUT", f"/ao/role-config/{role}", wanted)
    cap = {"name": "install test", "scope": "workspace", "period": "monthly"}
    cap |= {"amount": MAX_USD, "currency": "USD", "hard_cap": True}
    scf.call("POST", "/observability/analytics/budgets", cap)
    # One admin key asks and decides, as on a one-person install.
    scf.call("PUT", "/approvals/settings", {"requester_may_decide": True})

    boards = scf.call("GET", "/integration/routes/map")
    project = next(board["board_id"] for board in boards if board["kind"] == "project")
    connection = scf.call(
        "POST",
        "/integrations/pm/connections",
        {
            "provider": "github_issues",
            "name": "install test",
            "project_id": project,
            "external_project_key": repo,
            "auth_type": "api_token",
            "api_token": pm_token,
            "dispatch": {"enabled": True, "label": RUN_LABEL},
        },
    )["id"]
    scf.call("POST", f"/integrations/pm/connections/{connection}/test")
    # SCF makes the connection's webhook secret itself and never shows it. Rotating the
    # stored value is the only way to know it.
    name = f"pm-webhook:github_issues:{repo}"
    stored = next(row["id"] for row in scf.call("GET", "/auth/secrets") if row["name"] == name)
    scf.call("POST", f"/auth/secrets/{stored}/rotate", {"secret": settings.webhook_secret})
    scf.call(
        "POST",
        "/integration/routes",
        {
            "pm_connection_id": connection,
            "priority": 1000,
            "match": {},
            "targets": [{"repository_connection_id": repository["id"], "role": "primary"}],
        },
    )
    ready = scf.call("GET", f"/repositories/{repository['id']}/readiness")
    if not ready["ready"]:
        gaps = "; ".join(f"{gap['code']}: {gap['detail']}" for gap in ready["gaps"])
        raise ScenarioError(f"the test repository is not ready for a run: {gaps}")
    return str(connection)


def _open_issue(github: Api, repo: str, tag: str) -> dict[str, Any]:
    name = re.sub(r"\W+", "_", tag).strip("_").lower()
    issue = {
        "title": f"{tag}: add a small function",  # cleanup finds it by "{tag}:"
        "body": f"Add the module `{name}.py` with one function, and a test for it in "
        f"`test_{name}.py`, both at the top of the repository. Change no other file.\n\n"
        "## Acceptance criteria\n\n"
        f"- `{name}.next_even(n: int) -> int` returns the smallest even number greater than `n`\n"
        f"- `test_{name}.py` checks it for 1, 2 and -3\n",
    }
    opened = github.call("POST", f"/repos/{repo}/issues", issue)
    labels = {"labels": [RUN_LABEL]}
    github.call("POST", f"/repos/{repo}/issues/{opened['number']}/labels", labels)
    return dict(opened)


def _deliver(scf: Api, settings: Settings, connection: str, issue: dict, sender: str) -> None:
    """The ``issues.labeled`` delivery GitHub would send, signed the same way: a test
    install has no address GitHub can reach."""
    body = json.dumps(
        {
            "action": "labeled",
            "issue": {**issue, "labels": [{"name": RUN_LABEL}]},
            "label": {"name": RUN_LABEL},
            "repository": {"full_name": settings.repo},
            "sender": {"login": sender, "type": "User"},
        }
    ).encode()
    digest = hmac.new(settings.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": str(uuid.uuid4()),
        "X-Hub-Signature-256": f"sha256={digest}",
    }
    path = f"/integrations/pm/webhooks/github_issues/{connection}"
    scf.call("POST", path, content=body, headers=headers)


def _wait[T](
    what: str,
    seconds: float,
    ask: Callable[[], T | None],
    detail: Callable[[], str],
    every: float = 10,
) -> T:
    """The first answer of ``ask`` that is not ``None``; ``detail`` says why there is none."""
    deadline = time.monotonic() + seconds
    while True:
        if (answer := ask()) is not None:
            return answer
        if time.monotonic() > deadline:
            raise ScenarioError(f"no {what} after {seconds:.0f} seconds: {detail()}")
        time.sleep(every)


def _refusals(scf: Api, connection: str) -> str:
    entries = scf.poll(f"/observability/audit?connection_id={connection}") or []
    why = [entry.get("status") for entry in entries if entry["action"] == "pm_dispatch_skipped"]
    return f"SCF refused the issue: {why}" if why else "SCF recorded no refusal"


def _approve_scenarios(scf: Api, task_id: str) -> None:
    """Approve the drafted held-out scenarios: a gate waits until each is decided."""
    path = f"/tasks/{task_id}/held-out-scenarios"
    for row in scf.call("GET", path):
        if row["state"] == "draft":
            scf.call("POST", f"{path}/{row['id']}/approve")


def _pull_request_gate(scf: Api, run_id: str, seconds: float, gates: list[str]) -> dict[str, Any]:
    """Approve each gate before the pull request; returns the one that waits on it."""
    state = "unknown"

    def ask() -> dict[str, Any] | None:
        nonlocal state
        pending = scf.poll("/approvals?status=pending") or []
        for gate in [row for row in pending if row["workflow_run_id"] == run_id]:
            if gate["gate_type"] == "pr":
                return dict(gate)
            if gate["gate_type"] not in EARLY_GATES:
                raise ScenarioError(f"the run waits at a {gate['gate_type']} gate")
            _approve_scenarios(scf, gate["task_id"])
            scf.call("POST", f"/approvals/{gate['id']}/decision", {"decision": "approve"})
            gates.append(gate["gate_type"])
        run = scf.poll(f"/workflow/runs/{run_id}")
        state = run["current_state"] if run else state
        if state in ENDED:
            steps = run["context"].get("transitions") or [{}]
            raise ScenarioError(f"the run ended as {state}: {steps[-1].get('payload')}")
        return None

    return _wait("pull request gate", seconds, ask, lambda: f"the run is in {state}")


def _check_github(
    github: Api, repo: str, tag: str, issue: int, run_id: str, attempt_id: str
) -> dict[str, Any]:
    """The pull request and the one comment SCF must have left on GitHub."""
    default = github.call("GET", f"/repos/{repo}")["default_branch"]
    pulls = _pulls(github, repo, tag, issue)
    if len(pulls) != 1:
        raise ScenarioError(f"expected one open pull request, found {len(pulls)}")
    pull = github.call("GET", f"/repos/{repo}/pulls/{pulls[0]['number']}")
    wrong = []
    if pull["base"]["ref"] != default:
        wrong.append(f"it targets {pull['base']['ref']}, not {default}")
    if not pull["head"]["ref"].endswith(f"run-{uuid.UUID(attempt_id).hex[:12]}"):
        wrong.append(f"its branch {pull['head']['ref']} is not the run's")
    if pull["changed_files"] < 1:
        wrong.append("it changes no file")
    if not re.search(rf"#{issue}\b", f"{pull['title']}\n{pull['body']}"):
        wrong.append("it does not name the issue")
    if wrong:
        raise ScenarioError("the pull request is wrong: " + "; ".join(wrong))

    marker = f"<!-- scf:run:{run_id} -->"

    def comments() -> list[dict[str, Any]] | None:
        found = github.poll(f"/repos/{repo}/issues/{issue}/comments?per_page=100") or []
        return [comment for comment in found if marker in comment["body"]] or None

    # The comment follows the gate.
    written = _wait("comment on the issue", 180, comments, lambda: "none names the run")
    if len(written) != 1 or pull["html_url"] not in written[0]["body"]:
        raise ScenarioError(
            f"{len(written)} comments name the run, or one without its pull request"
        )
    return {
        "pull_request": pull["number"],
        "changed_files": pull["changed_files"],
        "branch": pull["head"]["ref"],
        "commit": pull["head"]["sha"],
        "comment": written[0]["id"],
    }


def issue_to_pull_request(
    base_url: str,
    admin_token: str,
    settings: Settings,
    tag: str,
    artifacts: Artifacts,
    *,
    verify: Any = True,
    sandbox_kind: str = "container",
    wait_seconds: float = 20 * 60,
    scf_transport: httpx.BaseTransport | None = None,
    github_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Run the scenario; what it saw goes to ``evidence.json``, also when it fails.

    ``verify`` is httpx's: a TLS context for an install with its own root certificate.
    The caller removes what this leaves on GitHub: :func:`cleanup` with the same ``tag``.
    """
    scf = Api(base_url, admin_token, verify=verify, transport=scf_transport)
    token = github_token(settings, transport=github_transport)
    github = Api(GITHUB, token, transport=github_transport)
    artifacts.known |= {"admin token": admin_token, "installation token": token}
    gates: list[str] = []
    seen: dict[str, Any] = {"tag": tag, "gates_approved": gates}
    try:
        connection = _connect(scf, settings, token)
        issue = _open_issue(github, settings.repo, tag)
        seen["issue"] = issue["number"]
        _deliver(scf, settings, connection, issue, _sender(github, settings.repo))

        def started() -> str | None:
            runs = scf.poll(f"/workflow/runs?repository={settings.repo}") or {"items": []}
            return next((r["id"] for r in runs["items"] if f"{tag}:" in r["title"]), None)

        run_id = _wait("run for the issue", 180, started, lambda: _refusals(scf, connection))
        seen["workflow_run"] = run_id
        _pull_request_gate(scf, run_id, wait_seconds, gates)

        def at_review() -> bool | None:
            run = scf.poll(f"/workflow/runs/{run_id}")
            return True if run and run["current_state"] == "awaiting_review" else None

        _wait("awaiting_review state", 60, at_review, lambda: "its gate is open already")
        pending = scf.call("GET", "/approvals?status=pending")
        waiting = [gate for gate in pending if gate["workflow_run_id"] == run_id]
        if [gate["gate_type"] for gate in waiting] != ["pr"]:
            raise ScenarioError(f"{len(waiting)} gates wait on the run, not one pull request gate")
        seen |= {"state": "awaiting_review", "approval": waiting[0]["id"]}
        attempt_id = scf.call("GET", f"/workflow/runs/{run_id}/evidence")["agent_run_id"]
        seen |= _check_github(github, settings.repo, tag, issue["number"], run_id, attempt_id)
        attempt = scf.call("GET", f"/agent/runs/{attempt_id}")
        seen["sandbox_kind"] = attempt["artifacts"].get("sandbox_kind")
        if seen["sandbox_kind"] != sandbox_kind:
            raise ScenarioError(f"the run used a {seen['sandbox_kind']} sandbox")
        seen["result"] = "passed"
        return seen
    except Exception as exc:
        seen["result"] = f"failed: {exc}"
        raise
    finally:
        _record(scf, seen, artifacts)


def _record(scf: Api, seen: dict[str, Any], artifacts: Artifacts) -> None:
    """What the run cost and did; a failure here must not hide the scenario's own."""
    for name, path in (
        ("cost", "/cost/summary?group_by=model"),
        ("marks", f"/workflow/runs/{seen.get('workflow_run')}/evidence"),
    ):
        try:
            seen[name] = scf.poll(path) if name == "cost" or "workflow_run" in seen else None
        except ScenarioError as exc:
            seen[name] = str(exc)
    if isinstance(seen["marks"], dict) and (attempt := seen["marks"].get("agent_run_id")):
        for name, path in (
            ("attempt.json", f"/agent/runs/{attempt}"),
            ("trace.json", f"/observability/runs/{attempt}/trace"),
        ):
            try:
                found = scf.poll(path)
            except ScenarioError as exc:
                found = {"unreadable": str(exc)}
            artifacts.write(name, found or {})
    artifacts.write("evidence.json", seen)


# --------------------------------------------------------------------------- #
# Cleanup                                                                     #
# --------------------------------------------------------------------------- #
def _pulls(github: Api, repo: str, tag: str, issue: int | None) -> list[dict[str, Any]]:
    """Open pull requests of this test: by title, which SCF may cut short, or by branch."""
    found = github.call("GET", f"/repos/{repo}/pulls?state=open&per_page=100")
    return [p for p in found if f"{tag}:" in p["title"] or _is_run_branch(p["head"]["ref"], issue)]


def _is_run_branch(branch: str, issue: int | None) -> bool:
    """``scf/<issue key>/run-<id>``; the key ends with the issue's number."""
    return re.fullmatch(rf"scf/(?:.*-)?{issue}/run-[0-9a-f]{{12}}", branch) is not None


def cleanup(settings: Settings, tag: str, **client: Any) -> list[str]:
    """Close the test's pull request and issue and delete its branch; safe to repeat.

    shortcut: reads the newest 100 issues, pull requests and SCF branches; page when a
    test repository has more open at once.
    """
    if len(tag) < 8:
        raise ScenarioError(f"tag {tag!r} is too short to name one test")
    github, repo = Api(GITHUB, github_token(settings, **client), **client), settings.repo
    done: list[str] = []
    listed = github.call("GET", f"/repos/{repo}/issues?state=all&per_page=100")
    issues = [
        row for row in listed if row["title"].startswith(f"{tag}:") and "pull_request" not in row
    ]
    numbers: list[int | None] = [row["number"] for row in issues]
    for number in numbers or [None]:
        for pull in _pulls(github, repo, tag, number):
            github.call("PATCH", f"/repos/{repo}/pulls/{pull['number']}", {"state": "closed"})
            done.append(f"closed pull request #{pull['number']}")
        refs = github.call("GET", f"/repos/{repo}/git/matching-refs/heads/scf/?per_page=100")
        for branch in (ref["ref"].removeprefix("refs/heads/") for ref in refs):
            if number is not None and _is_run_branch(branch, number):
                github.call("DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
                done.append(f"deleted branch {branch}")
    for row in issues:
        if row["state"] == "open":
            closed = {"state": "closed", "state_reason": "not_planned"}
            github.call("PATCH", f"/repos/{repo}/issues/{row['number']}", closed)
            done.append(f"closed issue #{row['number']}")
    return done


def sandbox(install: str, folder: Path) -> Iterator[tuple[Settings, str, Artifacts]]:
    """The body of the install tests' first fixture. It ends last, once the install is
    gone and can open nothing more, and then cleans the test repository up."""
    settings = load_settings()
    # The workflow names the tag, so that its last step can clean up after a killed test.
    tag = getenv("SCF_E2E_TAG") or f"scf-e2e-{install}-{uuid.uuid4().hex[:8]}"
    try:
        yield settings, tag, Artifacts(folder, known_secrets(settings))
    finally:
        for line in cleanup(settings, tag):
            print(line)


def main(argv: list[str]) -> int:
    command = argv[0] if len(argv) == 1 else ""
    if command == "check":
        for problem in (found := problems()):
            print(f"::error::{problem}" if getenv("GITHUB_ACTIONS") else problem)
        if not found:
            spends = "claude and codex allowance" if local_cli() else f"up to USD {MAX_USD}"
            print(f"all settings present; one install may spend {spends}")
        return 1 if found else 0
    if command == "cleanup" and (tag := getenv("SCF_E2E_TAG")):
        settings = load_settings()
        for line in cleanup(settings, tag) or ["nothing left to clean up"]:
            print(line)  # numbers and branch names only
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
