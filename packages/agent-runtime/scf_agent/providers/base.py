"""Factory + error types for the provider-agnostic model client (HARD-02).

``build_model_client`` selects the adapter from a ``ModelClientConfig`` and wires
the injected ``redactor`` (the worker/API pass ``scf_api`` redaction). The SDK
client can be injected (``client=``) for hermetic tests; otherwise the adapter
builds the real SDK client lazily and raises ``ModelClientUnavailable`` when the
optional provider SDK is not installed.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from scf_agent.interrupts import soft_time_limit
from scf_agent.providers.config import ModelClientConfig, ProviderName
from scf_contracts import ModelClient

__all__ = [
    "ModelClientError",
    "ModelClientUnavailable",
    "ModelCreditExhausted",
    "ModelProviderBusy",
    "build_model_client",
    "busy_error",
]


class ModelClientError(RuntimeError):
    """A provider call failed; the message is already redactor-scrubbed."""


class ModelCreditExhausted(ModelClientError):
    """The provider refused the call: the account is out of credit or over its quota.

    Not a fault in the run, and retrying will not help until someone tops the
    account up; the worker records :attr:`reason` and pauses issue dispatch (#393).
    """

    reason = "model_credit_exhausted"


class ModelProviderBusy(ModelClientError):
    """The provider is rate limiting, overloaded or unreachable: the call may work later (#944).

    ``retry_after`` is how many seconds the provider asked to wait, when it said.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


#: Error types a provider sends inside a stream that began with HTTP 200.
_BUSY_TYPES = frozenset(
    {"overloaded_error", "rate_limit_error", "api_error", "timeout_error", "server_error"}
)
#: What both SDKs, and httpx in the middle of a stream, call a lost or timed-out connection.
_LOST_CONNECTION = frozenset({"APIConnectionError", "TransportError"})


def busy_error(exc: Exception, message: str) -> ModelProviderBusy | None:
    """``exc`` as :class:`ModelProviderBusy`, or ``None`` when waiting would not help."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None  # OpenAI's is unwrapped
    kind = error.get("type") if isinstance(error, dict) else None
    if not (
        (isinstance(status, int) and (status in (408, 429) or status >= 500))
        or kind in _BUSY_TYPES
        or any(c.__name__ in _LOST_CONNECTION for c in type(exc).__mro__)
    ):
        return None
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    return ModelProviderBusy(message, retry_after=_seconds(headers.get("retry-after")))


def _seconds(retry_after: str | None) -> float | None:
    """A ``Retry-After`` header, which holds seconds or an HTTP date."""
    if not retry_after:
        return None
    try:
        return max(0.0, float(retry_after))
    except ValueError:
        pass
    try:
        at = parsedate_to_datetime(retry_after)
    except ValueError:
        return None
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return max(0.0, (at - datetime.now(UTC)).total_seconds())


class ModelClientUnavailable(ModelClientError):
    """The provider SDK is not installed / no usable client can be built.

    Raised on the integration lane when ``scf-agent[providers]`` is absent, so
    the live tests can ``skip`` cleanly rather than falling back to a fake.
    """


def _identity(value: str) -> str:
    return value


def _within_task_limit(config: ModelClientConfig) -> ModelClientConfig:
    """``config``, its timeout short enough that one call, with its retries, ends in the task.

    Otherwise a call that hangs takes the whole task with it, and is never reported as a
    model timeout. The SDKs retry a timeout, so each attempt gets its share.
    """
    limit = soft_time_limit()
    if limit is None:
        return config
    attempts = 1 if config.provider is ProviderName.local_cli else 1 + config.max_retries
    return replace(config, timeout_s=min(config.timeout_s, 0.9 * limit / attempts))


def build_model_client(
    config: ModelClientConfig,
    *,
    redactor: Callable[[str], str] = _identity,
    client: Any | None = None,
) -> ModelClient:
    """Build the adapter for ``config.provider`` (unknown -> ``ModelClientError``)."""
    config = _within_task_limit(config)
    provider = config.provider
    if provider is ProviderName.anthropic:
        from scf_agent.providers.anthropic_client import AnthropicModelClient

        return AnthropicModelClient(
            model=config.model,
            api_key=config.api_key,
            effort=config.effort,
            max_tokens=config.max_tokens,
            timeout_s=config.timeout_s,
            max_retries=config.max_retries,
            base_url=config.base_url,
            prompt_cache=config.prompt_cache,
            redactor=redactor,
            client=client,
        )
    if provider in (ProviderName.openai, ProviderName.openai_compatible):
        from scf_agent.providers.openai_client import OpenAIModelClient

        return OpenAIModelClient(
            model=config.model,
            # The SDK refuses an empty key; local servers ignore whatever is sent.
            api_key=config.api_key or "unused",
            effort=config.effort,
            max_tokens=config.max_tokens,
            timeout_s=config.timeout_s,
            max_retries=config.max_retries,
            base_url=config.base_url,
            redactor=redactor,
            client=client,
        )
    if provider is ProviderName.local_cli:
        from scf_agent.providers.local_cli.client import LocalCliModelClient

        if config.bridge_url:
            # LocalCliBridgeClient is created in Task 8; this import is lazy
            # (inside the bridge_url branch) so it never executes until a
            # bridge URL is configured. Do not hoist it to module level or
            # stub the module here -- leave it to Task 8 (Amendment B).
            from scf_agent.providers.bridge_client import LocalCliBridgeClient

            return LocalCliBridgeClient(
                base_url=config.bridge_url,
                token=config.bridge_token,
                # The operator's `SCF_LOCAL_CLI_PREFERENCE`, so an untagged
                # bridge reply is still metered inside the `local-cli`
                # namespace rather than against the objective's pinned model.
                cli_name=config.cli_name,
                timeout_s=config.timeout_s,
                redactor=redactor,
            )
        if config.cli_name is None:
            raise ModelClientError("local_cli provider requires a cli_name or bridge_url")
        return LocalCliModelClient(
            cli_name=config.cli_name,
            model=config.cli_model,
            timeout_s=config.timeout_s,
            redactor=redactor,
            # `client` is the anthropic/openai SDK-client injection seam; reused
            # here as the subprocess runner injection point. It is NOT an
            # SDK-shaped object for this provider -- LocalCliModelClient's
            # `runner` expects a subprocess.run-compatible callable.
            runner=client if client is not None else subprocess.run,
        )
    raise ModelClientError(f"unknown model provider: {provider!r}")
