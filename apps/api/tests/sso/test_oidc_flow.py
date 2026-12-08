"""End-to-end OIDC authorization-code flow through the ASGI app (fully offline).

Mirrors ``test_saml_flow.py``: a locally-generated RSA keypair backs a fake IdP
that serves an OpenID-discovery document + JWKS over an injected
``httpx.MockTransport`` and signs real RS256 ID tokens, so the suite controls
every validated field with no live network. Covers the happy path
(login → callback JIT-provisions + sets the session cookie) and the rejection
matrix (tampered signature, expired, wrong audience, nonce/state mismatch) plus
groups → role mapping.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from conftest import OTHER_WS_ID, WS_ID, Keypair, install_config
from jwt import algorithms
from sqlalchemy import select

from scf_api.auth.service import get_auth_service
from scf_api.routers.oidc import CALLBACK_ERROR_CODES, get_oidc_client, get_oidc_state_store
from scf_api.settings import get_settings
from scf_api.sso.config_service import SsoConfigService
from scf_api.sso.errors import DomainConflictError
from scf_api.sso.oidc import InMemoryOidcStateStore, OidcClient
from scf_contracts.sso import OidcIdpConfig
from scf_db.models import ExternalIdentity, OidcConfiguration, User

CLIENT_ID = "forge-oidc-client"
CLIENT_SECRET = "s3cr3t-oidc-value"
CLIENT_SECRET_REF = "vault://oidc/acme/client_secret"
PUBLIC_URL = "http://localhost:8000"


class FakeOidcIdp:
    """A locally-signed OpenID Provider served over an httpx MockTransport."""

    def __init__(self, keypair: Keypair, *, kid: str = "oidc-test-key-1") -> None:
        self.keypair = keypair
        self.kid = kid
        self.issuer = "https://idp.oidc.example"
        self.discovery_url = f"{self.issuer}/.well-known/openid-configuration"
        self.authorization_endpoint = f"{self.issuer}/authorize"
        self.token_endpoint = f"{self.issuer}/token"
        self.jwks_uri = f"{self.issuer}/jwks"
        self.next_id_token: str | None = None

    def jwks(self) -> dict:
        jwk = json.loads(algorithms.RSAAlgorithm.to_jwk(self.keypair.key.public_key()))
        jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        return {"keys": [jwk]}

    def issue_id_token(
        self,
        *,
        nonce: str,
        sub: str = "dana-oidc-sub",
        email: str = "dana@acme.com",
        name: str = "Dana Scully",
        aud: str | None = None,
        iss: str | None = None,
        exp: int | None = None,
        iat: int | None = None,
        groups: list[str] | None = None,
        sign_with: Keypair | None = None,
        kid: str | None = None,
    ) -> str:
        now = int(time.time())
        claims: dict = {
            "iss": iss or self.issuer,
            "sub": sub,
            "aud": aud or CLIENT_ID,
            "exp": exp if exp is not None else now + 3600,
            "iat": iat if iat is not None else now,
            "nonce": nonce,
            "email": email,
            "name": name,
        }
        if groups is not None:
            claims["groups"] = groups
        keypair = sign_with or self.keypair
        return jwt.encode(
            claims, keypair.key_pem, algorithm="RS256", headers={"kid": kid or self.kid}
        )

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == self.discovery_url:
                return httpx.Response(
                    200,
                    json={
                        "issuer": self.issuer,
                        "authorization_endpoint": self.authorization_endpoint,
                        "token_endpoint": self.token_endpoint,
                        "jwks_uri": self.jwks_uri,
                    },
                )
            if url == self.jwks_uri:
                return httpx.Response(200, json=self.jwks())
            if url.startswith(self.token_endpoint):
                assert self.next_id_token is not None, "test did not stage an id_token"
                return httpx.Response(
                    200,
                    json={
                        "access_token": "opaque-access-token",
                        "token_type": "Bearer",
                        "id_token": self.next_id_token,
                    },
                )
            return httpx.Response(404, json={"error": "not_found", "url": url})  # pragma: no cover

        return httpx.MockTransport(handler)


@pytest.fixture(autouse=True)
def _isolate_oidc_caches():
    """Reset the process-wide discovery/JWKS caches between tests."""
    OidcClient.clear_caches()
    yield
    OidcClient.clear_caches()


@pytest.fixture
def idp(idp_keypair: Keypair) -> FakeOidcIdp:
    return FakeOidcIdp(idp_keypair)


def install_oidc_config(
    session_factory,
    *,
    issuer: str,
    workspace_id: uuid.UUID = WS_ID,
    enabled: bool = True,
    group_role_map: dict[str, str] | None = None,
    jit_provisioning: bool = True,
    domains: list[str] | None = None,
) -> OidcConfiguration:
    """Provision an OIDC config directly through the service layer (secret vaulted)."""
    with session_factory() as session:
        service = SsoConfigService(session, public_url=PUBLIC_URL)
        dto = OidcIdpConfig(
            issuer=issuer,
            client_id=CLIENT_ID,
            client_secret_ref=CLIENT_SECRET_REF,
            group_role_map=group_role_map or {},
        )
        config = service.put_oidc_config(
            workspace_id,
            dto,
            client_secret=CLIENT_SECRET,
            enabled=enabled,
            jit_provisioning=jit_provisioning,
            domains=domains,
        )
        session.commit()
        config_id = config.id
    with session_factory() as session:
        config = session.get(OidcConfiguration, config_id)
        session.expunge(config)
        return config


BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


def _prepare_client(
    client_factory: Callable[..., object], idp: FakeOidcIdp, *, accept: str = "application/json"
):
    """Build an unauthenticated client with the OIDC deps bound to the fake IdP.

    It asks for JSON by default, as an API client does; pass ``BROWSER_ACCEPT`` to
    see what a browser gets.
    """
    store = InMemoryOidcStateStore()
    client = client_factory(authenticated=False)
    client.headers["accept"] = accept
    client.app.dependency_overrides[get_oidc_client] = lambda: OidcClient(transport=idp.transport())
    client.app.dependency_overrides[get_oidc_state_store] = lambda: store
    return client


def _login(client, idp: FakeOidcIdp, next_path: str = "/board") -> dict[str, list[str]]:
    response = client.get(f"/auth/oidc/acme/login?next={next_path}")
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(idp.authorization_endpoint), location
    return parse_qs(urlparse(location).query)


class TestOidcLogin:
    def test_login_redirects_to_authorize_with_pkce(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        assert query["response_type"] == ["code"]
        assert query["client_id"] == [CLIENT_ID]
        assert query["code_challenge_method"] == ["S256"]
        assert "openid" in query["scope"][0].split()
        assert query["state"][0] and query["nonce"][0] and query["code_challenge"][0]
        assert query["redirect_uri"] == ["http://localhost:8000/auth/oidc/acme/callback"]

    def test_unknown_realm_404(self, client_factory, session_factory, idp):
        client = _prepare_client(client_factory, idp)
        assert client.get("/auth/oidc/nope/login").status_code == 404

    def test_disabled_config_403(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer, enabled=False)
        client = _prepare_client(client_factory, idp)
        assert client.get("/auth/oidc/acme/login").status_code == 403


class TestOidcCallback:
    def test_happy_path_jit_and_cookie(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0])

        response = client.get(
            f"/auth/oidc/acme/callback?code=auth-code-1&state={query['state'][0]}"
        )
        assert response.status_code == 302, response.text
        assert response.headers["location"] == "/board"
        assert "forge_session=" in response.headers.get("set-cookie", "")

        with session_factory() as session:
            user = session.execute(select(User).where(User.email == "dana@acme.com")).scalar_one()
            assert user.workspace_id == WS_ID
            link = session.execute(
                select(ExternalIdentity).where(ExternalIdentity.user_id == user.id)
            ).scalar_one()
            assert link.external_id == "dana-oidc-sub"
            assert link.provider.value == "oidc"

        # The minted cookie is a working SCF API credential.
        cookie = response.headers["set-cookie"].split("forge_session=")[1].split(";")[0]
        principal = get_auth_service().authenticate(cookie)
        assert principal.workspace_id == WS_ID
        # Spec L §6a: the login's key is the person, and says it came from the web.
        assert (principal.surface, principal.decides, principal.narrowed) == ("web", True, False)

    def test_second_login_links_no_duplicate(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        for _ in range(2):
            query = _login(client, idp)
            idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0])
            resp = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
            assert resp.status_code == 302
        with session_factory() as session:
            users = session.execute(select(User).where(User.email == "dana@acme.com")).all()
            assert len(users) == 1

    def test_tampered_signature_rejected(self, client_factory, session_factory, idp, wrong_keypair):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        # Signed by the wrong key but advertising the IdP's real kid → the JWKS
        # key is used and the RS256 signature check fails.
        idp.next_id_token = idp.issue_id_token(
            nonce=query["nonce"][0], sign_with=wrong_keypair, kid=idp.kid
        )
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert response.status_code == 400
        assert response.json()["detail"]["reason"] == "invalid_signature"
        with session_factory() as session:
            assert (
                session.execute(
                    select(User).where(User.email == "dana@acme.com")
                ).scalar_one_or_none()
                is None
            )

    def test_expired_token_rejected(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        past = int(time.time()) - 3600
        idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0], iat=past, exp=past + 60)
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert response.status_code == 400
        assert response.json()["detail"]["reason"] == "expired"

    def test_wrong_audience_rejected(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0], aud="some-other-client")
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert response.status_code == 400
        assert response.json()["detail"]["reason"] == "audience_mismatch"

    def test_nonce_mismatch_rejected(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(nonce="a-different-nonce")
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert response.status_code == 400
        assert response.json()["detail"]["reason"] == "nonce_mismatch"

    def test_unknown_state_rejected(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        _login(client, idp)  # establishes a real transaction, then we present a bogus state
        response = client.get("/auth/oidc/acme/callback?code=c&state=never-issued")
        assert response.status_code == 400
        assert response.json()["detail"]["reason"] == "invalid_state"

    def test_state_is_single_use(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0])
        first = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert first.status_code == 302
        replay = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert replay.status_code == 400
        assert replay.json()["detail"]["reason"] == "invalid_state"


def _sign_in_error(response) -> tuple[str, str]:
    """The sign-in address a browser was sent to, and the error code on it."""
    assert response.status_code == 303, response.text
    location = urlparse(response.headers["location"])
    (code,) = parse_qs(location.query)["error"]
    assert code in CALLBACK_ERROR_CODES
    return f"{location.scheme}://{location.netloc}{location.path}", code


class TestOidcCallbackInABrowser:
    """#476: a browser that fails sign-in lands on the web sign-in screen, not on JSON."""

    def test_an_idp_error_redirects_with_a_fixed_code_and_never_the_idps_text(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        _login(client, idp)
        response = client.get(
            "/auth/oidc/acme/callback?error=access_denied&error_description=%3Cscript%3Ex"
        )
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/", "idp_error")
        assert "access_denied" not in response.headers["location"]
        assert "script" not in response.headers["location"]

    def test_an_unknown_or_replayed_state_says_the_sign_in_expired(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        _login(client, idp)
        response = client.get("/auth/oidc/acme/callback?code=c&state=never-issued")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/", "expired")
        assert _sign_in_error(client.get("/auth/oidc/acme/callback?code=c"))[1] == "expired"

    def test_a_token_that_fails_validation_returns_to_the_page_asked_for(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp, next_path="/board%3Fview%3Dmine%26error%3Dold")
        idp.next_id_token = idp.issue_id_token(nonce="a-different-nonce")
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/board", "invalid_response")
        assert parse_qs(urlparse(response.headers["location"]).query) == {
            "view": ["mine"],
            "error": ["invalid_response"],
        }

    def test_a_missing_code_is_an_invalid_response(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp)
        response = client.get(f"/auth/oidc/acme/callback?state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/board", "invalid_response")

    def test_an_unknown_user_with_jit_off_is_not_allowed(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer, jit_provisioning=False)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(nonce=query["nonce"][0])
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/board", "not_allowed")

    def test_an_unknown_or_disabled_realm_is_unavailable(
        self, client_factory, session_factory, idp
    ):
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        response = client.get("/auth/oidc/nope/callback?code=c&state=s")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/", "unavailable")
        install_oidc_config(session_factory, issuer=idp.issuer, enabled=False)
        response = client.get("/auth/oidc/acme/callback?code=c&state=s")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/", "unavailable")

    def test_an_unreachable_idp_is_unavailable(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp)
        OidcClient.clear_caches()  # so the callback's discovery reaches the failing IdP
        client.app.dependency_overrides[get_oidc_client] = lambda: OidcClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        )
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/board", "unavailable")

    def test_an_unreachable_token_endpoint_is_an_invalid_response(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp)
        inner = idp.transport()

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == idp.token_endpoint:
                raise httpx.ConnectError("down", request=request)
            return inner.handle_request(request)

        client.app.dependency_overrides[get_oidc_client] = lambda: OidcClient(
            transport=httpx.MockTransport(handler)
        )
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/board", "invalid_response")

    @pytest.mark.parametrize(
        "next_path", ["//evil.example/x", "https://evil.example/x", "/%5Cevil"]
    )
    def test_an_off_origin_next_is_dropped(self, client_factory, session_factory, idp, next_path):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        query = _login(client, idp, next_path=next_path)
        idp.next_id_token = idp.issue_id_token(nonce="a-different-nonce")
        response = client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}")
        assert _sign_in_error(response) == (f"{PUBLIC_URL}/", "invalid_response")

    def test_the_redirect_uses_the_configured_public_origin(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp, accept=BROWSER_ACCEPT)
        settings = get_settings().model_copy(update={"public_url": "https://scf.example/api"})
        client.app.dependency_overrides[get_settings] = lambda: settings
        response = client.get(
            "/auth/oidc/acme/callback?code=c&state=never-issued",
            headers={"host": "attacker.example"},
        )
        assert _sign_in_error(response) == ("https://scf.example/", "expired")

    def test_an_api_client_asking_for_json_still_gets_400_json(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer)
        client = _prepare_client(client_factory, idp)
        _login(client, idp)
        response = client.get("/auth/oidc/acme/callback?error=access_denied")
        assert response.status_code == 400
        assert response.json()["detail"] == {
            "error": "oidc_login_failed",
            "reason": "idp_error:access_denied",
        }


class TestOidcGroupRoleMapping:
    def test_mapped_group_grants_admin_unmapped_stays_member(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(
            session_factory, issuer=idp.issuer, group_role_map={"forge-admins": "admin"}
        )
        client = _prepare_client(client_factory, idp)

        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(
            nonce=query["nonce"][0],
            sub="lead-sub",
            email="lead@acme.com",
            groups=["forge-admins"],
        )
        assert (
            client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}").status_code
            == 302
        )

        query = _login(client, idp)
        idp.next_id_token = idp.issue_id_token(
            nonce=query["nonce"][0],
            sub="dev-sub",
            email="dev@acme.com",
            groups=["random-team"],
        )
        assert (
            client.get(f"/auth/oidc/acme/callback?code=c&state={query['state'][0]}").status_code
            == 302
        )

        with session_factory() as session:
            lead = session.execute(select(User).where(User.email == "lead@acme.com")).scalar_one()
            dev = session.execute(select(User).where(User.email == "dev@acme.com")).scalar_one()
            assert lead.role.value == "admin"
            assert dev.role.value == "member"


class TestOidcDiscovery:
    """Home-realm discovery by email routes to the workspace's enabled protocol (#220)."""

    @staticmethod
    def _discover(client_factory, email: str = "dana@acme.com") -> dict:
        response = client_factory(authenticated=False).post(
            "/auth/saml/discover", json={"email": email}
        )
        assert response.status_code == 200
        return response.json()

    def test_an_oidc_workspace_is_discovered_by_email(self, client_factory, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer, domains=["Acme.com"])
        assert self._discover(client_factory) == {
            "sso": True,
            "redirect": "/auth/oidc/acme/login",
        }

    def test_a_saml_workspace_still_gets_the_saml_address(
        self, client_factory, session_factory, idp_keypair
    ):
        install_config(session_factory, idp_keypair)
        assert self._discover(client_factory) == {
            "sso": True,
            "redirect": "/auth/saml/acme/login",
        }

    def test_the_owning_workspace_signs_in_with_the_protocol_it_has_enabled(
        self, client_factory, session_factory, idp, idp_keypair
    ):
        # The domain is the workspace's (listed on its SAML settings); only OIDC is on.
        install_config(session_factory, idp_keypair, enabled=False)
        install_oidc_config(session_factory, issuer=idp.issuer)
        assert self._discover(client_factory)["redirect"] == "/auth/oidc/acme/login"
        # With both on, SAML keeps the address it had before OIDC was discoverable.
        install_config(session_factory, idp_keypair, enabled=True)
        assert self._discover(client_factory)["redirect"] == "/auth/saml/acme/login"

    def test_an_unknown_domain_or_disabled_oidc_is_not_routed(
        self, client_factory, session_factory, idp
    ):
        install_oidc_config(session_factory, issuer=idp.issuer, domains=["acme.com"], enabled=False)
        assert self._discover(client_factory) == {"sso": False, "redirect": None}
        assert self._discover(client_factory, "who@unknown.example") == {
            "sso": False,
            "redirect": None,
        }

    @staticmethod
    def _claim_without_the_check(session_factory, workspace_id, domains: list[str]) -> None:
        """A row saved before claims were checked: saving now refuses another's domain."""
        with session_factory() as session:
            config = session.execute(
                select(OidcConfiguration).where(OidcConfiguration.workspace_id == workspace_id)
            ).scalar_one()
            config.domains = domains
            session.commit()

    def test_saving_a_domain_another_workspace_claims_is_refused(self, session_factory, idp):
        install_oidc_config(session_factory, issuer=idp.issuer, domains=["acme.com"])
        with pytest.raises(DomainConflictError):
            install_oidc_config(
                session_factory, issuer=idp.issuer, domains=["acme.com"], workspace_id=OTHER_WS_ID
            )

    def test_a_domain_two_oidc_workspaces_claim_is_not_routed(
        self, client_factory, session_factory, idp
    ):
        # An ambiguous claim (left by older rows) sends nobody anywhere.
        install_oidc_config(session_factory, issuer=idp.issuer, domains=["acme.com"])
        install_oidc_config(session_factory, issuer=idp.issuer, workspace_id=OTHER_WS_ID)
        self._claim_without_the_check(session_factory, OTHER_WS_ID, ["acme.com"])
        assert self._discover(client_factory)["sso"] is False

    def test_a_saml_claim_wins_over_another_workspaces_oidc_claim(
        self, client_factory, session_factory, idp, idp_keypair
    ):
        # SAML domains are unique across the install, so that claim is the owner's.
        install_config(session_factory, idp_keypair)
        install_oidc_config(session_factory, issuer=idp.issuer, workspace_id=OTHER_WS_ID)
        self._claim_without_the_check(session_factory, OTHER_WS_ID, ["acme.com"])
        assert self._discover(client_factory)["redirect"] == "/auth/saml/acme/login"
