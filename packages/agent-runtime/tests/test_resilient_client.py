"""A busy provider is waited out, then a fallback model takes over (#944)."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from scf_agent.interrupts import SoftTimeLimitExceeded
from scf_agent.providers import (
    AnthropicModelClient,
    ModelClientError,
    ModelCreditExhausted,
    ModelProviderBusy,
    OpenAIModelClient,
    ResilientModelClient,
    UsageAccumulator,
    cost_usd,
)
from scf_agent.providers.resilient import MAX_WAIT_S
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, TokenUsage

REQUEST = ModelRequest(model="claude-opus-5-5")
OK = ModelResponse(content="ok", stop_reason="end_turn")


class Provider:
    """Raises or returns each of ``turns`` in order, then repeats the last."""

    def __init__(self, *turns: Exception | ModelResponse) -> None:
        self.turns = list(turns)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        turn = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(turn, Exception):
            raise turn
        return turn

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        raise NotImplementedError


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _client(
    inner: Provider, clock: Clock, seconds_left: float | None = None
) -> tuple[ResilientModelClient, list[dict[str, Any]]]:
    client = ResilientModelClient(
        inner,
        provider="anthropic",
        model="claude-opus-5-5",
        seconds_left=seconds_left,
        sleep=clock.sleep,
        clock=lambda: clock.now,
    )
    events: list[dict[str, Any]] = []
    client.on_event = events.append
    return client, events


def test_a_rate_limit_is_waited_out_for_as_long_as_the_provider_asks() -> None:
    clock = Clock()
    client, events = _client(Provider(ModelProviderBusy("429", retry_after=42), OK), clock)

    assert client.complete(REQUEST) is OK
    assert clock.slept == [42]
    assert [(e["kind"], e["wait_seconds"]) for e in events] == [("model_retry", 42)]


def test_an_outage_is_retried_with_growing_waits_and_then_fails() -> None:
    clock = Clock()
    client, _ = _client(Provider(ModelProviderBusy("503")), clock)

    with pytest.raises(ModelProviderBusy):
        client.complete(REQUEST)
    assert len(clock.slept) > 5 and clock.slept[5] > clock.slept[0]
    assert sum(clock.slept) <= MAX_WAIT_S


def test_no_wait_runs_past_the_runs_time_limit() -> None:
    clock = Clock()
    provider = Provider(ModelProviderBusy("429", retry_after=100), OK)
    client, _ = _client(provider, clock, seconds_left=90)

    with pytest.raises(ModelProviderBusy):
        client.complete(REQUEST)
    assert clock.slept == [] and len(provider.requests) == 1


def test_the_time_limit_ends_a_wait() -> None:
    def expire(_: float) -> None:
        raise SoftTimeLimitExceeded

    client = ResilientModelClient(
        Provider(ModelProviderBusy("503")), provider="anthropic", model="m", sleep=expire
    )
    client.set_fallback(Provider(OK), provider="openai", model="gpt-6.1-sol")
    with pytest.raises(SoftTimeLimitExceeded):
        client.complete(REQUEST)


def test_a_fallback_takes_over_for_the_rest_of_the_run() -> None:
    clock, spare = Clock(), Provider(OK)
    first = Provider(ModelProviderBusy("overloaded", retry_after=600))
    client, events = _client(first, clock)
    client.set_fallback(spare, provider="openai", model="gpt-6.1-sol")

    client.complete(REQUEST)
    client.complete(REQUEST)

    assert len(first.requests) == 1 and clock.slept == []
    # The model pinned for the first provider is not asked of the second.
    assert [r.model for r in spare.requests] == ["", ""]
    assert (client.provider, client.model) == ("openai", "gpt-6.1-sol")
    [event] = events
    assert (event["kind"], event["from"], event["to"], event["reason"]) == (
        "model_fallback",
        "claude-opus-5-5",
        "gpt-6.1-sol",
        "overloaded",
    )


def test_a_spent_account_falls_back_at_once_and_fails_without_a_fallback() -> None:
    clock = Clock()
    client, _ = _client(Provider(ModelCreditExhausted("no credit")), clock)
    with pytest.raises(ModelCreditExhausted):
        client.complete(REQUEST)

    client, _ = _client(Provider(ModelCreditExhausted("no credit")), clock)
    client.set_fallback(Provider(OK), provider="openai", model="gpt-6.1-sol")
    assert client.complete(REQUEST) is OK
    assert clock.slept == []


def test_a_local_cli_that_reports_a_failed_turn_falls_back() -> None:
    failed = ModelResponse(stop_reason="provider_unavailable")
    client, _ = _client(Provider(failed), Clock())
    assert client.complete(REQUEST) is failed
    client.set_fallback(Provider(OK), provider="openai", model="gpt-6.1-sol")
    assert client.complete(REQUEST) is OK


def test_a_refused_request_is_not_retried() -> None:
    clock, provider = Clock(), Provider(ModelClientError("400"))
    client, _ = _client(provider, clock)
    client.set_fallback(Provider(OK), provider="openai", model="gpt-6.1-sol")
    with pytest.raises(ModelClientError):
        client.complete(REQUEST)
    assert len(provider.requests) == 1 and clock.slept == []


class APIConnectionError(Exception):
    """Named as both SDKs name it; its timeout is a subclass."""


def _sdk_error(status: int | None = None, body: Any = None, retry: str | None = None) -> Exception:
    exc = Exception("provider said no")
    exc.status_code = status  # type: ignore[attr-defined]
    exc.body = body  # type: ignore[attr-defined]
    exc.response = SimpleNamespace(headers={"retry-after": retry} if retry else {})  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize(
    ("error", "busy", "retry_after"),
    [
        (_sdk_error(429, retry="17"), True, 17.0),
        (_sdk_error(429, retry="Wed, 21 Oct 2015 07:28:00 GMT"), True, 0.0),
        (_sdk_error(429, retry="soon"), True, None),
        (_sdk_error(529), True, None),
        (_sdk_error(200, {"error": {"type": "overloaded_error"}}), True, None),
        (_sdk_error(None, {"type": "server_error"}), True, None),
        (APIConnectionError("reset"), True, None),
        (_sdk_error(400), False, None),
        (_sdk_error(401), False, None),
    ],
)
def test_both_adapters_say_when_a_provider_is_only_busy(
    error: Exception, busy: bool, retry_after: float | None
) -> None:
    def fail(**_: Any) -> Any:
        raise error

    sdk = SimpleNamespace(
        messages=SimpleNamespace(stream=fail),
        chat=SimpleNamespace(completions=SimpleNamespace(stream=fail)),
    )
    for client in (
        AnthropicModelClient(model="claude-opus-5-5", api_key="k", client=sdk),
        OpenAIModelClient(model="gpt-6.1-sol", api_key="k", client=sdk),
    ):
        with pytest.raises(ModelClientError) as raised:
            client.complete(REQUEST)
        assert isinstance(raised.value, ModelProviderBusy) is busy
        assert getattr(raised.value, "retry_after", None) == retry_after


def test_a_run_of_two_models_is_priced_by_each() -> None:
    usage, total = TokenUsage(input_tokens=1000, output_tokens=100), UsageAccumulator()
    total.add(usage, model="claude-opus-5-5")
    total.add(usage, model="claude-haiku-5-5")

    cost = total.to_artifact("claude-haiku-5-5")["cost_usd"]
    assert cost == pytest.approx(
        cost_usd("claude-opus-5-5", usage) + cost_usd("claude-haiku-5-5", usage)
    )
    assert cost != pytest.approx(2 * cost_usd("claude-haiku-5-5", usage))
