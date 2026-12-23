"""Which model takes over when a role's own does not answer (#944).

``SCF_MODEL_FALLBACKS`` names one model per role, such as
``builder=gpt-6.1-sol,reviewer=claude-opus-5-5``. The roles are ``builder``, ``reviewer``
(which also audits proofs and drafts held-out scenarios) and ``adversary``. The provider
follows from the model's name and uses its own key, as a reviewer's model does.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from scf_agent.providers import (
    ModelClientConfig,
    ModelClientError,
    ResilientModelClient,
    build_model_client,
)
from scf_agent.providers.family import UnknownModelFamily, provider_family, same_family
from scf_api.observability.redaction import redact_text
from scf_contracts import ModelClient
from scf_contracts import env as scf_env
from scf_worker.celery_app import RELIABILITY
from scf_worker.run_workspace import activity_deadline

logger = logging.getLogger("scf_worker.model_fallback")

MODEL_FALLBACKS_ENV = "SCF_MODEL_FALLBACKS"
#: The run artifact that says a fallback took over (:func:`fallback_record`).
MODEL_FALLBACK_KEY = "model_fallback"
BUILDER, REVIEWER, ADVERSARY = "builder", "reviewer", "adversary"

#: The worker's model settings, under both prefixes (``scf_contracts.env``).
MODEL_PREFIXES = tuple(sorted(scf_env.aliases(["SCF_MODEL_"])))


def config_for(provider: str, model: str) -> ModelClientConfig | None:
    """The worker's settings for ``provider``, whatever the builder's model is."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(MODEL_PREFIXES)}
    return ModelClientConfig.from_env(
        {**env, "SCF_MODEL_PROVIDER": provider, "SCF_MODEL_NAME": model}
    )


def fallback_model(role: str) -> str | None:
    """The model configured to take over for ``role``."""
    for entry in (scf_env.getenv(MODEL_FALLBACKS_ENV) or "").split(","):
        name, _, model = entry.partition("=")
        if name.strip().lower() == role and model.strip():
            return model.strip()
    return None


def _seconds_left() -> float | None:
    """How long the work running now may still take, or ``None`` when nothing here knows.

    A Celery task and a run process also stop on a signal, which ends a wait.
    """
    ends = activity_deadline()
    if ends is not None:
        return (ends - datetime.now(UTC)).total_seconds()
    from celery import current_task

    if not current_task:
        return None
    # Counted from now, not from the task's start: the signal is the exact limit.
    return float(current_task.soft_time_limit or RELIABILITY.task_soft_time_limit)


def resilient_client(config: ModelClientConfig) -> ResilientModelClient:
    """A client for ``config`` that waits out a busy provider within the run's time.

    The waits replace the SDK's own retries, which ignore a ``Retry-After`` over a minute.
    ``SCF_MODEL_MAX_RETRIES=0`` still means no retry.
    """
    client = build_model_client(replace(config, max_retries=0), redactor=redact_text)
    return ResilientModelClient(
        client,
        provider=config.provider.value,
        model=config.model,
        seconds_left=0.0 if config.max_retries == 0 else _seconds_left(),
    )


def with_fallback(
    client: ModelClient,
    role: str,
    *,
    provider: str,
    model: str,
    independent_of: Sequence[str | None] = (),
) -> ModelClient:
    """``client`` with ``role``'s fallback, when one is configured and usable.

    ``independent_of`` names the models that wrote the change ``role`` judges: a fallback
    of one of their families is not used, so the role fails as it would without one.
    """
    name = fallback_model(role)
    if name is None or name == model:
        return client
    try:
        family = provider_family(name)
        if any(not used or same_family(used, name) for used in independent_of):
            logger.warning("the %s fallback %s is of the builder's family: not used", role, name)
            return client
        own = ModelClientConfig.from_env()
        config = (
            replace(own, model=name)
            if own is not None and own.provider is family
            else config_for(family.value, name)
        )
        if config is None:
            logger.warning("the %s fallback %s has no %s key: not used", role, name, family.value)
            return client
        spare = build_model_client(replace(config, max_retries=0), redactor=redact_text)
    except (UnknownModelFamily, ModelClientError) as exc:
        logger.warning("the %s fallback %s cannot be used: %s", role, name, exc)
        return client
    if not isinstance(client, ResilientModelClient):  # a local CLI
        client = ResilientModelClient(
            client, provider=provider, model=model, seconds_left=_seconds_left()
        )
    client.set_fallback(spare, provider=family.value, model=name)
    return client


def _resilient(client: Any) -> ResilientModelClient | None:
    """The resilient client inside ``client``'s wrappers (the cost meter's)."""
    while client is not None and not isinstance(client, ResilientModelClient):
        client = getattr(client, "_inner", None)
    return client


def model_used(client: ModelClient, model: str) -> str:
    """``model``, or the fallback that answered for it."""
    found = _resilient(client)
    return found.model if found is not None and found.fell_back else model


def fallback_record(client: ModelClient) -> dict[str, str] | None:
    """What a result keeps of a fallback under ``model_fallback``; ``None`` without one."""
    found = _resilient(client)
    return found.fell_back if found is not None else None
