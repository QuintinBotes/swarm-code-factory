"""Environment variables: the ``SCF_*`` names, with the old ``FORGE_*`` names as fallbacks.

The project's variables were renamed from ``FORGE_X`` to ``SCF_X`` (#595). For one
release both names are read, the new one first. Reading a value under the old name
logs ``FORGE_X is deprecated, set SCF_X (removed in <release>)`` once per name, never
the value. Both names set to different values is a half-migrated environment:
reading it raises :class:`EnvConflictError` naming the variable, so the process
refuses to start instead of silently picking one. The same value under both is fine.

Every reader of a project variable goes through :func:`getenv`, :func:`lookup` or
:func:`environ`; ``scripts/lib/scf-env.sh`` applies the same rules to shell scripts.
The fallback is removed in :data:`REMOVED_IN`
(docs/self-hosting/rename-to-swarm-code-factory.md).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable, Mapping
from typing import overload

NEW_PREFIX = "SCF_"
OLD_PREFIX = "FORGE_"
#: The release that stops reading the old names.
REMOVED_IN = "0.2.0"

logger = logging.getLogger(__name__)
_warned: set[str] = set()


class EnvConflictError(RuntimeError):
    """``SCF_X`` and ``FORGE_X`` are both set, to different values."""


def names(name: str) -> tuple[str, str | None]:
    """``(SCF_X, FORGE_X)`` for ``name`` under either prefix; ``(name, None)`` otherwise."""
    for prefix in (NEW_PREFIX, OLD_PREFIX):
        if name.startswith(prefix):
            rest = name[len(prefix) :]
            return NEW_PREFIX + rest, OLD_PREFIX + rest
    return name, None


def aliases(names_: Iterable[str]) -> frozenset[str]:
    """Each name under both prefixes, for allow-lists and deny-lists."""
    return frozenset(alias for name in names_ for alias in names(name) if alias)


def warn_deprecated(old: str) -> None:
    """Log the deprecation of ``old`` once per process. Never logs a value."""
    if old in _warned:
        return
    _warned.add(old)
    new, _ = names(old)
    logger.warning("%s is deprecated, set %s (removed in %s)", old, new, REMOVED_IN)


def lookup(get: Callable[[str], str | None], name: str) -> str | None:
    """``get(SCF_X)``, else ``get(FORGE_X)`` with a deprecation warning.

    ``get`` is any by-name source: a mapping's ``get``, a secret file, a vault entry.
    Raises :class:`EnvConflictError` when both names hold different values.
    """
    new, old = names(name)
    value = get(new)
    if old is None:
        return value
    legacy = get(old)
    if legacy is None:
        return value
    if value is None:
        warn_deprecated(old)
        return legacy
    if value != legacy:
        raise EnvConflictError(
            f"{new} and {old} are both set, to different values; "
            f"keep only {new} (refusing to guess which one is meant)"
        )
    return value


@overload
def getenv(name: str, default: str, environ: Mapping[str, str] | None = None) -> str: ...


@overload
def getenv(
    name: str, default: None = None, environ: Mapping[str, str] | None = None
) -> str | None: ...


def getenv(
    name: str, default: str | None = None, environ: Mapping[str, str] | None = None
) -> str | None:
    """The value of ``name`` (``SCF_X`` or ``FORGE_X``) from ``environ`` or ``os.environ``."""
    source = os.environ if environ is None else environ
    value = lookup(source.get, name)
    return default if value is None else value


def environ(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of ``source`` (``os.environ`` by default) with every pair resolved.

    Each variable set under either prefix is readable under both, holding the value
    :func:`lookup` picks. Raises :class:`EnvConflictError` for any conflicting pair,
    so building it at startup checks the whole environment. For reading only: pass
    the original mapping, not this one, to a child process.
    """
    source = os.environ if source is None else source
    resolved = dict(source)
    for key in source:
        new, old = names(key)
        if old is not None:
            value = lookup(source.get, key)
            if value is not None:
                resolved[new] = resolved[old] = value
    return resolved


__all__ = [
    "NEW_PREFIX",
    "OLD_PREFIX",
    "REMOVED_IN",
    "EnvConflictError",
    "aliases",
    "environ",
    "getenv",
    "lookup",
    "names",
    "warn_deprecated",
]
