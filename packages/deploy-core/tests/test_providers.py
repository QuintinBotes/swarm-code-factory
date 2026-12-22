"""Deploy provider behaviour — github/webhook map status; null records."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from scf_deploy.errors import ProviderError
from scf_deploy.providers import (
    GitHubActionsProvider,
    GitHubDeploymentsProvider,
    NullDeployProvider,
    WebhookCommandProvider,
)
from scf_deploy.schemas import (
    DeployHandle,
    DeployProviderConfig,
    DeployRequest,
    DeployStatus,
    masked_provider_config,
)


def _req(**kw: Any) -> DeployRequest:
    base = {
        "deployment_id": uuid.uuid4(),
        "repo_id": "github.com/org/api",
        "environment": "staging",
        "commit_sha": "abc123",
        "config": {},
    }
    base.update(kw)
    return DeployRequest(**base)


def test_null_records_trigger_and_returns_handle() -> None:
    provider = NullDeployProvider()
    handle = provider.trigger(_req())
    assert handle.provider == "null"
    assert len(provider.triggered) == 1


def test_null_scripted_status_sequence() -> None:
    provider = NullDeployProvider(
        statuses=[
            DeployStatus(state="in_progress", finished=False),
            DeployStatus(state="success", finished=True),
        ]
    )
    handle = provider.trigger(_req())
    assert provider.get_status(handle).state == "in_progress"
    assert provider.get_status(handle).state == "success"
    assert provider.get_status(handle).state == "success"  # sticks on last


class _FakeGHClient:
    def __init__(self) -> None:
        self.dispatched: list[dict[str, Any]] = []
        self.created: list[dict[str, Any]] = []

    def dispatch_workflow(self, repo_id, *, workflow_file, ref, inputs):
        self.dispatched.append(
            {"repo_id": repo_id, "workflow_file": workflow_file, "ref": ref, "inputs": inputs}
        )
        return {"id": "run-1", "html_url": "https://gh/run/1"}

    def create_deployment(self, repo_id, *, ref, environment, payload):
        self.created.append({"repo_id": repo_id, "ref": ref, "environment": environment})
        return {"id": "dep-9", "url": "https://gh/dep/9"}

    def get_deployment_status(self, repo_id, external_id):
        assert (repo_id, external_id) == ("github.com/org/api", "dep-9")
        return {"state": "success", "description": "ok"}

    def get_workflow_run(self, repo_id, external_id):
        assert (repo_id, external_id) == ("github.com/org/api", "run-1")
        return self.run


@pytest.mark.parametrize(
    ("run", "state", "finished"),
    [
        ({"status": "queued", "conclusion": None}, "in_progress", False),
        ({"status": "completed", "conclusion": "success"}, "success", True),
        ({"status": "completed", "conclusion": "cancelled"}, "failure", True),
    ],
)
def test_github_actions_dispatches_once_and_maps_status(
    run: dict[str, Any], state: str, finished: bool
) -> None:
    client = _FakeGHClient()
    client.run = run
    provider = GitHubActionsProvider(client)
    handle = provider.trigger(_req(config={"workflow_file": "deploy.yml"}))
    [dispatched] = client.dispatched
    assert dispatched["ref"] is None  # a commit is not a ref GitHub dispatches
    assert dispatched["inputs"] == {"environment": "staging", "commit_sha": "abc123"}
    assert handle.external_id == "run-1"
    status = provider.get_status(handle)
    assert (status.state, status.finished) == (state, finished)


def test_github_actions_without_a_run_id_is_an_error() -> None:
    client = _FakeGHClient()
    client.dispatch_workflow = lambda *a, **k: {"id": None}
    with pytest.raises(ProviderError, match="which run"):
        GitHubActionsProvider(client).trigger(_req())


def test_github_deployments_creates_and_supports_rollback() -> None:
    client = _FakeGHClient()
    provider = GitHubDeploymentsProvider(client)
    handle = provider.trigger(_req(config={"environment": "production"}))
    assert client.created[0]["environment"] == "production"
    assert handle.external_id == "dep-9"
    assert provider.get_status(handle).state == "success"
    assert provider.supports_native_rollback() is True


class _FakeWebhook:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url, *, method, headers, json):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return {"id": "a/b", "url": url}

    def get(self, url, *, headers):
        self.calls.append({"url": url, "headers": headers})
        return {"state": "failure", "description": "no disk"}


def test_webhook_posts_with_secret_header_and_reads_the_status_url() -> None:
    client = _FakeWebhook()
    config = {
        "url": "https://hooks/deploy",
        "status_url": "https://hooks/deploys/{id}",
        "secret_header": "X-Sig",
    }
    provider = WebhookCommandProvider(client, config=config, secret="s3cr3t")
    handle = provider.trigger(_req(config=config))
    assert provider.get_status(handle) == DeployStatus(
        state="failure", detail="no disk", finished=True
    )
    assert client.calls[1] == {
        "url": "https://hooks/deploys/a%2Fb",
        "headers": {"X-Sig": "s3cr3t"},
    }
    assert client.calls[0]["headers"] == {"X-Sig": "s3cr3t"}


def test_webhook_sends_the_secret_under_the_new_header_and_the_one_before_the_rename() -> None:
    client = _FakeWebhook()
    config = {"url": "https://hooks/deploy", "status_url": "https://hooks/deploys/{id}"}
    provider = WebhookCommandProvider(client, config=config, secret="s3cr3t")
    provider.get_status(provider.trigger(_req(config=config)))
    both = {"X-Scf-Signature": "s3cr3t", "X-Forge-Signature": "s3cr3t"}
    assert [call["headers"] for call in client.calls] == [both, both]


@pytest.mark.parametrize(
    ("config", "restores"),
    [({}, False), ({"can_restore": "yes"}, False), ({"can_restore": True}, True)],
)
def test_webhook_restores_only_when_its_config_says_so(
    config: dict[str, Any], restores: bool
) -> None:
    provider = WebhookCommandProvider(_FakeWebhook(), config=config)
    assert provider.supports_native_rollback() is restores


def test_a_provider_config_holds_no_secret() -> None:
    with pytest.raises(ValueError, match="secret_name"):
        DeployProviderConfig.model_validate({"provider": "webhook", "secret": "s3cr3t"})


@pytest.mark.parametrize(
    "header",
    ["Authorization", "Cookie", "X-Auth-Token", "X-Client-Secret", "x-api-key", "X-Password"],
)
def test_a_credential_is_named_not_put_in_the_headers(header: str) -> None:
    with pytest.raises(ValueError, match="secret_name"):
        DeployProviderConfig.model_validate({"headers": {"X-Team": "web", header: "v"}})

    stored = {"provider": "webhook", "secret": "v", "headers": {header: "v", "X-Team": "web"}}
    assert masked_provider_config(stored) == {
        "provider": "webhook",
        "secret": "***",
        "headers": {header: "***", "X-Team": "web"},
    }
    assert stored["secret"] == "v"


def test_headers_map_names_to_values() -> None:
    DeployProviderConfig.model_validate({"headers": {"X-Team": "web"}})
    with pytest.raises(ValueError, match="headers"):
        DeployProviderConfig.model_validate({"headers": [["X-Team", "web"]]})


def test_webhook_requires_url() -> None:
    provider = WebhookCommandProvider(_FakeWebhook(), config={})
    with pytest.raises(ProviderError):
        provider.trigger(_req(config={}))


def test_github_actions_error_normalized() -> None:
    class _Boom:
        def dispatch_workflow(self, *a, **k):
            raise RuntimeError("boom")

        def create_deployment(self, *a, **k):  # pragma: no cover
            raise RuntimeError("boom")

        def get_deployment_status(self, *a, **k):  # pragma: no cover
            return {}

    with pytest.raises(ProviderError):
        GitHubActionsProvider(_Boom()).trigger(_req())


def test_handle_roundtrip() -> None:
    h = DeployHandle(provider="null", external_id="x")
    assert h.url is None
