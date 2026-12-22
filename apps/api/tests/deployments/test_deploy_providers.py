"""Which provider and health check a pipeline's configuration resolves to (#612)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import MEMBER_ID, WS_ID, FakeGitHub, FakePolicy, pipeline_body
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.service import AuthService
from scf_api.observability.audit import AuditLog
from scf_api.schemas.deployments import EnvironmentUpsert
from scf_api.services import deploy_providers
from scf_api.services.deploy_providers import health_resolver, provider_resolver
from scf_api.services.deployment_service import DeploymentService
from scf_api.settings import get_settings
from scf_contracts.deployment import DeploymentRequest, DeploymentState
from scf_contracts.dtos import DeployRules
from scf_contracts.enums import APIKeyKind
from scf_db.models import RepositoryConnection
from scf_deploy.errors import (
    HealthCheckDeferredError,
    HealthCheckNotConfiguredError,
    ProviderError,
    ProviderNotConfiguredError,
)
from scf_deploy.freeze import FakeClock
from scf_deploy.health import CommandHealthChecker, HttpHealthChecker, NullHealthChecker
from scf_deploy.providers import (
    GitHubActionsProvider,
    GitHubDeploymentsProvider,
    NullDeployProvider,
    WebhookCommandProvider,
)
from scf_deploy.schemas import DeployRequest, HealthCheckSpec
from scf_deploy.states import HealthStatus

WEBHOOK = {
    "provider": "webhook",
    "url": "https://deploy.test/deploys",
    "status_url": "https://deploy.test/deploys/{id}",
}


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Sets ``SCF_ENVIRONMENT``."""

    def set_to(name: str) -> None:
        monkeypatch.setenv("SCF_ENVIRONMENT", name)
        get_settings.cache_clear()

    yield set_to
    get_settings.cache_clear()


@pytest.fixture
def auth(monkeypatch: pytest.MonkeyPatch) -> AuthService:
    service = AuthService(secret_key=b"p" * 32)
    monkeypatch.setattr(deploy_providers, "get_auth_service", lambda: service)
    return service


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every outbound request, answered without a network; the address check is replaced."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path == "/text":
            return httpx.Response(200, text="ok")
        if request.url.path == "/down":
            return httpx.Response(503)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "d-1"})
        return httpx.Response(200, json={"state": "success"})

    monkeypatch.setattr(
        deploy_providers, "SsrfPinnedTransport", lambda **kw: httpx.MockTransport(answer)
    )
    return sent


def _request(config: dict[str, Any]) -> DeployRequest:
    return DeployRequest(
        deployment_id=uuid.uuid4(),
        repo_id="github.com/org/api",
        environment="production",
        commit_sha="abc123",
        config=config,
    )


# ------------------------------------------------------------------ resolution
@pytest.mark.parametrize(
    ("config", "kind"),
    [
        ({"provider": "github_actions"}, GitHubActionsProvider),
        ({"provider": "github_deployments"}, GitHubDeploymentsProvider),
        (WEBHOOK, WebhookCommandProvider),
    ],
)
@pytest.mark.parametrize("name", ["development", "staging"])
def test_each_provider_resolves_to_its_own(
    config: dict[str, Any], kind: type, name: str, environment: Any
) -> None:
    environment(name)
    assert type(provider_resolver(WS_ID)(config)) is kind


@pytest.mark.parametrize("config", [{}, {"provider": "null"}])
def test_only_development_deploys_with_the_null_provider(
    config: dict[str, Any], environment: Any
) -> None:
    environment("development")
    assert type(provider_resolver(WS_ID)(config)) is NullDeployProvider
    environment("staging")
    with pytest.raises(ProviderNotConfiguredError, match="deploy_provider_not_configured"):
        provider_resolver(WS_ID)(config)


@pytest.mark.parametrize(
    "config",
    [
        {"provider": "jenkins"},
        {**WEBHOOK, "url": ""},
        {**WEBHOOK, "status_url": None},
        {**WEBHOOK, "secret_name": "deploy_missing"},
        {**WEBHOOK, "secret_name": "github_app"},
    ],
)
def test_a_provider_that_cannot_work_is_refused_even_in_development(
    config: dict[str, Any], auth: AuthService
) -> None:
    with pytest.raises(ProviderNotConfiguredError):
        provider_resolver(WS_ID)(config)


def test_each_health_check_resolves_to_its_own(environment: Any) -> None:
    environment("staging")
    resolve = health_resolver(lambda command, timeout_s: 0)
    assert type(resolve({"kind": "http", "url": "https://app.test"})) is HttpHealthChecker
    assert type(resolve({"kind": "command", "command": "true"})) is CommandHealthChecker
    with pytest.raises(HealthCheckNotConfiguredError):
        resolve({"kind": "none"})
    environment("development")
    assert type(resolve({})) is NullHealthChecker


# ----------------------------------------------------------------- the clients
def test_the_webhook_is_sent_the_workspaces_secret_and_polled(
    auth: AuthService, requests: list[httpx.Request]
) -> None:
    auth.vault.put_secret(
        workspace_id=WS_ID,
        name="deploy_hook",
        secret="s3cr3t",
        kind=APIKeyKind.INTEGRATION_TOKEN,
    )
    config = {**WEBHOOK, "secret_name": "deploy_hook", "secret_header": "X-Sig"}
    provider = provider_resolver(WS_ID)(config)

    status = provider.get_status(provider.trigger(_request(config)))

    assert (status.state, status.finished) == ("success", True)
    assert [(r.method, str(r.url), r.headers["X-Sig"]) for r in requests] == [
        ("POST", "https://deploy.test/deploys", "s3cr3t"),
        ("GET", "https://deploy.test/deploys/d-1", "s3cr3t"),
    ]
    assert json.loads(requests[0].content)["commit_sha"] == "abc123"
    with pytest.raises(ProviderNotConfiguredError):  # another workspace has no such secret
        provider_resolver(uuid.uuid4())(config)


@pytest.mark.parametrize("path", ["down", "text"])
def test_a_webhook_that_refuses_fails_and_one_that_answers_text_goes_on(
    path: str, requests: list[httpx.Request]
) -> None:
    config = {**WEBHOOK, "url": f"https://deploy.test/{path}", "method": "PUT"}
    provider = provider_resolver(WS_ID)(config)
    if path == "down":
        with pytest.raises(ProviderError, match="503") as refused:
            provider.trigger(_request(config))
        assert "deploy.test" not in str(refused.value)  # every reader is shown it
    else:
        request = _request(config)
        handle = provider.trigger(request)
        assert (handle.external_id, handle.url) == (str(request.deployment_id), None)


def test_a_webhook_on_a_private_address_is_not_called() -> None:
    config = {**WEBHOOK, "url": "http://169.254.169.254/deploys"}
    with pytest.raises(ProviderError):
        provider_resolver(WS_ID)(config).trigger(_request(config))


@pytest.mark.parametrize(
    ("config", "permissions"),
    [
        ({"provider": "github_actions"}, {"actions": "write"}),
        ({"provider": "github_deployments"}, {"deployments": "write"}),
    ],
)
def test_github_gets_a_token_of_the_workspace_for_one_repository_and_permission(
    config: dict[str, Any], permissions: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []

    def no_app(session: Any, workspace_id: uuid.UUID, repo: str, **kw: Any) -> None:
        asked.append((workspace_id, repo, kw))

    monkeypatch.setattr(deploy_providers, "workspace_github_client", no_app)
    with pytest.raises(ProviderError, match="deploy_provider_not_configured"):
        provider_resolver(WS_ID)(config).trigger(_request(config))
    assert asked == [(WS_ID, "org/api", {"permissions": permissions})]


def test_the_http_check_reads_the_status(requests: list[httpx.Request]) -> None:
    for path, status in (("up", HealthStatus.PASSING), ("down", HealthStatus.FAILING)):
        config = {"kind": "http", "url": f"https://app.test/{path}", "retries": 1}
        check = health_resolver()(config).check(
            HealthCheckSpec.model_validate(config), deployment_id=uuid.uuid4()
        )
        assert check.status is status


def test_a_command_check_is_left_to_the_worker() -> None:
    spec = HealthCheckSpec(kind="command", command="true")
    with pytest.raises(HealthCheckDeferredError):
        health_resolver()(spec.model_dump()).check(spec, deployment_id=uuid.uuid4())


# ----------------------------------------------------------------- the service
@pytest.mark.parametrize(
    ("config", "reason"),
    [
        ({}, "deploy_provider_not_configured"),
        (
            {"provider_config": WEBHOOK, "health_check": {"kind": "none"}},
            "health_check_not_configured",
        ),
    ],
)
def test_outside_development_the_service_refuses_what_is_not_configured(
    config: dict[str, Any],
    reason: str,
    environment: Any,
    session_factory: sessionmaker[Session],
    project_id: uuid.UUID,
    clock: FakeClock,
    policy_rules: DeployRules,
) -> None:
    environment("staging")
    with session_factory() as s:
        s.add(RepositoryConnection(workspace_id=WS_ID, repo_id="1", name="org/api"))
        s.commit()
    service = DeploymentService(
        session_factory=session_factory,
        audit=AuditLog(),
        policy_reader=FakePolicy(policy_rules),
        ci_reader=FakeGitHub("success"),
        clock=clock,
    )
    body = pipeline_body()
    service.upsert_pipeline(
        ws=WS_ID,
        project_id=project_id,
        repo_id=body["repo_id"],
        enabled=True,
        version=1,
        environments=[EnvironmentUpsert.model_validate({**body["environments"][0], **config})],
        actor="user:test",
    )

    dep = service.request_deployment(
        ws=WS_ID,
        project_id=project_id,
        request=DeploymentRequest(environment="dev", commit_sha="abc123"),
        initiated_by=f"user:{MEMBER_ID}",
    )

    assert dep.state == DeploymentState.GATE_REJECTED
    assert reason in (dep.failure_reason or "")
