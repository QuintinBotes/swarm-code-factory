"""#393 criterion 1: a spent account raises ``ModelCreditExhausted``; nothing else does.

The provider SDKs are an optional extra, so each case raises an exception shaped
like the SDK's ``APIStatusError``: Anthropic's carries ``status_code`` and the
parsed ``body``, OpenAI's the documented error ``code``.
"""

from __future__ import annotations

import pytest
from _provider_fakes import FakeAnthropicSDK, FakeOpenAISDK
from test_providers_redaction import _FAKE_KEY  # the allowlisted fake key

from scf_agent.providers import (
    AnthropicModelClient,
    ModelClientError,
    ModelCreditExhausted,
    ModelProviderBusy,
    OpenAIModelClient,
)
from scf_api.observability.redaction import redact_text
from scf_contracts import ModelRequest


class _SDKError(Exception):
    def __init__(
        self, message: str, *, status_code: int, body: object = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.code = code


def _anthropic_body(kind: str, message: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": message}}


ANTHROPIC_CASES = [
    pytest.param(
        _SDKError(
            "Error code: 402",
            status_code=402,
            body=_anthropic_body("billing_error", "There is an issue with your billing."),
        ),
        ModelCreditExhausted,
        id="billing_error",
    ),
    pytest.param(
        _SDKError(
            "Error code: 400",
            status_code=400,
            body=_anthropic_body(
                "invalid_request_error",
                "Your credit balance is too low to access the Anthropic API.",
            ),
        ),
        ModelCreditExhausted,
        id="credit_balance_too_low",
    ),
    pytest.param(
        _SDKError(
            "Error code: 429",
            status_code=429,
            body=_anthropic_body("rate_limit_error", "Number of request tokens has exceeded."),
        ),
        ModelProviderBusy,
        id="rate_limit",
    ),
    pytest.param(
        _SDKError(
            "Error code: 400",
            status_code=400,
            body=_anthropic_body("invalid_request_error", "max_tokens: too large"),
        ),
        ModelClientError,
        id="other_invalid_request",
    ),
    pytest.param(RuntimeError("connection reset"), ModelClientError, id="unmapped"),
]

OPENAI_CASES = [
    pytest.param(
        _SDKError("Error code: 429", status_code=429, code="insufficient_quota"),
        ModelCreditExhausted,
        id="insufficient_quota",
    ),
    pytest.param(
        _SDKError("Error code: 429", status_code=429, code="rate_limit_exceeded"),
        ModelProviderBusy,
        id="rate_limit",
    ),
    pytest.param(RuntimeError("connection reset"), ModelClientError, id="unmapped"),
]


@pytest.mark.parametrize(("error", "raised"), ANTHROPIC_CASES)
def test_anthropic_maps_credit_errors(error: Exception, raised: type[Exception]) -> None:
    client = AnthropicModelClient(
        model="claude-opus-4-8", api_key="k", client=FakeAnthropicSDK(error=error)
    )
    with pytest.raises(ModelClientError) as excinfo:
        client.complete(ModelRequest(model="claude-opus-4-8"))
    assert type(excinfo.value) is raised


@pytest.mark.parametrize(("error", "raised"), OPENAI_CASES)
def test_openai_maps_quota_errors(error: Exception, raised: type[Exception]) -> None:
    client = OpenAIModelClient(model="gpt-4o", api_key="k", client=FakeOpenAISDK(error=error))
    with pytest.raises(ModelClientError) as excinfo:
        client.complete(ModelRequest(model="gpt-4o"))
    assert type(excinfo.value) is raised


def test_the_credit_error_message_is_still_redacted() -> None:
    error = _SDKError(
        f"402 billing for {_FAKE_KEY}",
        status_code=402,
        body=_anthropic_body("billing_error", "billing"),
    )
    client = AnthropicModelClient(
        model="claude-opus-4-8",
        api_key="k",
        redactor=redact_text,
        client=FakeAnthropicSDK(error=error),
    )
    with pytest.raises(ModelCreditExhausted) as excinfo:
        client.complete(ModelRequest(model="claude-opus-4-8"))
    assert _FAKE_KEY not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)
