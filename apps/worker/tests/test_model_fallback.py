"""Which fallback a role gets, and when it gets none (#944)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

import scf_worker.model_fallback as model_fallback
from scf_agent.providers import ModelClientConfig, ModelProviderBusy, ResilientModelClient
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent
from scf_worker.model_fallback import REVIEWER, fallback_model, model_used, with_fallback

REQUEST = ModelRequest(model="")


class Provider:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def complete(self, request: ModelRequest) -> ModelResponse:
        if self.error is not None:
            raise self.error
        return ModelResponse(content="ok")

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        raise NotImplementedError


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[ModelClientConfig]:
    configs: list[ModelClientConfig] = []

    def build(config: ModelClientConfig, **_: object) -> Provider:
        configs.append(config)
        return Provider()

    monkeypatch.setattr(model_fallback, "build_model_client", build)
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-a")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-b")
    monkeypatch.setenv("SCF_MODEL_FALLBACKS", "builder=gpt-6.1-sol, reviewer = claude-opus-5-5")
    return configs


def _reviewer(builders: list[str | None]) -> ResilientModelClient:
    busy = Provider(ModelProviderBusy("busy", retry_after=9999))
    client = ResilientModelClient(busy, provider="openai", model="gpt-6-astra")
    with_fallback(client, REVIEWER, provider="openai", model="gpt-6-astra", independent_of=builders)
    return client


def test_each_role_names_its_own_fallback(built: list[ModelClientConfig]) -> None:
    assert fallback_model("builder") == "gpt-6.1-sol"
    assert fallback_model("reviewer") == "claude-opus-5-5"
    assert fallback_model("adversary") is None


def test_a_reviewer_falls_back_to_a_model_independent_of_the_builder(
    built: list[ModelClientConfig],
) -> None:
    client = _reviewer(["gpt-6.1-sol"])
    client.complete(REQUEST)
    assert model_used(client, "gpt-6-astra") == "claude-opus-5-5"
    [config] = built
    assert (config.provider, config.api_key) == ("anthropic", "test-key-a")


@pytest.mark.parametrize(
    "builders", [["claude-haiku-5-5"], ["gpt-6.1-sol", "claude-haiku-5-5"], [None]]
)
def test_a_reviewer_never_falls_back_to_the_builders_family(
    built: list[ModelClientConfig], builders: list[str | None]
) -> None:
    client = _reviewer(builders)
    with pytest.raises(ModelProviderBusy):
        client.complete(REQUEST)
    assert built == [] and model_used(client, "gpt-6-astra") == "gpt-6-astra"


def test_a_fallback_without_a_key_is_not_used(
    built: list[ModelClientConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    client = Provider()
    assert with_fallback(client, "builder", provider="anthropic", model="claude-opus-5-5") is client
