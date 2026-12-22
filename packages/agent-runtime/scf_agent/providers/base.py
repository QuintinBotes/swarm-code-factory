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
from typing import Any

from scf_agent.interrupts import soft_time_limit
from scf_agent.providers.config import ModelClientConfig, ProviderName
from scf_contracts import ModelClient

__all__ = [
    "ModelClientError",
    "ModelClientUnavailable",
    "ModelCreditExhausted",
    "build_model_client",
]


class ModelClientError(RuntimeError):
    """A provider call failed; the message is already redactor-scrubbed."""


class ModelCreditExhausted(ModelClientError):
    """The provider refused the call: the account is out of credit or over its quota.

    Not a fault in the run, and retrying will not help until someone tops the
    account up; the worker records :attr:`reason` and pauses issue dispatch (#393).
    """

    reason = "model_credit_exhausted"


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
