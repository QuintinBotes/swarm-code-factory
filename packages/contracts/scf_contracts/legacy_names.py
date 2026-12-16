"""Names from before the rename to Swarm Code Factory that are still read.

Each name here was renamed from ``forge`` to ``scf``. The new name is written; the old
one is still recognised until :data:`REMOVED_IN`, so data, repositories and messages
that carry it keep working. Every read under an old name logs
``<old> is deprecated, use <new> (removed in <release>)`` once per process.

docs/self-hosting/rename-to-swarm-code-factory.md lists them for operators.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from scf_contracts.env import REMOVED_IN

logger = logging.getLogger(__name__)
_warned: set[str] = set()

#: Directory of the repository policy (``policy.yaml``, ``policy.tests.yaml``).
POLICY_DIR = ".scf"
LEGACY_POLICY_DIR = ".forge"

#: Issue label that starts a run, and the prefix of the run marker in its comments.
RUN_LABEL = "scf:run"
LEGACY_RUN_LABEL = "forge:run"

#: Commit trailer naming the agent run that made a commit.
RUN_TRAILER = "Scf-Run"
LEGACY_RUN_TRAILER = "Forge-Run"

#: Git author name of agent commits.
AGENT_AUTHOR = "scf-agent"
LEGACY_AGENT_AUTHOR = "forge-agent"

#: First segment of the branches the factory creates (``scf/run-<hex>``).
BRANCH_PREFIX = "scf"
LEGACY_BRANCH_PREFIX = "forge"

#: Celery's default queue, and the first segment of SCF's own task names (``scf.agent.run``).
CELERY_QUEUE = "scf"
LEGACY_CELERY_QUEUE = "forge"
TASK_PREFIX = "scf."
LEGACY_TASK_PREFIX = "forge."

#: Header that carries the shared secret of Jira and monday.com webhook deliveries.
PM_SECRET_HEADER = "x-scf-pm-secret"  # nosec B105  # a header name, not a secret
LEGACY_PM_SECRET_HEADER = "x-forge-pm-secret"  # nosec B105  # a header name


def warn_once(old: str, new: str) -> None:
    """Log that ``old`` was read and ``new`` should be used, once per process."""
    if old in _warned:
        return
    _warned.add(old)
    logger.warning("%s is deprecated, use %s (removed in %s)", old, new, REMOVED_IN)


def adopt_renamed_keys(data: Any, renames: Mapping[str, str]) -> Any:
    """Body of a ``mode="before"`` model validator: read each old key as its new name.

    ``renames`` maps old field names to new ones. A value under the new name wins; each
    old name read logs the deprecation once.
    """
    if not isinstance(data, dict) or not renames.keys() & data.keys():
        return data
    data = dict(data)
    for old, new in renames.items():
        if old in data:
            warn_once(f"the {old} field", new)
            value = data.pop(old)
            data.setdefault(new, value)
    return data


def pm_secret(headers: Mapping[str, str]) -> str | None:
    """The webhook secret in ``headers`` (lower-cased names), under the new header or the old."""
    if value := headers.get(PM_SECRET_HEADER):
        return value
    if value := headers.get(LEGACY_PM_SECRET_HEADER):
        # Spelled out: logging the constants reads to code scanners as logging a secret.
        warn_once("the x-forge-pm-secret header", "x-scf-pm-secret")
        return value
    return None


__all__ = [
    "AGENT_AUTHOR",
    "BRANCH_PREFIX",
    "CELERY_QUEUE",
    "LEGACY_AGENT_AUTHOR",
    "LEGACY_BRANCH_PREFIX",
    "LEGACY_CELERY_QUEUE",
    "LEGACY_PM_SECRET_HEADER",
    "LEGACY_POLICY_DIR",
    "LEGACY_RUN_LABEL",
    "LEGACY_RUN_TRAILER",
    "LEGACY_TASK_PREFIX",
    "PM_SECRET_HEADER",
    "POLICY_DIR",
    "REMOVED_IN",
    "RUN_LABEL",
    "RUN_TRAILER",
    "TASK_PREFIX",
    "adopt_renamed_keys",
    "pm_secret",
    "warn_once",
]
