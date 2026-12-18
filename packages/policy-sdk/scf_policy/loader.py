"""Load ``.scf/policy.yaml`` into a frozen :class:`~scf_contracts.Policy` DTO.

The on-disk schema is the one fixed in ``docs/SCF_SPEC.md`` ("policy.yaml
Schema"). Loading is pure parsing/validation: no merging, no I/O beyond reading
the file. A repo with no policy is treated as an error rather than silently
permissive — per the spec, every task must know its policy before execution.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import yaml

from scf_contracts import Policy, ScfError
from scf_contracts.legacy_names import LEGACY_POLICY_DIR, POLICY_DIR, warn_once

#: Conventional location of the machine-readable policy inside a repo.
POLICY_RELATIVE_PATH = Path(POLICY_DIR) / "policy.yaml"
#: Where the policy lived before the rename; read when only it exists, until 0.2.0.
LEGACY_POLICY_RELATIVE_PATH = Path(LEGACY_POLICY_DIR) / "policy.yaml"


class PolicyLoadError(ScfError):
    """Raised when a repo's ``.scf/policy.yaml`` cannot be loaded (F22).

    Multi-repo loading is fail-closed *per repo*: a single bad/missing policy
    fails the whole run, named by ``repo`` — never a partial, silently-permissive
    run (spec §8 "Fail-closed config").
    """

    def __init__(self, repo: str, cause: Exception) -> None:
        self.repo = repo
        self.cause = cause
        super().__init__(f"failed to load policy for repo {repo!r}: {cause}")


class PolicyFileRefused(ValueError):
    """The policy path is a link, a special file, or lies outside the repository."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"policy file is not a regular file in the repository: {path}")


def resolve_policy_path(repo_root: str | Path) -> Path:
    """Return the policy-file path for ``repo_root``.

    ``repo_root`` may be a repository directory (the policy is looked up at
    ``<repo_root>/.scf/policy.yaml``, then at the old ``<repo_root>/.forge/policy.yaml``)
    or a direct path to a policy ``.yaml`` file, which is returned as-is.
    """
    path = Path(repo_root)
    if path.is_file():
        return path
    new = path / POLICY_RELATIVE_PATH
    # Probe only directories that resolve inside the repository; the read refuses
    # anything else, and an old directory linked out of it is never read.
    base = os.path.realpath(path)
    new_dir = os.path.realpath(os.path.join(base, POLICY_DIR))
    if not new_dir.startswith(base + os.sep):
        return new
    legacy_dir = os.path.realpath(os.path.join(base, LEGACY_POLICY_DIR))
    if not legacy_dir.startswith(base + os.sep):
        return new
    # lexists: a link at the old location is still found, and then refused.
    if os.path.lexists(os.path.join(new_dir, "policy.yaml")):
        return new
    if not os.path.lexists(os.path.join(legacy_dir, "policy.yaml")):
        return new
    warn_once(LEGACY_POLICY_RELATIVE_PATH.as_posix(), POLICY_RELATIVE_PATH.as_posix())
    return path / LEGACY_POLICY_RELATIVE_PATH


def _read_policy_bytes(repo_root: str | Path) -> tuple[Path, bytes]:
    """The policy file's path and bytes; never through a link or out of the repository.

    For a repository directory, the file's directory must resolve inside it. The
    file itself must be a regular file: ``O_NOFOLLOW`` refuses a link, even one
    swapped in after the check, and ``O_NONBLOCK`` keeps a FIFO from blocking.
    """
    root = Path(repo_root)
    path = resolve_policy_path(root)
    if path != root and not path.parent.resolve().is_relative_to(root.resolve()):
        raise PolicyFileRefused(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        raise FileNotFoundError(f"No policy file found at {path}") from None
    except OSError:
        raise PolicyFileRefused(path) from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise PolicyFileRefused(path)
        return path, fh.read()


def load_policy_mapping(repo_root: str | Path) -> dict[str, Any]:
    """The policy file for ``repo_root`` parsed to a mapping, not yet validated.

    Raises:
        FileNotFoundError: if no policy file exists.
        PolicyFileRefused: if the file is a link, a special file, or outside the repo.
        ValueError: if the file is empty or does not parse to a YAML mapping.
    """
    path, data = _read_policy_bytes(repo_root)
    raw = yaml.safe_load(data.decode("utf-8"))
    if raw is None:
        raise ValueError(f"Policy file is empty: {path}")
    if not isinstance(raw, dict):
        raise ValueError(
            f"Policy file must contain a YAML mapping, got {type(raw).__name__}: {path}"
        )
    return raw


def load_policy(repo_root: str | Path) -> Policy:
    """Load and validate the policy for ``repo_root``.

    Raises:
        FileNotFoundError: if no policy file exists.
        PolicyFileRefused: if the file is a link, a special file, or outside the repo.
        ValueError: if the file is empty or does not parse to a YAML mapping.
        pydantic.ValidationError: if the contents violate the ``Policy`` schema.
    """
    return Policy.model_validate(load_policy_mapping(repo_root))


def load_policies(worktree_roots: dict[str, str | Path]) -> dict[str, Policy]:
    """Load + validate the policy for every repo in a multi-repo run (F22).

    ``worktree_roots`` maps each ``repo_id`` to the repo directory (or a direct
    policy-file path). Loading is **fail-closed per repo**: the first repo whose
    policy is missing/invalid raises :class:`PolicyLoadError` naming that repo, so
    a run never starts with a partially-loaded (and therefore unsafe) policy set.

    Returns a ``repo_id -> Policy`` mapping with one entry per input repo.
    """
    policies: dict[str, Policy] = {}
    for repo_id, root in worktree_roots.items():
        try:
            policies[repo_id] = load_policy(root)
        except Exception as exc:
            raise PolicyLoadError(repo_id, exc) from exc
    return policies


__all__ = [
    "LEGACY_POLICY_RELATIVE_PATH",
    "POLICY_RELATIVE_PATH",
    "PolicyFileRefused",
    "PolicyLoadError",
    "load_policies",
    "load_policy",
    "load_policy_mapping",
    "resolve_policy_path",
]
