"""Export a run's branch from the worker's mirror as a git bundle (#638).

A run's branch lives in the worker's mirror until it is pushed, and a stack with
no push credentials never pushes it. The API reads the run, which names the
repository, the branch and its commit, and asks this task for a bundle of that
branch; the API and the worker share no disk. The bundle holds the run's commits
only (its prerequisite is the run's base commit), so it stays small.
"""

from __future__ import annotations

import base64
import subprocess  # nosec B404  # fixed-argv git calls, never a shell
import tempfile
import uuid
from pathlib import Path
from typing import Any

from scf_worker.celery_app import celery_app
from scf_worker.dispatch import split_repo_name, workspace_mirrors

EXPORT_BRANCH_TASK = "forge.agent.export_branch"
#: A bundle travels back through the result backend, so it is capped.
MAX_BUNDLE_BYTES = 50 * 1024 * 1024


def export_branch(
    workspace_id: str, repo: str, branch: str, head: str, base: str | None
) -> dict[str, Any]:
    """``{"bundle": <base64>}``, or ``{"error": <why>}`` when it cannot be made.

    The branch must still point at ``head``, the commit the run recorded: a branch
    a later run moved is not this run's.
    """
    try:
        owner, name = split_repo_name(repo)
    except ValueError as exc:
        return {"error": str(exc)}
    mirror = workspace_mirrors(uuid.UUID(workspace_id)) / owner / name
    if not (mirror / "HEAD").is_file():
        return {"error": f"the worker has no mirror of {repo}"}
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(mirror)]
    tip = subprocess.run(  # nosec B603  # fixed argv, no shell
        [*git, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not tip:
        return {"error": f"the worker's mirror has no branch {branch}"}
    if tip != head:
        return {"error": f"{branch} has moved on from the run's commit {head}"}
    revs = [f"refs/heads/{branch}"] + ([f"^{base}"] if base and base != head else [])
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "run.bundle"
        made = subprocess.run(  # nosec B603  # fixed argv, no shell
            [*git, "bundle", "create", "--quiet", str(out), *revs],
            capture_output=True,
            text=True,
        )
        if made.returncode != 0:
            return {"error": f"git bundle failed: {made.stderr.strip()}"}
        if out.stat().st_size > MAX_BUNDLE_BYTES:
            return {"error": f"the bundle is larger than {MAX_BUNDLE_BYTES} bytes"}
        return {"bundle": base64.b64encode(out.read_bytes()).decode("ascii")}


#: Celery logs a task's return value; at this size it shows ``{'bundle', ...}`` and
#: never the repository's code.
RESULT_LOG_CHARS = 8


@celery_app.task(name=EXPORT_BRANCH_TASK, resultrepr_maxsize=RESULT_LOG_CHARS)
def export_branch_task(
    workspace_id: str, repo: str, branch: str, head: str, base: str | None = None
) -> dict[str, Any]:
    return export_branch(workspace_id, repo, branch, head, base)
