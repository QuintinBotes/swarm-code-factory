"""``scf-cli github create-app`` against a fake GitHub and a fake browser (#602)."""

from __future__ import annotations

import ast
import html
import io
import json
import re
import stat
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from scf_api import cli, cli_github
from scf_api.routers.integration import GitHubAppCredentialsIn

TOKEN = "admin-token"
HOOK_SECRET = "hook-secret-value"
CODE = "manifest-code"
KEY = Path("deploy/secrets/github-app.pem")
HOOK = Path("deploy/secrets/github-webhook-secret")


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


class Fake:
    """GitHub's API, the SCF server and the person's browser."""

    def __init__(self, pem: str) -> None:
        self.pem = pem
        self.secrets: list[dict[str, Any]] = []
        self.put_status = 200
        self.break_at = ""
        self.conversion_status = 201
        self.installed_after = 1  # polls answered 404 first
        self.code = CODE
        self.org = False
        self.calls: list[str] = []
        self.stored: GitHubAppCredentialsIn | None = None
        self.state = ""
        self.manifest: dict[str, Any] = {}
        self.refused: dict[str, int] = {}
        self.opened: list[str] = []
        self.bound: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url}")
        if url.host == "scf.test":
            assert request.headers["Authorization"] == f"Bearer {TOKEN}"
            if request.method == "GET":
                return httpx.Response(200, json=self.secrets)
            assert url.path == "/api/integration/github/app-credentials"
            if self.break_at == "server unreachable":
                raise httpx.ConnectError(f"refused, sent {request.content!r}")
            self.stored = GitHubAppCredentialsIn.model_validate_json(request.content)
            return httpx.Response(self.put_status, content=request.content)
        assert url.host == "api.github.com"
        # The SCF token never goes to GitHub.
        assert TOKEN not in request.headers.get("Authorization", "")
        if url.path.endswith("/conversions"):
            assert url.path == f"/app-manifests/{CODE}/conversions"
            app = {"id": 42, "slug": "scf-me-1", "pem": self.pem, "webhook_secret": HOOK_SECRET}
            return httpx.Response(self.conversion_status, json=app)
        assert url.path == "/repos/me/thing/installation"
        if self.break_at == "github unreachable":
            raise httpx.ConnectError(f"refused, sent {dict(request.headers)}")
        public = serialization.load_pem_private_key(self.pem.encode(), None).public_key()
        bearer = request.headers["Authorization"].removeprefix("Bearer ")
        assert jwt.decode(bearer, public, algorithms=["RS256"])["iss"] == "42"
        if self.installed_after:
            self.installed_after -= 1
            return httpx.Response(404)
        return httpx.Response(200, json={"id": 77})

    def browse(self, url: str) -> None:
        self.opened.append(url)
        parts = urlsplit(url)
        if parts.hostname != "127.0.0.1":
            return
        self.bound.append(parts.hostname)
        page = httpx.get(url).text
        action = re.search(r'action="([^"]+)"', page)
        value = re.search(r'name="manifest" value="([^"]+)"', page)
        assert action and value
        self.action = html.unescape(action[1])
        self.state = parse_qs(urlsplit(self.action).query)["state"][0]
        self.manifest = json.loads(html.unescape(value[1]))
        back = self.manifest["redirect_url"]
        for name, params, headers in (
            ("wrong state", {"code": "evil", "state": "guess"}, {}),
            ("no state", {"code": "evil"}, {}),
            ("another host", {"code": "evil", "state": self.state}, {"Host": "evil.test"}),
            ("a path as code", {"code": "../user", "state": self.state}, {}),
        ):
            self.refused[name] = httpx.get(back, params=params, headers=headers).status_code
        # The page itself, with its state, is not served to another host name either.
        self.refused["page"] = httpx.get(url, headers={"Host": "evil.test"}).status_code
        blocked = {"key file": KEY, "webhook secret file": HOOK}.get(self.break_at)
        if blocked:  # the file appears while the person is in the browser
            blocked.write_text("mine")
        assert httpx.get(back, params={"code": self.code, "state": self.state}).status_code == 200


@pytest.fixture
def fake(pem: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    (tmp_path / "deploy" / "secrets").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return Fake(pem)


def _run(fake: Fake, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    args = cli.build_parser().parse_args(
        ["github", "create-app", "--repo", "me/thing", "--url", "https://scf.test/api", *argv]
    )
    out, err = io.StringIO(), io.StringIO()
    code = cli_github.create_app(
        args,
        env={"SCF_TOKEN": TOKEN} if env is None else env,
        out=out,
        err=err,
        transport=httpx.MockTransport(fake.handle),
        browse=fake.browse,
        sleep=lambda _s: None,
    )
    return code, out.getvalue(), err.getvalue()


def test_the_app_is_created_installed_and_stored(
    fake: Fake, pem: str, capfd: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(fake)
    assert code == 0, err
    # Both secrets are on disk, for the owner only.
    assert KEY.read_text() == pem
    assert HOOK.read_text() == HOOK_SECRET
    assert {stat.S_IMODE(p.stat().st_mode) for p in (KEY, HOOK)} == {0o600}
    # The workspace has the App.
    assert fake.stored is not None
    assert (fake.stored.app_id, fake.stored.installation_id) == ("42", "77")
    assert fake.stored.private_key.get_secret_value() == pem
    # The ids are printed, and where the key is; no secret, code or state is.
    assert "42" in out and "77" in out and str(KEY) in out
    captured = capfd.readouterr()
    everything = out + err + captured.out + captured.err
    for secret in (pem, pem.splitlines()[1], HOOK_SECRET, TOKEN, CODE, fake.state):
        assert secret not in everything
    assert fake.opened[1] == "https://github.com/apps/scf-me-1/installations/new"


def test_only_githubs_redirect_to_this_command_is_accepted(fake: Fake) -> None:
    assert _run(fake)[0] == 0
    assert fake.refused == {
        "wrong state": 400,
        "no state": 400,
        "another host": 403,
        "a path as code": 400,
        "page": 403,
    }
    assert fake.bound == ["127.0.0.1"]
    assert len(fake.state) >= 32


def test_the_loopback_server_listens_on_127_0_0_1_alone() -> None:
    with cli_github._Server("me", org=False) as server:
        assert server.server_address[0] == "127.0.0.1"


def test_the_state_is_random_for_every_run() -> None:
    states = set()
    for _ in range(3):
        with cli_github._Server("me", org=False) as server:
            states.add(server.state)
    assert len(states) == 3


def test_the_manifest_asks_for_what_scf_needs_and_no_webhook(fake: Fake) -> None:
    assert _run(fake)[0] == 0
    assert fake.action.startswith("https://github.com/settings/apps/new?state=")
    assert fake.manifest["hook_attributes"]["active"] is False
    assert fake.manifest["public"] is False
    assert fake.manifest["redirect_url"].startswith("http://127.0.0.1:")


LEVELS = ("read", "write", "admin")


def _permissions_scf_asks_for() -> dict[str, str]:
    """The highest level of each permission in the code that narrows an App's token.

    Such a permission set is written as a dict of literal levels, and nothing else is.
    """
    root = Path(__file__).resolve().parents[3]
    asked: dict[str, str] = {}
    for package in ("apps/api/scf_api", "apps/worker/scf_worker", "packages"):
        for path in sorted((root / package).rglob("*.py")):
            if {"tests", "node_modules", ".venv"} & set(path.relative_to(root).parts):
                continue
            if path == Path(cli_github.__file__).resolve():
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Dict) or not node.keys:
                    continue
                levels = [v.value if isinstance(v, ast.Constant) else None for v in node.values]
                if not set(levels) <= set(LEVELS):
                    continue
                for name, level in ast.literal_eval(node).items():
                    asked[name] = max(asked.get(name, ""), level, key=["", *LEVELS].index)
    return asked


def test_the_manifest_asks_for_exactly_the_permissions_scf_uses() -> None:
    manifest = cli_github.manifest("me", "http://127.0.0.1:1/callback")
    assert manifest["default_permissions"] == _permissions_scf_asks_for()


def test_an_organizations_app_is_created_under_the_organization(fake: Fake) -> None:
    assert _run(fake, "--org")[0] == 0
    assert fake.action.startswith("https://github.com/organizations/me/settings/apps/new?")


def test_the_app_name_fits_githubs_limit() -> None:
    assert len(cli_github.manifest("o" * 39, "http://127.0.0.1:1/callback")["name"]) <= 34


@pytest.mark.parametrize("path", [KEY, HOOK])
def test_an_existing_secret_is_never_replaced(fake: Fake, path: Path) -> None:
    path.write_text("mine")
    code, _, err = _run(fake)
    assert code != 0 and str(path) in err
    assert path.read_text() == "mine"
    assert fake.calls == fake.opened == []


def test_a_workspace_that_has_an_app_keeps_it(fake: Fake) -> None:
    fake.secrets = [{"name": "github-app"}]
    code, _, err = _run(fake)
    assert code != 0 and "has a GitHub App" in err
    assert fake.opened == [] and fake.stored is None


@pytest.mark.parametrize(
    ("argv", "env", "why"),
    [
        (["--repo", "not-a-repo"], {"SCF_TOKEN": TOKEN}, "owner/name"),
        ([], {}, "SCF_TOKEN"),
        (["--url", ""], {"SCF_TOKEN": TOKEN}, "no server"),
    ],
)
def test_bad_input_stops_before_an_app_exists(
    fake: Fake, argv: list[str], env: dict[str, str], why: str
) -> None:
    code, _, err = _run(fake, *argv, env=env)
    assert code != 0 and why in err
    assert fake.opened == []


def test_outside_a_checkout_it_stops(fake: Fake) -> None:
    KEY.parent.rmdir()
    code, _, err = _run(fake)
    assert code != 0 and "run this from the checkout" in err
    assert fake.opened == []


def test_a_code_github_refuses_writes_nothing(fake: Fake) -> None:
    fake.conversion_status = 404
    code, _, err = _run(fake)
    assert code != 0 and "404" in err
    assert not KEY.exists()


def test_a_failure_after_the_app_exists_says_where_its_key_is(fake: Fake, pem: str) -> None:
    fake.put_status = 500
    code, out, err = _run(fake)
    assert code != 0 and out == ""
    assert "scf-me-1 (id 42) exists" in err and str(KEY) in err
    assert KEY.read_text() == pem  # kept, so it can be stored by hand
    assert pem.splitlines()[1] not in err


UNPARSABLE = "-----BEGIN RSA PRIVATE KEY-----\nbm90IGEga2V5\n-----END RSA PRIVATE KEY-----\n"


@pytest.mark.parametrize(
    "broken",
    [
        "key file",
        "webhook secret file",
        "unparsable key",
        "github unreachable",
        "server unreachable",
        "server refuses",
    ],
)
def test_no_failure_prints_the_key_or_the_webhook_secret(
    fake: Fake, pem: str, broken: str, capfd: pytest.CaptureFixture[str]
) -> None:
    fake.break_at = broken
    if broken == "unparsable key":
        fake.pem = UNPARSABLE
    if broken == "server refuses":
        fake.put_status = 422  # its body echoes the request, key included
    code, out, err = _run(fake)
    assert code != 0 and "scf-me-1 (id 42) exists" in err
    captured = capfd.readouterr()
    everything = out + err + captured.out + captured.err
    for secret in (*pem.split("\n")[1:3], "bm90IGEga2V5", HOOK_SECRET, TOKEN, CODE, fake.state):
        assert secret not in everything


def test_an_app_nobody_installs_times_out(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_github, "WAIT_S", 9.0)
    fake.installed_after = 10_000
    code, _, err = _run(fake)
    assert code != 0 and "not installed on me/thing in time" in err
    assert fake.stored is None


def test_an_app_nobody_confirms_times_out(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_github, "WAIT_S", 0.05)
    monkeypatch.setattr(fake, "browse", fake.opened.append)
    code, _, err = _run(fake)
    assert code != 0 and "nobody confirmed it" in err
    # The server has stopped.
    with pytest.raises(httpx.ConnectError):
        httpx.get(fake.opened[0])
