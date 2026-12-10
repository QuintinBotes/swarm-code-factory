"""The deploy provider and health check an environment's configuration names (#612).

The API and the worker both resolve them here. Only development may deploy with the
``null`` provider or without a health check; anywhere else the deployment is refused.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from scf_api.auth.service import get_auth_service
from scf_api.auth.vault import SecretNotFoundError
from scf_api.db import get_session_factory
from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.services.pull_request_status import workspace_github_client
from scf_api.settings import get_settings
from scf_deploy.errors import (
    HealthCheckDeferredError,
    HealthCheckNotConfiguredError,
    ProviderError,
    ProviderNotConfiguredError,
)
from scf_deploy.health import (
    CommandHealthChecker,
    HealthChecker,
    HttpHealthChecker,
    NullHealthChecker,
)
from scf_deploy.providers import (
    DeployProvider,
    GitHubActionsProvider,
    GitHubDeploymentsProvider,
    NullDeployProvider,
    WebhookCommandProvider,
)
from scf_deploy.schemas import HealthCheckResult, HealthCheckSpec
from scf_integrations.github import GitHubClient

#: Runs a health check's command within a number of seconds and returns its exit code.
CommandRunner = Callable[[str, int], int]

#: A pipeline can send only a secret stored for it, never another of the workspace's.
SECRET_PREFIX = "deploy_"

_WEBHOOK_TIMEOUT_S = 30.0


def provider_resolver(workspace_id: uuid.UUID) -> Callable[[dict], DeployProvider]:
    """Resolves ``provider_config`` with clients built from the workspace's credentials."""

    def resolve(config: dict) -> DeployProvider:
        name = config.get("provider", "null")
        if name == "github_actions":
            return GitHubActionsProvider(_WorkspaceGitHub(workspace_id, {"actions": "write"}))
        if name == "github_deployments":
            return GitHubDeploymentsProvider(
                _WorkspaceGitHub(workspace_id, {"deployments": "write"})
            )
        if name == "webhook":
            if missing := [key for key in ("url", "status_url") if not config.get(key)]:
                raise ProviderNotConfiguredError(f"the webhook needs {' and '.join(missing)}")
            return WebhookCommandProvider(
                _Webhook(), config=config, secret=_secret(workspace_id, config.get("secret_name"))
            )
        if name == "null" and _development():
            return NullDeployProvider()
        raise ProviderNotConfiguredError(
            f"{name!r} cannot deploy; choose github_actions, github_deployments or webhook"
        )

    return resolve


def health_resolver(run_command: CommandRunner | None = None) -> Callable[[dict], HealthChecker]:
    """Resolves ``health_check``. Without ``run_command`` a command is left to the worker."""

    def resolve(config: dict) -> HealthChecker:
        spec = HealthCheckSpec.model_validate(config or {})
        if spec.kind == "http":
            return HttpHealthChecker(
                lambda url: _send("GET", url, timeout=spec.timeout_s).status_code, wait=time.sleep
            )
        if spec.kind == "command":
            if run_command is None:
                return _LeftToTheWorker()
            return CommandHealthChecker(
                lambda command: run_command(command, spec.timeout_s), wait=time.sleep
            )
        if _development():
            return NullHealthChecker()
        raise HealthCheckNotConfiguredError("the environment needs an http or command check")

    return resolve


def _development() -> bool:
    return get_settings().environment == "development"


def _secret(workspace_id: uuid.UUID, name: str | None) -> str | None:
    if not name:
        return None
    if not name.startswith(SECRET_PREFIX):
        raise ProviderNotConfiguredError(f"'secret_name' must start with {SECRET_PREFIX!r}")
    vault = get_auth_service().vault
    try:
        stored = next(s for s in vault.list_secrets(workspace_id) if s.name == name)
        return vault.get_secret(workspace_id, stored.id)
    except (StopIteration, SecretNotFoundError):  # or expired
        raise ProviderNotConfiguredError(f"the vault holds no usable secret {name!r}") from None


def _send(method: str, url: str, *, timeout: float, **kwargs: Any) -> httpx.Response:
    """One request that may not reach a private address the operator has not allowed."""
    settings = get_settings()
    transport = SsrfPinnedTransport(
        allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
    )
    with httpx.Client(transport=transport, timeout=timeout) as client:
        return client.request(method, url, **kwargs)


class _Webhook:
    def post(
        self, url: str, *, method: str, headers: dict[str, str], json: dict[str, Any]
    ) -> dict[str, Any]:
        return self._answer(method, url, headers=headers, json=json)

    def get(self, url: str, *, headers: dict[str, str]) -> dict[str, Any]:
        return self._answer("GET", url, headers=headers)

    def _answer(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        resp = _send(method, url, timeout=_WEBHOOK_TIMEOUT_S, **kwargs)
        if not resp.is_success:  # every reader is shown the reason, so it carries no URL
            raise ProviderError(f"it answered {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:  # an empty or text answer says nothing
            return {}
        return body if isinstance(body, dict) else {}


class _WorkspaceGitHub:
    """GitHub as the workspace's own App, with a token minted for each call (#186)."""

    def __init__(self, workspace_id: uuid.UUID, permissions: Mapping[str, str]) -> None:
        self._workspace_id = workspace_id
        self._permissions = dict(permissions)

    def _client(self, repo_id: str) -> GitHubClient:
        with get_session_factory()() as session:
            client = workspace_github_client(
                session,
                self._workspace_id,
                GitHubClient.owner_repo(repo_id),
                permissions=self._permissions,
            )
        if client is None:
            raise ProviderNotConfiguredError("the workspace has no GitHub App for this repository")
        return client

    def create_deployment(self, repo_id: str, **kwargs: Any) -> dict[str, Any]:
        with self._client(repo_id) as client:
            return client.create_deployment(repo_id, **kwargs)

    def get_deployment_status(self, repo_id: str, external_id: str) -> dict[str, Any]:
        with self._client(repo_id) as client:
            return client.get_deployment_status(repo_id, external_id)

    def dispatch_workflow(self, repo_id: str, **kwargs: Any) -> dict[str, Any]:
        with self._client(repo_id) as client:
            return client.dispatch_workflow(repo_id, **kwargs)

    def get_workflow_run(self, repo_id: str, external_id: str) -> dict[str, Any]:
        with self._client(repo_id) as client:
            return client.get_workflow_run(repo_id, external_id)


class _LeftToTheWorker:
    """A command check in the API, which has no sandbox to run it in."""

    def check(self, spec: HealthCheckSpec, *, deployment_id: uuid.UUID) -> HealthCheckResult:
        raise HealthCheckDeferredError("the worker runs command health checks")


__all__ = ["CommandRunner", "health_resolver", "provider_resolver"]
