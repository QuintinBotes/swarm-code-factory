"""Code that turns a failure into a result lets the run's time limit through (#900)."""

from __future__ import annotations

from typing import Any

import pytest
from _provider_fakes import FakeAnthropicSDK, FakeOpenAISDK
from celery.exceptions import SoftTimeLimitExceeded

from scf_agent.providers import AnthropicModelClient, OpenAIModelClient
from scf_agent.providers.local_cli.backends import run_cli
from scf_agent.providers.router import classify_tier
from scf_agent.tools import Tool, ToolRegistry
from scf_contracts import ModelRequest


def _wrapped() -> Exception:
    """A client error raised while the time limit was handled, as an SDK's retry loop does."""
    try:
        raise SoftTimeLimitExceeded()
    except SoftTimeLimitExceeded as exc:
        try:
            raise ConnectionError("request failed") from exc
        except ConnectionError as wrapped:
            return wrapped


def _out_of_time(*_: Any, **__: Any) -> Any:
    raise SoftTimeLimitExceeded()


def test_a_tool_that_runs_out_of_time_stops_the_run() -> None:
    registry = ToolRegistry()
    registry.register(Tool(name="slow", handler=_out_of_time))
    with pytest.raises(SoftTimeLimitExceeded):
        registry.dispatch("slow", {})


def test_a_tool_that_fails_still_gives_a_result() -> None:
    registry = ToolRegistry()
    registry.register(Tool(name="bad", handler=lambda _: 1 / 0))
    assert registry.dispatch("bad", {}).ok is False


@pytest.mark.parametrize("error", [SoftTimeLimitExceeded(), _wrapped()])
def test_a_model_call_that_runs_out_of_time_stops_the_run(error: Exception) -> None:
    anthropic = AnthropicModelClient(
        model="claude-opus-4-8", api_key="k", client=FakeAnthropicSDK(error=error)
    )
    openai = OpenAIModelClient(model="gpt-4o", api_key="k", client=FakeOpenAISDK(error=error))
    for client, model in ((anthropic, "claude-opus-4-8"), (openai, "gpt-4o")):
        with pytest.raises(SoftTimeLimitExceeded):
            client.complete(ModelRequest(model=model))
        with pytest.raises(SoftTimeLimitExceeded):
            list(client.stream(ModelRequest(model=model)))


def test_a_cli_that_runs_out_of_time_stops_the_run() -> None:
    with pytest.raises(SoftTimeLimitExceeded):
        run_cli(["true"], timeout_s=1, runner=_out_of_time)


def test_a_tier_classifier_that_runs_out_of_time_stops_the_run() -> None:
    class _Client:
        complete = staticmethod(_out_of_time)

    with pytest.raises(SoftTimeLimitExceeded):
        classify_tier(_Client(), candidates=["junior", "senior"], fallback="junior")  # type: ignore[arg-type]
