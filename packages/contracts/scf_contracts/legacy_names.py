"""Names from before the rename to Swarm Code Factory that are still read.

Each name here was renamed from ``forge`` to ``scf``. The new name is written; the old
one is still recognised until :data:`REMOVED_IN`, so data, repositories and messages
that carry it keep working. Every read under an old name logs
``<old> is deprecated, use <new> (removed in <release>)`` once per process.

docs/self-hosting/rename-to-swarm-code-factory.md lists them for operators.
"""

from __future__ import annotations

import logging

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


def warn_once(old: str, new: str) -> None:
    """Log that ``old`` was read and ``new`` should be used, once per process."""
    if old in _warned:
        return
    _warned.add(old)
    logger.warning("%s is deprecated, use %s (removed in %s)", old, new, REMOVED_IN)


__all__ = [
    "AGENT_AUTHOR",
    "BRANCH_PREFIX",
    "CELERY_QUEUE",
    "LEGACY_AGENT_AUTHOR",
    "LEGACY_BRANCH_PREFIX",
    "LEGACY_CELERY_QUEUE",
    "LEGACY_POLICY_DIR",
    "LEGACY_RUN_LABEL",
    "LEGACY_RUN_TRAILER",
    "LEGACY_TASK_PREFIX",
    "POLICY_DIR",
    "REMOVED_IN",
    "RUN_LABEL",
    "RUN_TRAILER",
    "TASK_PREFIX",
    "warn_once",
]
