"""``scf-cli github create-app --repo owner/name``: a GitHub App by manifest (#602).

GitHub's app-manifest flow, for one developer setting SCF up on their own repository:

1. a page on a loopback port posts the App's manifest to github.com, where the person
   confirms it;
2. GitHub redirects back to that port with a code, which is exchanged for the App's id,
   private key and webhook secret. Both secrets go to ``deploy/secrets/``, mode 600;
3. GitHub's install page opens; when the App is on the repository, its ids and key are
   stored in the SCF workspace's vault.

Run it on the host, from the checkout: the browser must reach the loopback port. The
redirect is accepted only with the random ``state`` the page sent. No secret is printed.
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import parse_qs, urlsplit

import httpx

from scf_api.cli_remote import DEFAULT_TOKEN_ENV, EXIT_CONFIG, EXIT_HTTP, EXIT_OK, RemoteError
from scf_contracts.env import getenv
from scf_integrations.github_auth import (
    API_VERSION,
    DEFAULT_BASE_URL,
    WORKSPACE_SECRET_NAME,
    build_app_jwt,
)

GROUP = "github"
CREATE_APP = "create-app"
#: shortcut: github.com only, take the hosts as arguments when GitHub Enterprise is asked for.
GITHUB = "https://github.com"
OUT_DIR = Path("deploy/secrets")
KEY_FILE = "github-app.pem"
HOOK_FILE = "github-webhook-secret"
#: How long the person has for each of the two steps in the browser.
WAIT_S = 900.0
_POLL_S = 3.0
_BY_HAND = "docs/self-hosting/security.md#github-app-credentials-per-workspace"


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    github = sub.add_parser(GROUP, help="GitHub setup commands")
    gsub = github.add_subparsers(dest="command", required=True)
    create = gsub.add_parser(
        CREATE_APP, help="create a GitHub App in the browser and store it in the workspace"
    )
    create.add_argument("--repo", required=True, help="owner/name, the repository to install it on")
    create.add_argument("--org", action="store_true", help="the owner is an organization")
    create.add_argument("--url", default=None, help="server base URL (default: $SCF_URL)")
    create.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="name of the environment variable holding an administrator's API key",
    )


def manifest(owner: str, redirect_url: str) -> dict[str, Any]:
    """The App SCF needs: private, no webhook until one is set, and only what SCF asks for.

    ``default_permissions`` is the sum of the permissions SCF's code narrows its tokens to.
    SCF writes to issues with the issue connection's own token, never as the App.
    """
    return {
        # App names are unique across GitHub, at most 34 characters.
        "name": f"scf-{owner}"[:27] + f"-{secrets.token_hex(3)}",
        "url": "https://github.com/QuintinBotes/swarm-code-factory",
        "redirect_url": redirect_url,
        "public": False,
        # GitHub requires an address here; a local stack cannot receive deliveries.
        "hook_attributes": {"url": "https://example.com/github/webhooks", "active": False},
        "default_permissions": {
            "contents": "write",
            "pull_requests": "write",
            "checks": "read",
            "issues": "read",
            "actions": "write",
            "deployments": "write",
            "metadata": "read",
        },
        "default_events": [
            "push",
            "pull_request",
            "pull_request_review",
            "check_run",
            "check_suite",
        ],
    }


class _Server(ThreadingHTTPServer):
    """The loopback page: ``/`` posts the manifest to GitHub, ``/callback`` takes the code."""

    daemon_threads = True

    def __init__(self, owner: str, *, org: bool) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.state = secrets.token_urlsafe(32)
        self.codes: queue.Queue[str] = queue.Queue()
        settings = f"/organizations/{owner}/settings" if org else "/settings"
        body = json.dumps(manifest(owner, f"http://{self.host}/callback"))
        self.form = (
            f'<form method="post" action="{GITHUB}{settings}/apps/new?state={self.state}">'
            f'<input type="hidden" name="manifest" value="{html.escape(body)}">'
            "<button>Create the GitHub App</button></form>"
            "<script>document.forms[0].submit()</script>"
        )


class _Handler(BaseHTTPRequestHandler):
    timeout = 10  # seconds a connection may stay silent

    def do_GET(self) -> None:
        server = cast(_Server, self.server)
        url = urlsplit(self.path)
        # A page elsewhere that points its own name at 127.0.0.1 must not read the state.
        if self.headers.get("Host") != server.host:
            self._page(403, "This address is not served here.")
        elif url.path == "/":
            self._page(200, server.form)
        elif url.path == "/callback":
            query = parse_qs(url.query)
            state, code = (query.get(name, [""])[0] for name in ("state", "code"))
            if not hmac.compare_digest(state.encode(), server.state.encode()):
                self._page(400, "This redirect does not belong to this command.")
            elif not re.fullmatch(r"[A-Za-z0-9_-]+", code):
                self._page(400, "GitHub sent no code.")
            else:
                server.codes.put(code)
                self._page(200, "The GitHub App is created. Go on in the terminal.")
        else:
            self._page(404, "Not found.")

    def _page(self, status: int, body: str) -> None:
        data = f'<!doctype html><meta charset="utf-8"><title>SCF</title>{body}'.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: the request line carries the code and the state."""


def _send(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    try:
        return client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        # Only the kind of error and the host: an httpx message can quote a header or a URL.
        host = urlsplit(url).hostname
        raise RemoteError(f"cannot reach {host}: {type(exc).__name__}", EXIT_HTTP) from None


def _write_private(path: Path, value: str) -> None:
    """Create ``path`` with mode 600; a file already there is never replaced."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(value)
    except OSError as exc:
        raise RemoteError(f"cannot write {path}: {exc.strerror}", EXIT_CONFIG) from None


def _confirm_in_browser(args: argparse.Namespace, browse: Callable[[str], Any], err: TextIO) -> str:
    """The manifest code GitHub redirects back with once the person confirms the App."""
    with _Server(args.repo.split("/")[0], org=args.org) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            page = f"http://{server.host}/"
            err.write(f"Confirm the GitHub App in your browser. If it did not open: {page}\n")
            browse(page)
            return server.codes.get(timeout=WAIT_S)
        except queue.Empty:
            raise RemoteError("no GitHub App: nobody confirmed it in time", EXIT_HTTP) from None
        finally:
            server.shutdown()


def _wait_for_installation(
    client: httpx.Client, repo: str, app_id: str, key: str, sleep: Callable[[float], None]
) -> str:
    """The id of the App's installation on ``repo``, once GitHub reports one."""
    for _ in range(int(WAIT_S / _POLL_S)):
        try:
            app_jwt = build_app_jwt(app_id, key)
        except Exception:  # a key that does not parse: never quoted
            raise RemoteError("GitHub's key for the App is not usable", EXIT_HTTP) from None
        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        resp = _send(
            client, "GET", f"{DEFAULT_BASE_URL}/repos/{repo}/installation", headers=headers
        )
        if resp.status_code == 200:
            return str(resp.json()["id"])
        if resp.status_code != 404 and resp.status_code < 500:
            raise RemoteError(f"GitHub answered {resp.status_code}", EXIT_HTTP)
        sleep(_POLL_S)
    raise RemoteError(f"the App was not installed on {repo} in time", EXIT_HTTP)


def _create(
    args: argparse.Namespace,
    env: Mapping[str, str],
    err: TextIO,
    client: httpx.Client,
    browse: Callable[[str], Any],
    sleep: Callable[[float], None],
) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", args.repo):
        raise RemoteError("--repo must be owner/name", EXIT_CONFIG)
    base = (args.url or getenv("SCF_URL", environ=env) or "").rstrip("/")
    if not base:
        raise RemoteError("no server: set SCF_URL or pass --url", EXIT_CONFIG)
    token = getenv(args.token_env, "", env)
    if not token:
        raise RemoteError(f"no token: set the {args.token_env} environment variable", EXIT_CONFIG)
    auth = {"Authorization": f"Bearer {token}"}
    if not OUT_DIR.is_dir():
        raise RemoteError(f"no {OUT_DIR} here: run this from the checkout", EXIT_CONFIG)
    key_file, hook_file = OUT_DIR / KEY_FILE, OUT_DIR / HOOK_FILE
    for path in (key_file, hook_file):
        if path.exists():
            raise RemoteError(f"{path} exists: move it away first", EXIT_CONFIG)

    # Everything that can refuse does so before the App exists.
    resp = _send(client, "GET", f"{base}/auth/secrets", headers=auth)
    if resp.status_code != 200:
        raise RemoteError(f"/auth/secrets returned {resp.status_code}", EXIT_HTTP)
    if any(stored["name"] == WORKSPACE_SECRET_NAME for stored in resp.json()):
        raise RemoteError(
            "the workspace has a GitHub App: clear it first with "
            "DELETE /integration/github/app-credentials",
            EXIT_CONFIG,
        )

    code = _confirm_in_browser(args, browse, err)
    resp = _send(client, "POST", f"{DEFAULT_BASE_URL}/app-manifests/{code}/conversions")
    if resp.status_code != 201:
        raise RemoteError(f"GitHub refused the App's code ({resp.status_code})", EXIT_HTTP)
    app = resp.json()
    app_id, slug, key = str(app["id"]), str(app["slug"]), str(app["pem"])
    try:
        _write_private(key_file, key)
        if app.get("webhook_secret"):
            _write_private(hook_file, app["webhook_secret"])
        install = f"{GITHUB}/apps/{slug}/installations/new"
        err.write(f"Install it on {args.repo}. If the page did not open: {install}\n")
        browse(install)
        installation = _wait_for_installation(client, args.repo, app_id, key, sleep)
        resp = _send(
            client,
            "PUT",
            f"{base}/integration/github/app-credentials",
            headers=auth,
            json={"app_id": app_id, "installation_id": installation, "private_key": key},
        )
        if resp.status_code != 200:
            raise RemoteError(f"the server answered {resp.status_code}", EXIT_HTTP)
    except RemoteError as exc:
        raise RemoteError(
            f"{exc}. The App {slug} (id {app_id}) exists; its key belongs in {key_file}. "
            f"Finish by hand: {_BY_HAND}",
            exc.code,
        ) from None
    return (
        f"GitHub App {slug} is stored in the workspace.\n"
        f"  app id           {app_id}\n"
        f"  installation id  {installation}  ({args.repo})\n"
        f"  private key      {key_file}\n"
    )


def create_app(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    transport: httpx.BaseTransport | None = None,
    browse: Callable[[str], Any] = webbrowser.open,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    err = err or sys.stderr
    try:
        with httpx.Client(transport=transport, timeout=15.0) as client:
            report = _create(args, os.environ if env is None else env, err, client, browse, sleep)
    except RemoteError as exc:
        err.write(f"scf-cli github {CREATE_APP}: {exc}\n")
        return exc.code
    (out or sys.stdout).write(report)
    return EXIT_OK


__all__ = ["CREATE_APP", "GROUP", "add_parsers", "create_app", "manifest"]
