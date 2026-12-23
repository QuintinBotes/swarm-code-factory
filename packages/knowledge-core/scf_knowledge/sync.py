"""Knowledge source sync modes (plan Task 1.4, RAG spine).

This is the *ingestion* half of the spine: it keeps a knowledge source's indexed
chunks in step with its files. Two modes mirror the spec's *Knowledge Sync Modes*
table:

* :func:`full_sync` — (re)chunk and index **every** file. Idempotent by content
  hash (unchanged chunks are skipped, not rewritten); with ``prune=True`` it also
  deletes the chunks of files that no longer exist, so a full sync fully
  reconciles the index to the current tree.

* :func:`incremental_sync` — given a :class:`ChangeSet` (typically from
  :func:`git_changed_files`), it re-indexes **only** the changed files and drops
  the chunks of deleted / renamed-away files. Every untouched file's chunks are
  left exactly as they were — the property that makes incremental sync cheap.

:func:`sync_source` is the filesystem + git glue that drives either mode from a
checked-out repository path. All git access is local ``git diff`` (no network);
file reading skips binaries, VCS metadata, and oversized blobs.

A checked-out repository's sync can also index its commit history
(:func:`git_log`, one ``commits/<sha>`` item per commit; opt-in per source,
see :func:`commit_limit`), and :func:`sync_tracker` fills a GitHub tracker
source with its issues and pull requests (spec J §2.3).

The store argument only needs ``index``, ``delete_source_paths``,
``delete_stale`` and ``source_paths`` (the :class:`SyncStore` Protocol), which
:class:`scf_knowledge.stores.PgVectorStore` provides — so sync works
identically against the SQLite unit-test backend and Postgres in production.
"""

from __future__ import annotations

import bisect
import codecs
import fnmatch
import hashlib
import itertools
import logging
import os
import re
import stat
import subprocess
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

from scf_contracts.conditions import matches_glob
from scf_contracts.dtos import Chunk, IndexResult, KnowledgeRules
from scf_contracts.enums import KnowledgeSourceKind, SyncMode
from scf_db.models import KnowledgeSource
from scf_knowledge.chunking import CHUNKER_VERSION, DEFAULT_MAX_CHARS, chunk_file
from scf_knowledge.interrupts import INTERRUPTS
from scf_knowledge.redaction import redact_secrets
from scf_knowledge.removed import redacted_chunks
from scf_knowledge.symbols import symbol_chunks
from scf_knowledge.tracker import CommitRecord, commit_chunks, issue_chunks, pull_chunks
from scf_policy.loader import PolicyFileRefused, load_policy_mapping
from scf_reader.client import (
    FileRefusedError,
    FileWaitsError,
    ReaderLostError,
    ReaderUnavailableError,
    ask_reader,
    readable,
)
from scf_reader.kinds import MAX_FILE_BYTES, READER_VERSION, TOO_SLOW, is_picture, is_recording

__all__ = [
    "DEFAULT_EXCLUDE_DIRS",
    "DEFAULT_EXCLUDE_GLOBS",
    "DEFAULT_EXCLUDE_SUFFIXES",
    "DEFAULT_MAX_COMMITS",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MCP_FRESHNESS_SLA_MINUTES",
    "MAX_COMMITS",
    "MAX_LOST",
    "NO_FILE_READER",
    "READER_STOPPED",
    "SKIPPED_SAMPLE",
    "SYNC_BATCH_CHARS",
    "SYNC_BATCH_FILES",
    "ChangeSet",
    "OutsideSyncRootError",
    "SyncProgress",
    "SyncStore",
    "check_ref",
    "commit_limit",
    "freshness_sla_minutes",
    "full_sync",
    "git_changed_files",
    "git_log",
    "incremental_sync",
    "is_stale",
    "is_tracker_source",
    "iter_source_files",
    "knowledge_rules",
    "left_for_later",
    "read_repo_files",
    "resolve_sync_root",
    "sync_source",
    "sync_tracker",
    "tracker_repo",
]

_log = logging.getLogger(__name__)


# Directories never indexed (VCS metadata, dependency/build caches, virtualenvs).
DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".idea",
        ".vscode",
        "dist",
        "build",
        ".next",
        ".turbo",
        "target",
        "bin",
        "obj",
        "generated",
    }
)

#: Excluded directories ``knowledge_rules.index_paths`` can never re-include.
_VCS_DIRS = frozenset({".git", ".hg", ".svn"})

# Binary / non-source suffixes that carry no useful retrieval text.
DEFAULT_EXCLUDE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pyc",
        ".pyo",
        ".so",
        ".o",
        ".a",
        ".dylib",
        ".dll",
        ".class",
        ".jar",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".svg",
        ".webp",
        ".zip",
        ".gz",
        ".tar",
        ".tgz",
        ".bz2",
        ".7z",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".mp4",
        ".mov",
        ".mp3",
        ".wav",
        ".bin",
        ".wasm",
        ".lock",
    }
)

# Generated or vendored files a suffix cannot name (file names, case ignored).
DEFAULT_EXCLUDE_GLOBS: tuple[str, ...] = (
    "*.min.js",
    "*.g.cs",
    "*.designer.cs",
    "package-lock.json",
    "pnpm-lock.yaml",
)

# Skip blobs larger than this (bytes): minified bundles, vendored data, etc.
DEFAULT_MAX_FILE_BYTES: int = 1_000_000

#: Commits a REPO source's sync reads when ``config.commits.max_count`` is unset.
DEFAULT_MAX_COMMITS: int = 500

#: Hard cap on ``config.commits.max_count``.
MAX_COMMITS: int = 5000


# --------------------------------------------------------------------------- #
# Store surface                                                                #
# --------------------------------------------------------------------------- #


#: Masks what must not be stored.
Redact = Callable[[str], str]


class SyncStore(Protocol):
    """The minimal store surface sync needs (``PgVectorStore`` satisfies it)."""

    def index(
        self, source_id: str, chunks: list[Chunk], *, defer_embedding: bool = False
    ) -> IndexResult: ...

    def source_paths(self, source_id: str) -> set[str]: ...

    def delete_source_paths(self, source_id: str, paths: Iterable[str]) -> int: ...

    def delete_stale(self, source_id: str, current: Mapping[str, Collection[str]]) -> int: ...


@runtime_checkable
class BacklogStore(Protocol):
    """A store that can embed rows indexed before an embedder was configured."""

    def embed_missing(self, source_id: str) -> tuple[int, list[str]]: ...


def embed_backlog(store: object, source_id: str) -> tuple[int, list[str]]:
    """Embed ``source_id``'s NULL-embedding rows, if the store can; never raises.

    Called by every sync after its own writes (and after pruning), so newly
    indexed chunks are committed whatever the provider does with old rows.
    """
    if not isinstance(store, BacklogStore):
        return 0, []
    try:
        return store.embed_missing(source_id)
    except INTERRUPTS:
        raise
    except Exception as exc:  # the backlog retries on the next sync
        return 0, [f"embedding backlog: {type(exc).__name__}"]


@runtime_checkable
class CountingStore(Protocol):
    """A store that keeps each source's chunk and file counts on its row (#675)."""

    def refresh_counts(self, source_id: str) -> None: ...


def refresh_counts(store: object, source_id: str) -> None:
    """Store ``source_id``'s chunk and file counts, if the store can; never raises.

    Called last by everything that writes or deletes a source's chunks, also
    when that failed part-way. When the refresh itself fails, the old counts
    stay until the next sync.
    """
    if not isinstance(store, CountingStore):
        return
    try:
        store.refresh_counts(source_id)
    except Exception:
        _log.warning("a knowledge source's counts were not refreshed", exc_info=True)


@runtime_checkable
class RedactingStore(Protocol):
    """A store that also knows which words were removed for good (#759)."""

    def redactor(self, source_id: str) -> Redact: ...


def redactor(store: object, source_id: str) -> Redact:
    """What masks text before it is stored for ``source_id``."""
    return store.redactor(source_id) if isinstance(store, RedactingStore) else redact_secrets


#: How often the reader may be lost on one file before that file counts as the cause (#784).
MAX_LOST = 3
READER_STOPPED = "the file reader stopped each time it read this file"
#: Why a file was left for a later sync, which has to look at it again.
NO_FILE_READER = "no_file_reader"
#: What the reason starts with when a scan can be read on another day (#785).
LATER = "later: "

#: A file that was not read: what its bytes are known by, why it is refused (``None`` when it is
#: to be tried again), and how often the reader was lost on it.
Refusal = tuple[str, str | None, int]


@runtime_checkable
class ReadFilesStore(Protocol):
    """A store that knows what the file reader has read, so that it need not again (#784)."""

    def files_read(self, source_id: str) -> dict[str, str]: ...

    def files_refused(self, source_id: str) -> dict[str, Refusal]: ...

    def keep_refused(self, source_id: str, refused: Mapping[str, Refusal]) -> None: ...


@runtime_checkable
class ScanStore(Protocol):
    """A store that knows how many pages of scans may be read, and counts them (#785)."""

    def scan_pages(self, source_id: str) -> tuple[int, int] | None: ...

    def scans_used(self, source_id: str, pages: int) -> None: ...


def left_for_later(result: IndexResult) -> bool:
    """Whether a later sync has to look at a file again, though it has not changed."""
    return any(why == NO_FILE_READER or why.startswith(LATER) for why in result.files_skipped)


def scans_too_many(pages: int, limit: int, *, recording: bool = False) -> str:
    """Why a file with more scanned pages than a day allows is not read."""
    if recording:
        return f"it takes {pages} pages of 10 minutes, more than the daily limit of {limit}"
    return f"it has {pages} scanned pages, more than the daily limit of {limit}"


class FileReading:
    """The files of one sync that only the file reader can read, such as a PDF (#784).

    A file whose bytes are those of the last sync isn't read again, nor asked for again when
    it was refused. While there is no reader,
    what is in search of such a file stays, and the next sync tries again.
    """

    def __init__(
        self,
        store: object = None,
        source_id: str = "",
        *,
        retry_slow: bool = False,
        ask: Callable[..., Mapping[str, Any]] = ask_reader,
    ) -> None:
        self._store = store if isinstance(store, ReadFilesStore) else None
        self._source = source_id
        self._known = self._store.files_read(source_id) if self._store else {}
        self._refused = self._store.files_refused(source_id) if self._store else {}
        self._scans = store if isinstance(store, ScanStore) else None
        #: Whether scans and pictures are read too.
        self.scans = self._scans is not None and self._scans.scan_pages(source_id) is not None
        self._ask = ask
        #: Ask again for what took too long.
        self._again = (*TOO_SLOW, READER_STOPPED) if retry_slow else ()
        self._gone = False  # nobody waits for a missing reader once for each file
        #: Files whose passages stay as they are.
        self.kept: set[str] = set()
        #: What each file that was read is known by.
        self.marks: dict[str, str] = {}
        #: The files of this sync that were not read.
        self.refused: dict[str, Refusal] = {}

    def _mark(self, content: bytes) -> str:
        mark = f"{READER_VERSION}.{CHUNKER_VERSION}:{hashlib.sha256(content).hexdigest()}"
        return mark + (":scans" if self.scans else "")

    def refused_before(self, path: str, known_as: str) -> str | None:
        """Why the file at ``path`` was refused, if it was when it was ``known_as`` this."""
        before = self._refused.get(path)
        if before is None or before[0] != self._mark(known_as.encode()):
            return None
        self.refused[path] = before
        return before[1]

    def read(
        self, path: str, data: bytes, *, known_as: str | None = None
    ) -> tuple[str | None, str | None]:
        """``(text, None)``, ``(None, None)`` for one that stays, or ``(None, skip reason)``.

        ``known_as`` tells its versions apart instead of its bytes.
        """
        mark = self._mark(known_as.encode() if known_as else data)
        if self._known.get(path) == mark:
            self.kept.add(path)
            return None, None
        before = self._refused.get(path)
        if before is not None and before[0] != mark:
            before = None
        if before is not None:
            self.refused[path] = before
            if before[1] is not None and not before[1].startswith(self._again):
                return None, before[1]
        try:
            if self._gone:
                raise ReaderUnavailableError
            text = self._text(path.rsplit("/", 1)[-1], data)
        except FileWaitsError as exc:
            self.kept.add(path)
            return None, str(exc)
        except FileRefusedError as exc:
            self._refuse(path, (mark, str(exc), 0))
            return None, str(exc)
        except ReaderUnavailableError as exc:
            self._gone = True
            if isinstance(exc, ReaderLostError):
                lost = (before[2] if before else 0) + 1
                reason = READER_STOPPED if lost >= MAX_LOST else None
                self._refuse(path, (mark, reason, lost))
                if reason is not None:
                    return None, reason
            self.kept.add(path)
            return None, NO_FILE_READER
        self.refused.pop(path, None)
        self.marks[path] = mark
        return text, None

    def _text(self, name: str, data: bytes) -> str:
        pages = self._scans.scan_pages(self._source) if self._scans and self.scans else None
        if self._scans is None or pages is None:
            return str(self._ask(name, data)["text"])
        left, limit = pages
        try:
            found = self._ask(name, data, scans=left)
        except FileRefusedError as exc:
            self._scans.scans_used(self._source, exc.scanned)
            if isinstance(exc, FileWaitsError) and exc.pages > limit:
                raise FileWaitsError(scans_too_many(exc.pages, limit)) from None
            if isinstance(exc, FileWaitsError):
                raise FileWaitsError(f"{LATER}{exc}") from None
            raise
        self._scans.scans_used(self._source, found.get("scanned", 0))
        return str(found["text"])

    def _refuse(self, path: str, refusal: Refusal) -> None:
        """Stored at once: a sync that is stopped, such as by its time limit, never gets to
        :meth:`done`, and would ask for the same files each time."""
        self.refused[path] = refusal
        if self._store:
            self._store.keep_refused(self._source, self._refused | self.refused)

    def done(self, looked_at: Collection[str] | None = None) -> None:
        """Have the store forget the refusals that no longer hold: of the whole source, or of
        the files at ``looked_at``, which may be gone."""
        rest = {
            path: refusal
            for path, refusal in self._refused.items()
            if looked_at is not None and path not in looked_at
        }
        if self._store and rest | self.refused != self._refused:
            self._store.keep_refused(self._source, rest | self.refused)

    def marked(self, path: str, chunks: list[Chunk]) -> list[Chunk]:
        """``chunks`` of the file at ``path``, the first one saying which bytes they are from."""
        mark = self.marks.get(path)
        if mark is None or not chunks:
            return chunks
        first = chunks[0]
        # Part of its hash too: a store keeps a passage whose hash it has as it is.
        known_by = hashlib.sha256(f"{mark}\0{first.content_hash}".encode()).hexdigest()
        update = {"metadata": {**first.metadata, "file": mark}, "content_hash": known_by}
        return [first.model_copy(update=update), *chunks[1:]]


@runtime_checkable
class DocumentStore(Protocol):
    """A store that also keeps the documents read for facts (#761)."""

    def documents_gone(self, source_id: str, paths: Iterable[str]) -> None: ...


@runtime_checkable
class PastStore(Protocol):
    """A store that keeps what documents said before (#781)."""

    def forget_past(self, source_id: str, gone: Callable[[str], bool]) -> None: ...


def documents_gone(store: object, source_id: str, paths: Collection[str]) -> None:
    """Note, if the store can, that ``source_id`` no longer has the documents at ``paths``.

    Called before their chunks are deleted, so that a sync stopped between the two finds
    them again.
    """
    if paths and isinstance(store, DocumentStore):
        store.documents_gone(source_id, paths)


# --------------------------------------------------------------------------- #
# Change set                                                                   #
# --------------------------------------------------------------------------- #


@dataclass
class ChangeSet:
    """A parsed set of file changes between two revisions.

    ``renamed`` holds ``(old_path, new_path)`` pairs. ``changed_paths`` are the
    files that must be (re)indexed; ``removed_paths`` are the files whose chunks
    must be deleted.
    """

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def changed_paths(self) -> set[str]:
        """Files needing a (re)index: added, modified, and rename destinations."""
        return set(self.added) | set(self.modified) | {new for _, new in self.renamed}

    @property
    def removed_paths(self) -> set[str]:
        """Files whose chunks must be deleted: deleted, and rename sources."""
        return set(self.deleted) | {old for old, _ in self.renamed}

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.modified or self.deleted or self.renamed)


# --------------------------------------------------------------------------- #
# Filesystem walking                                                           #
# --------------------------------------------------------------------------- #


def decode_text(data: bytes) -> tuple[str | None, str | None]:
    """``(text, None)`` for an indexable file's bytes, else ``(None, skip reason)``.

    UTF-8, or UTF-16 with a byte-order mark. Line endings are normalised as
    text-mode reading does. Text holding a NUL is refused: Postgres cannot
    store it in a text column.
    """
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = data.decode("utf-16")  # the BOM picks the byte order and is dropped
        else:
            text = data.decode("utf-8-sig")  # drops the byte-order mark, if any
    except UnicodeDecodeError:
        return None, "not_text" if b"\0" in data else "encoding"
    if "\0" in text:
        return None, "nul"
    return text.replace("\r\n", "\n").replace("\r", "\n"), None


class OutsideSyncRootError(ValueError):
    """A sync root that resolves outside its workspace's sync directory."""


def _contains(base: str, path: str) -> bool:
    # realpath then a plain prefix check: the guard form code scanners recognise.
    if not path.startswith(base):
        return False
    # Not a sibling such as <base>0; a base of "/" already ends with the separator.
    return path == base or base.endswith(os.sep) or path[len(base)] == os.sep


def resolve_sync_root(sync_root: str, workspace_id: object, root: str) -> str:
    """``root`` resolved inside the workspace's sync directory, ``<sync_root>/<workspace_id>``.

    A relative ``root`` is taken from that directory. Links and ``..`` are
    resolved before the containment checks, so neither can reach a path outside
    it, and the directory itself must resolve inside ``sync_root``. Raises
    :class:`OutsideSyncRootError` otherwise (``ValueError`` for a NUL byte). The
    API checks a request's root with it, and the worker checks it again just
    before the walk, so a link swapped in between is refused.
    """
    top = os.path.realpath(sync_root)
    base = os.path.realpath(os.path.join(top, str(workspace_id)))
    path = os.path.realpath(os.path.join(base, root))
    if not (_contains(top, base) and _contains(base, path)):
        raise OutsideSyncRootError("path is outside the workspace's sync directory")
    return path


#: Why a sync whose root became another directory (or a link) during its walk failed.
ROOT_REPLACED = "the sync root was replaced during the sync"


def _not_regular(mode: int) -> str:
    """The skip reason of a directory entry that is not a regular file (#672)."""
    return "link" if stat.S_ISLNK(mode) else "special"


def _read_at(dir_fd: int, name: str, max_bytes: int) -> tuple[bytes, str | None]:
    """The bytes of the regular file ``name`` in ``dir_fd``, or a skip reason.

    Opened relative to the directory handle and never through a link, so a
    directory swapped for a link elsewhere in the path cannot redirect the read.
    """
    mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
    if not stat.S_ISREG(mode):
        return b"", _not_regular(mode)  # never opened (a FIFO would block)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return b"", "special"
        if info.st_size > max_bytes:
            return b"", "too_large"
        return fh.read(), None


def iter_source_files(
    root: str | Path,
    *,
    exclude_dirs: Iterable[str] = DEFAULT_EXCLUDE_DIRS,
    exclude_suffixes: Iterable[str] = DEFAULT_EXCLUDE_SUFFIXES,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    skipped: dict[str, list[str]] | None = None,
    rules: KnowledgeRules | None = None,
    paths: Collection[str] | None = None,
    reading: FileReading | None = None,
) -> Iterator[tuple[str, str]]:
    """Yield ``(relative_posix_path, text)`` for each indexable file.

    A PDF or Office file is read by the file reader (``reading``); its text is Markdown.

    With ``paths``, only those files are read: the walk enters only the directories
    that lead to them.

    Directories in ``exclude_dirs``, files with an excluded suffix or a name matching
    :data:`DEFAULT_EXCLUDE_GLOBS`, and in a git checkout's top every file ``.gitignore``
    ignores are left out. An ``index_paths`` glob whose leading segments match an excluded
    directory's path from ``root`` (``generated/**`` re-includes ``generated``, not
    ``pkg/generated``) re-includes it (VCS metadata excepted). With ``rules``,
    only files matching ``rules.index_paths`` (when given) and none of
    ``rules.exclude_paths`` are kept. An excluded directory is recorded in ``skipped``
    under ``excluded_dir``: in a checkout as the files git lists under it that the rules
    would keep, elsewhere as the directory itself (``generated/``). Links (to files or
    directories) and special files are skipped and recorded (``link``, ``special``), so
    nothing outside ``root`` is read: the tree is walked and its files opened by directory
    handle from ``root``, never by path, so a directory swapped for a link mid-walk is never
    read through. ``root`` must not be a link, and one replaced during the walk raises
    ``ValueError`` (:data:`ROOT_REPLACED`) once the walk ends. Files over ``max_bytes``
    (``too_large``), binary files (``not_text``), text in another encoding (``encoding``)
    text holding a NUL (``nul``) and what could not be opened (``unreadable``) are skipped
    and, given ``skipped``, recorded there by reason. Output is deterministic (sorted) so repeated
    syncs are stable.
    """
    root_path = Path(root)
    try:
        root_fd = os.open(root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ValueError("the sync root is missing or not a directory") from None
    try:
        yield from _walk(
            root_path,
            root_fd,
            exclude_dirs,
            exclude_suffixes,
            max_bytes,
            skipped,
            rules,
            paths,
            reading or FileReading(),
        )
        # The handle kept the walk inside the tree it opened; a root replaced since fails the
        # run (git and the policy read ``root`` by path, so they may have read the new one).
        try:
            now = os.stat(root_path, follow_symlinks=False)
        except FileNotFoundError:
            raise ValueError(ROOT_REPLACED) from None
        if not os.path.samestat(os.fstat(root_fd), now):
            raise ValueError(ROOT_REPLACED)
    finally:
        os.close(root_fd)


def _walk(
    root_path: Path,
    root_fd: int,
    exclude_dirs: Iterable[str],
    exclude_suffixes: Iterable[str],
    max_bytes: int,
    skipped: dict[str, list[str]] | None,
    rules: KnowledgeRules | None,
    paths: Collection[str] | None,
    reading: FileReading,
) -> Iterator[tuple[str, str]]:
    """:func:`iter_source_files`' walk of the directory ``root_fd`` (``root_path``)."""
    exclude_dir_set = frozenset(exclude_dirs)
    exclude_suffix_set = frozenset(s.lower() for s in exclude_suffixes)
    index_paths = rules.index_paths if rules else []
    exclude_paths = rules.exclude_paths if rules else []
    listed = _git_files(root_path)
    tracked = sorted(listed) if listed is not None else None
    # Every directory on the way to one of ``paths`` (``a/b/c.py`` -> ``a``, ``a/b``).
    wanted = (
        None
        if paths is None
        else {p.rsplit("/", n)[0] for p in paths for n in range(1, p.count("/") + 1)}
    )

    # fwalk opens each directory from its parent's handle and skips one whose lstat and
    # opened handle differ (a link swapped in); git's listing above only filters names.
    def unreadable(exc: OSError, path: str | None = None) -> None:
        if skipped is not None and not isinstance(exc, FileNotFoundError):
            skipped.setdefault("unreadable", []).append(path or str(exc.filename))

    for dirpath, dirnames, filenames, dir_fd in os.fwalk(
        ".", dir_fd=root_fd, follow_symlinks=False, onerror=unreadable
    ):
        prefix = "" if dirpath == "." else f"{dirpath[2:]}/"
        kept = []
        for d in sorted(dirnames):
            if wanted is not None and prefix + d not in wanted:
                continue
            try:
                mode = os.stat(d, dir_fd=dir_fd, follow_symlinks=False).st_mode
            except OSError as exc:
                unreadable(exc, prefix + d)
                continue
            if not stat.S_ISDIR(mode):  # a link to a directory is never walked
                if skipped is not None and (listed is None or prefix + d in listed):
                    skipped.setdefault(_not_regular(mode), []).append(prefix + d)
                continue
            # Re-included only when a glob, cut after a segment naming ``d``, matches
            # the directory's path from the root, not ``d`` at any depth (#589).
            if d not in exclude_dir_set or (
                d not in _VCS_DIRS
                and any(
                    fnmatch.fnmatch(prefix + d, "/".join(parts[: i + 1]))
                    for parts in (glob.split("/") for glob in index_paths)
                    for i, part in enumerate(parts)
                    if part == d
                )
            ):
                kept.append(d)
            elif skipped is not None:
                left_out = _files_under(prefix + d, tracked, index_paths, exclude_paths)
                skipped.setdefault("excluded_dir", []).extend(left_out)
        dirnames[:] = kept
        for filename in sorted(filenames):
            picture = is_picture(filename)
            if (
                Path(filename).suffix.lower() in exclude_suffix_set
                and not (picture and reading.scans)
            ) or any(fnmatch.fnmatch(filename.lower(), glob) for glob in DEFAULT_EXCLUDE_GLOBS):
                continue
            rel_path = prefix + filename
            if (
                (paths is not None and rel_path not in paths)
                or (listed is not None and rel_path not in listed)
                or _ruled_out(rel_path, index_paths, exclude_paths)
            ):
                continue
            try:
                by_reader = readable(filename) and (reading.scans or not picture)
                by_reader = by_reader and not is_recording(filename)  # only added by hand
                limit = MAX_FILE_BYTES if by_reader else max_bytes
                data, reason = _read_at(dir_fd, filename, limit)
            except OSError as exc:
                unreadable(exc, rel_path)
                continue
            text = None
            if reason is None:
                text, reason = reading.read(rel_path, data) if by_reader else decode_text(data)
            if text is not None:
                yield rel_path, text
            elif skipped is not None and reason is not None:
                skipped.setdefault(reason, []).append(rel_path)


def _ruled_out(path: str, index_paths: list[str], exclude_paths: list[str]) -> bool:
    """Whether a repository's ``knowledge_rules`` leave ``path`` out."""
    return (bool(index_paths) and not matches_glob(path, index_paths)) or matches_glob(
        path, exclude_paths
    )


def _files_under(
    rel_dir: str, tracked: list[str] | None, index_paths: list[str], exclude_paths: list[str]
) -> list[str]:
    """What excluding ``rel_dir`` leaves out: the ``tracked`` files under it the rules
    keep, or (outside a checkout, where it is not walked) ``rel_dir/`` itself."""
    under = f"{rel_dir}/"
    if tracked is None:
        return [under]
    found = []
    for path in itertools.islice(tracked, bisect.bisect_left(tracked, under), None):
        if not path.startswith(under):
            break  # sorted: the paths under one directory are contiguous
        if not _ruled_out(path, index_paths, exclude_paths):
            found.append(path)
    return found


def read_repo_files(
    root: str | Path,
    *,
    exclude_dirs: Iterable[str] = DEFAULT_EXCLUDE_DIRS,
    exclude_suffixes: Iterable[str] = DEFAULT_EXCLUDE_SUFFIXES,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    skipped: dict[str, list[str]] | None = None,
    rules: KnowledgeRules | None = None,
) -> dict[str, str]:
    """Read an entire source tree into a ``{relative_path: text}`` mapping."""
    return dict(
        iter_source_files(
            root,
            exclude_dirs=exclude_dirs,
            exclude_suffixes=exclude_suffixes,
            max_bytes=max_bytes,
            skipped=skipped,
            rules=rules,
        )
    )


def _git_files(root: Path) -> set[str] | None:
    """Files under ``root`` git tracks, plus untracked ones the ignore rules keep.

    ``root`` may be a checkout's top or any directory inside one: ``git -C root
    ls-files`` lists only that directory, relative to it, under the enclosing work
    tree's ignore rules. ``None`` when no enclosing directory holds a ``.git``
    (nothing is filtered then). A failing git raises, so ignored files (``.env`` and
    the like) are never indexed because git could not be asked.
    """
    resolved = root.resolve()
    if not any((d / ".git").exists() for d in (resolved, *resolved.parents)):
        return None
    output = _run_git(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    return {path for path in output.split("\0") if path}


#: Why a sync refused its policy file. Fixed text: a sync run's error never quotes the file.
POLICY_NOT_REGULAR = "policy file is not a regular file in the repository"
POLICY_NOT_VALID = "policy file is not valid"


def knowledge_rules(root: Path) -> KnowledgeRules | None:
    """The ``knowledge_rules`` of the policy file in ``root``, ``None`` without one.

    Only that block is validated, so a policy the rest of the schema refuses (one
    without ``repo_id``, say) still scopes the sync. A policy that is a link, or
    whose rules do not parse, raises a ``ValueError`` with a fixed reason.
    """
    try:
        raw = load_policy_mapping(root)
        return KnowledgeRules.model_validate(raw.get("knowledge_rules", {}))
    except FileNotFoundError:
        return None
    except PolicyFileRefused:
        raise ValueError(POLICY_NOT_REGULAR) from None
    except (ValueError, yaml.YAMLError):
        raise ValueError(POLICY_NOT_VALID) from None


#: Most skipped files a sync result lists by path.
SKIPPED_SAMPLE = 20


def _with_skipped(
    result: IndexResult, skipped: Mapping[str, list[str]], paths: Collection[str] | None = None
) -> IndexResult:
    """``result`` reporting the ``skipped`` files (only those in ``paths``, when given)."""
    by_reason = {
        reason: [p for p in found if paths is None or p in paths]
        for reason, found in sorted(skipped.items())
    }
    sample = [f"{p} ({reason})" for reason, found in by_reason.items() for p in found]
    return result.model_copy(
        update={
            "files_skipped": {reason: len(found) for reason, found in by_reason.items() if found},
            "files_skipped_sample": sample[:SKIPPED_SAMPLE],
        }
    )


# --------------------------------------------------------------------------- #
# git diff parsing                                                             #
# --------------------------------------------------------------------------- #

#: A git runner: ``(repo_root, args) -> stdout``. Injectable for hermetic tests.
GitRunner = Callable[[Path, list[str]], str]


def _run_git(root: Path, args: list[str]) -> str:
    """Run ``git -C <root> <args>`` locally and return stdout (no network)."""
    # Fixed argv, no shell; GIT_NO_LAZY_FETCH stops a partial clone fetching
    # missing objects from its promisor remote, so this never touches the network.
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    return proc.stdout


def check_ref(ref: str | None) -> None:
    """Refuse a revision git could read as an option (or one empty or with spaces)."""
    if ref is not None and (not ref or ref.startswith("-") or any(c.isspace() for c in ref)):
        raise ValueError(f"not a git revision: {ref!r}")


def resolve_commit(root: str | Path, ref: str) -> str | None:
    """The commit ``ref`` names in the repository at ``root``, ``None`` when it has none."""
    check_ref(ref)
    args = ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"]
    try:
        return _run_git(Path(root), args).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def checkout_commit(root: str | Path) -> str | None:
    """The commit the files in ``root`` are, ``None`` unless it is a clean checkout's top."""
    if not (Path(root) / ".git").exists():
        return None
    try:
        changed = _run_git(Path(root), ["--no-optional-locks", "status", "--porcelain"])
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return None if changed else resolve_commit(root, "HEAD")


def git_changed_files(
    root: str | Path,
    base_ref: str,
    head_ref: str | None = None,
    *,
    runner: GitRunner = _run_git,
) -> ChangeSet:
    """Parse ``git diff --name-status`` between ``base_ref`` and ``head_ref``.

    Only files under ``root`` are reported, relative to it: ``root`` may be a
    directory inside the checkout. With ``head_ref=None`` the diff is ``base_ref``
    against the working tree (for tracked files). Renames are detected (``-M``) and
    reported as ``(old, new)``; one across ``root``'s edge is an addition or a deletion.
    """
    check_ref(base_ref)
    check_ref(head_ref)
    target = base_ref if head_ref is None else f"{base_ref}..{head_ref}"
    # -z: without it git quotes and escapes names that are not plain ASCII.
    args = ["diff", "--name-status", "-z", "--relative", "-M", "--end-of-options", target]
    return _parse_name_status(runner(Path(root), args))


def _parse_name_status(output: str) -> ChangeSet:
    changes = ChangeSet()
    fields = iter(output.split("\0"))
    for status in fields:
        if not status:  # the empty field after the last NUL
            break
        path = next(fields)
        code = status[:1]
        if code == "A":
            changes.added.append(path)
        elif code in ("M", "T"):
            changes.modified.append(path)
        elif code == "D":
            changes.deleted.append(path)
        elif code == "R":
            changes.renamed.append((path, next(fields)))
        elif code == "C":
            # A copy: the destination is new content to index.
            changes.added.append(next(fields))
    return changes


# Each record opens with a NUL (an empty field), then sha, committer date,
# subject and body; `-z` ends the body with a NUL and NUL-terminates every
# `--name-only` path. No message or path can contain a NUL, so no body or
# path can forge a record.
_LOG_FORMAT = "%x00%H%x00%cI%x00%s%x00%b"
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def git_log(
    root: str | Path,
    rev: str,
    *,
    max_count: int | None = None,
    runner: GitRunner = _run_git,
) -> Iterator[CommitRecord]:
    """Commits reachable from ``rev`` (newest first) with the paths each touched.

    Local ``git log -z --name-only`` with a fixed format; no network. A record
    that does not parse (or has an invalid date) is skipped and counted in a
    warning, never fatal.
    """
    if rev.startswith("-"):
        raise ValueError(f"not a revision: {rev!r}")
    limit = [f"--max-count={max_count}"] if max_count is not None else []
    output = runner(
        Path(root),
        [
            "log",
            "-z",
            "--no-show-signature",
            "--no-renames",
            "--name-only",
            f"--format={_LOG_FORMAT}",
            *limit,
            "--end-of-options",
            rev,
            "--",
        ],
    )
    fields = output.split("\0")
    skipped = 0
    i = 1  # fields[0] is the empty field before the first record's NUL
    while i + 3 < len(fields):
        sha, date, subject, body = fields[i : i + 4]
        i += 4
        paths: list[str] = []
        while i < len(fields) and fields[i]:
            # git puts a newline between a record's body and its first path.
            paths.append(fields[i] if paths else fields[i].removeprefix("\n"))
            i += 1
        i += 1  # the empty field that opens the next record
        try:
            if not _SHA_RE.fullmatch(sha):
                raise ValueError(sha)
            committed_at = datetime.fromisoformat(date)
        except ValueError:
            skipped += 1
            continue
        yield CommitRecord(
            sha=sha,
            committed_at=committed_at,
            subject=subject,
            body=body.strip(),
            paths=tuple(paths),
        )
    if skipped:
        # ``rev`` comes from the caller; without line breaks it cannot forge a log entry.
        shown = rev.replace("\r", "").replace("\n", "")
        _log.warning("git log %s: skipped %d unparseable commit records", shown, skipped)


def commit_limit(config: Mapping[str, Any] | None) -> int | None:
    """``--max-count`` for a REPO source's commit history, ``None`` when not enabled.

    Commit history is opt-in: ``config.commits.enabled`` must be ``true``.
    ``config.commits.max_count`` defaults to :data:`DEFAULT_MAX_COMMITS` and
    is capped at :data:`MAX_COMMITS`.
    """
    commits = (config or {}).get("commits")
    if not isinstance(commits, Mapping) or commits.get("enabled") is not True:
        return None
    count = commits.get("max_count", DEFAULT_MAX_COMMITS)
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"config.commits.max_count must be a positive integer: {count!r}")
    return min(count, MAX_COMMITS)


def _history(root: Path, rev: str, max_count: int | None, redact: Redact) -> list[Chunk]:
    """Commit chunks for ``rev`` when enabled and ``root`` is a git checkout's top."""
    if max_count is None or not (root / ".git").exists():
        return []
    try:
        _run_git(root, ["rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD"])
    except subprocess.CalledProcessError:
        return []  # a repository with no commits yet has no history to index
    records = git_log(root, rev, max_count=max_count)
    return [chunk for record in records for chunk in commit_chunks(record, redact=redact)]


# --------------------------------------------------------------------------- #
# Sync operations                                                              #
# --------------------------------------------------------------------------- #


#: Most files one batch of a sync reads, chunks and writes before the next is read.
SYNC_BATCH_FILES = 200

#: Most characters of file text one batch holds (a batch closes at either limit).
SYNC_BATCH_CHARS = 4_000_000

#: Called after each written batch with the files done so far and the running totals.
SyncProgress = Callable[[int, IndexResult], None]

#: A batch to write: the file paths it reconciles and their chunks.
_Batch = tuple[Collection[str], Sequence[Chunk]]


def _chunk_files(
    files: Mapping[str, str],
    paths: Iterable[str],
    max_chars: int,
    redact: Redact,
    reading: FileReading | None = None,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for path in sorted(paths):
        src = files.get(path)
        if src is None:
            continue
        # Masked whole, before any cut, so no secret is split across chunks unmasked.
        file_chunks = chunk_file(path, redact(src), max_chars=max_chars)
        chunks.extend(reading.marked(path, file_chunks) if reading else file_chunks)
        chunks.extend(symbol_chunks(file_chunks))
    return chunks


def _file_batches(
    files: Iterable[tuple[str, str]],
    max_chars: int,
    redact: Redact,
    reading: FileReading | None = None,
) -> Iterator[_Batch]:
    """Chunk ``files`` a batch at a time, so only one batch's text is held at once."""
    batch: dict[str, str] = {}
    size = 0
    for path, text in files:
        batch[path] = text
        size += len(text)
        if len(batch) >= SYNC_BATCH_FILES or size >= SYNC_BATCH_CHARS:
            yield list(batch), _chunk_files(batch, batch, max_chars, redact, reading)
            batch, size = {}, 0
    if batch:
        yield list(batch), _chunk_files(batch, batch, max_chars, redact, reading)


def full_sync(
    store: SyncStore,
    source_id: str,
    files: Mapping[str, str],
    *,
    prune: bool = True,
    max_chars: int = DEFAULT_MAX_CHARS,
    extra: Sequence[Chunk] = (),
) -> IndexResult:
    """Full sync: chunk + index every file, then drop stale and vanished chunks.

    New chunks are written before any old chunk of a file is deleted, so a
    re-chunk (a changed file, or every file after a chunker change) never
    leaves the source without chunks. Idempotent: unchanged chunks are
    skipped (path and content-hash dedup in the store), so re-running with no file
    changes indexes and deletes nothing. ``extra`` chunks (commit history)
    are reconciled with the files' own, path by path.
    """
    redact = redactor(store, source_id)
    batches = _file_batches(files.items(), max_chars, redact)
    return _reconcile(store, source_id, _then(batches, extra, redact), prune=prune)


def _then(batches: Iterable[_Batch], extra: Sequence[Chunk], redact: Redact) -> Iterator[_Batch]:
    """``batches``, then ``extra`` (commit history) as a batch of its own.

    File text is masked whole before it is chunked (:func:`_chunk_files`), and
    tracker and commit text before it is packed (:mod:`scf_knowledge.tracker`).
    ``extra`` may come from a caller, so its chunks are masked again here: nothing
    unredacted is stored, served or sent to an embedding provider.
    """
    yield from batches
    if extra:
        yield (), redacted_chunks(extra, redact)


#: The error of a pruning sync that read nothing for a source with chunks: it deletes nothing.
EMPTY_SYNC_REFUSED = (
    "the sync read no files, so the source's indexed chunks were kept: check the root "
    "and the knowledge_rules (a missing mount reads as empty)"
)


def _reconcile(
    store: SyncStore,
    source_id: str,
    batches: Iterable[_Batch],
    *,
    prune: bool,
    expected: Collection[str] = (),
    removed: Collection[str] = (),
    replaced_as_updated: bool = False,
    progress: SyncProgress | None = None,
    skipped_files: Mapping[str, Collection[str]] | None = None,
    kept: Collection[str] = (),
) -> IndexResult:
    """Write each batch's chunks, then drop the stale chunks at its paths; at the end
    drop the chunks of ``expected`` paths no batch held, of ``removed`` paths and,
    with ``prune``, of every path no batch held. A batch whose write failed keeps
    its old chunks, and nothing is deleted at the end.

    Each batch commits on its own, so the source never waits on one transaction
    holding the whole tree. Stale chunks of a rewritten path count as ``deleted``
    (``updated`` with ``replaced_as_updated``); chunks of removed and orphaned
    paths as ``deleted``.

    A document whose path is dropped at the end is gone from the source, unless it is one
    of ``skipped_files`` (filled while the batches are read): those are still there.
    So are those of ``kept`` (filled then too), and their chunks stay as they are.
    """
    indexed = updated = skipped = replaced = deleted = files = 0
    seen: set[str] = set()

    def totals(errors: list[str]) -> IndexResult:
        rewritten, gone = (replaced, deleted) if replaced_as_updated else (0, deleted + replaced)
        return IndexResult(
            source_id=str(source_id),
            indexed=indexed,
            updated=updated + rewritten,
            deleted=gone,
            skipped=skipped,
            errors=errors,
        )

    def drop(paths: set[str]) -> int:
        # shortcut: one unreadable file or directory hides what else is gone; name what is
        # under it once that happens often.
        skips = skipped_files or {}
        if "unreadable" not in skips:
            documents_gone(store, source_id, paths.difference(*skips.values()))
        return store.delete_source_paths(source_id, paths)

    errors: list[str] = []
    try:
        for paths, chunks in batches:
            written = store.index(source_id, list(chunks))
            indexed += written.indexed
            updated += written.updated
            skipped += written.skipped
            current: dict[str, set[str]] = {path: set() for path in paths}
            for chunk in chunks:
                content_hash = (
                    chunk.content_hash or hashlib.sha256(chunk.content.encode()).hexdigest()
                )
                current.setdefault(chunk.path or "", set()).add(content_hash)
            if written.errors:
                # Some new chunks were not written: deleting the old ones now could
                # leave a file with none. The next sync retries them.
                errors += written.errors
            else:
                replaced += store.delete_stale(source_id, current)
            seen.update(current)
            files += len(paths)
            if progress is not None:
                progress(files, totals(errors))
        if errors:
            return totals(errors)  # nothing else is deleted after a write failed

        seen.update(kept)
        # Changed paths no batch held (no longer readable) keep no chunks.
        missing = set(expected) - seen
        if missing:
            replaced += store.delete_stale(source_id, dict.fromkeys(missing, ()))
        gone = set(removed) - seen - set(expected)
        deleted = drop(gone) if gone else 0
        if prune:
            orphans = store.source_paths(source_id) - seen
            if orphans and not seen:
                # An unmounted volume or a wrong root reads as empty: never wipe on that alone.
                return totals([EMPTY_SYNC_REFUSED])
            if orphans:
                deleted += drop(orphans)
        # After pruning, so a vanished file's text is never sent to the provider.
        embedded, backlog_errors = embed_backlog(store, source_id)
        updated += embedded
        return totals(backlog_errors)
    finally:
        refresh_counts(store, source_id)


def incremental_sync(
    store: SyncStore,
    source_id: str,
    files: Mapping[str, str],
    changes: ChangeSet,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    extra: Sequence[Chunk] = (),
) -> IndexResult:
    """Incremental sync: re-index only ``changes``; leave everything else alone.

    ``files`` must supply current content for every changed path. Modified files
    have their old chunks replaced (counted in ``updated``); deleted / renamed-away
    files have their chunks removed (counted in ``deleted``). ``extra`` chunks
    (the new commits) are only added. A changed file's new chunks are written
    before its old ones are deleted, so a failed write leaves the old ones.
    """
    changed = changes.changed_paths
    read = ((path, files[path]) for path in sorted(changed) if path in files)
    redact = redactor(store, source_id)
    return _incremental(store, source_id, read, changes, max_chars, extra, None, redact)


def _incremental(
    store: SyncStore,
    source_id: str,
    files: Iterable[tuple[str, str]],
    changes: ChangeSet,
    max_chars: int,
    extra: Sequence[Chunk],
    progress: SyncProgress | None,
    redact: Redact,
    skipped: Mapping[str, Collection[str]] | None = None,
    reading: FileReading | None = None,
) -> IndexResult:
    return _reconcile(
        store,
        source_id,
        _then(_file_batches(files, max_chars, redact, reading), extra, redact),
        prune=False,
        expected=changes.changed_paths,
        removed=changes.removed_paths,
        replaced_as_updated=True,
        progress=progress,
        skipped_files=skipped,
        kept=reading.kept if reading else (),
    )


def sync_source(
    store: SyncStore,
    source_id: str,
    root: str | Path,
    *,
    mode: SyncMode = SyncMode.FULL,
    base_ref: str | None = None,
    head_ref: str | None = None,
    prune: bool = True,
    max_commits: int | None = None,
    progress: SyncProgress | None = None,
    retry_slow: bool = False,
) -> IndexResult:
    """Drive a sync from a checked-out repository ``root``.

    * ``FULL`` / ``SYNC_AND_INDEX``: stream the whole tree, a batch at a time,
      reconciling it as :func:`full_sync` does.
    * ``INCREMENTAL``: diff ``base_ref``..``head_ref`` with git, then read and
      re-index only the changed files, as :func:`incremental_sync` does.

    Files are read, chunked and written :data:`SYNC_BATCH_FILES` at a time, so
    memory holds one batch's text and chunks, not the tree's. ``progress`` is
    called after each batch. With ``max_commits`` (see :func:`commit_limit`) and
    ``root`` a git checkout, up to that many commits (of ``HEAD`` on a full sync,
    ``base_ref..head_ref`` on an incremental one) are indexed too. ``retry_slow`` asks
    the file reader again for what took too long before.
    """
    check_ref(base_ref)
    check_ref(head_ref)
    root = Path(root)
    if not root.is_dir():  # a missing root would read as empty and prune the index
        raise ValueError("the sync root is missing or not a directory")
    skipped: dict[str, list[str]] = {}
    rules = knowledge_rules(root)
    redact = redactor(store, source_id)
    reading = FileReading(store, source_id, retry_slow=retry_slow)
    if mode in (SyncMode.FULL, SyncMode.SYNC_AND_INDEX):
        history = _history(root, "HEAD", max_commits, redact)
        files = iter_source_files(root, skipped=skipped, rules=rules, reading=reading)
        batches = _file_batches(files, DEFAULT_MAX_CHARS, redact, reading)
        result = _reconcile(
            store,
            source_id,
            _then(batches, history, redact),
            prune=prune,
            progress=progress,
            skipped_files=skipped,
            kept=reading.kept,
        )
        reading.done()
        _forget_ruled_out(store, source_id, rules, result)
        return _with_skipped(result, skipped)

    if mode == SyncMode.INCREMENTAL:
        if not base_ref:
            raise ValueError("incremental sync requires a base_ref (the git ref to diff from)")
        changes = git_changed_files(root, base_ref, head_ref)
        history = _history(root, f"{base_ref}..{head_ref or 'HEAD'}", max_commits, redact)
        changed = changes.changed_paths
        files = iter_source_files(
            root, skipped=skipped, rules=rules, paths=changed, reading=reading
        )
        result = _incremental(
            store,
            source_id,
            files,
            changes,
            DEFAULT_MAX_CHARS,
            history,
            progress,
            redact,
            skipped,
            reading,
        )
        reading.done(changed | changes.removed_paths)
        _forget_ruled_out(store, source_id, rules, result)
        return _with_skipped(result, skipped, changed)

    raise ValueError(f"unsupported sync mode for filesystem source: {mode}")


def _forget_ruled_out(
    store: object, source_id: str, rules: KnowledgeRules | None, result: IndexResult
) -> None:
    """Nobody expects a path they excluded to be found at a past date for another year."""
    if rules is None or result.errors or not isinstance(store, PastStore):
        return
    index_paths, exclude_paths = rules.index_paths, rules.exclude_paths
    if index_paths or exclude_paths:
        store.forget_past(source_id, lambda path: _ruled_out(path, index_paths, exclude_paths))


# --------------------------------------------------------------------------- #
# Tracker sync (spec J §2.3)                                                   #
# --------------------------------------------------------------------------- #


class PageClient(Protocol):
    """The paginated read tracker sync needs (``scf_integrations.GitHubClient``)."""

    def iter_pages(
        self, repo: str, path: str, params: Mapping[str, str] | None = None
    ) -> Iterator[dict[str, Any]]: ...


# `owner/repo` as GitHub allows them; never `..`, so the uri cannot reach another endpoint.
_GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9_.-]+")
_ITEMS = {"state": "all", "sort": "created", "direction": "asc", "per_page": "100"}
_COMMENTS = {"sort": "created", "direction": "asc", "per_page": "100"}


def is_tracker_source(source: KnowledgeSource) -> bool:
    """Whether ``source`` is a GitHub tracker (``kind=URL``, ``config.tracker == "github"``)."""
    tracker = (source.config or {}).get("tracker")
    return source.kind == KnowledgeSourceKind.URL and tracker == "github"


# --------------------------------------------------------------------------- #
# Freshness (one rule for the MCP index status and the knowledge page)         #
# --------------------------------------------------------------------------- #

#: The freshness SLA of an MCP source that sets none of its own.
DEFAULT_MCP_FRESHNESS_SLA_MINUTES = 30


def freshness_sla_minutes(source: KnowledgeSource) -> int | None:
    """The SLA ``source`` is held to: its own, else 30 minutes for an MCP
    source, else none (a non-MCP source is stale only past an explicit SLA)."""
    if source.kind == KnowledgeSourceKind.MCP:
        return source.freshness_sla_minutes or DEFAULT_MCP_FRESHNESS_SLA_MINUTES
    return source.freshness_sla_minutes


def is_stale(source: KnowledgeSource, now: datetime) -> bool:
    """Whether ``source`` is past its SLA (never synced counts); no SLA, never stale."""
    sla = freshness_sla_minutes(source)
    if sla is None:
        return False
    last = source.last_synced_at
    if last is None:
        return True
    if last.tzinfo is None:  # stored as naive UTC
        last = last.replace(tzinfo=UTC)
    return (now - last).total_seconds() > sla * 60


def tracker_repo(uri: str) -> str:
    """``owner/repo`` from a tracker source's ``https://github.com/<owner>/<repo>`` uri."""
    repo = uri.removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not _GITHUB_REPO_RE.fullmatch(repo):
        raise ValueError(f"tracker uri is not https://github.com/<owner>/<repo>: {uri!r}")
    return repo


def _by_number(items: Iterable[Mapping[str, Any]], url_key: str) -> dict[int, list[Any]]:
    """Group comments by the issue / PR number that ends their ``url_key``."""
    grouped: dict[int, list[Any]] = defaultdict(list)
    for item in items:
        grouped[int(str(item[url_key]).rsplit("/", 1)[1])].append(item)
    return grouped


def sync_tracker(
    store: SyncStore,
    source: KnowledgeSource,
    client: PageClient,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> IndexResult:
    """Full sync of a ``KnowledgeSource(kind=URL, config={"tracker": "github"})``.

    Reads the repository named by ``source.uri`` through ``client`` in four
    repo-wide listings (issues, pull requests, conversation comments, review
    comments), maps each issue and PR with :mod:`scf_knowledge.tracker`
    (``issues/<n>``, ``pulls/<n>``) and reconciles them like a full file sync:
    unchanged items are skipped by content hash, an edited item's old pieces
    are replaced after its new ones are written, and a vanished item is pruned.
    Every listing is read before anything is written, so a failed or
    over-long listing changes nothing.
    """
    if not is_tracker_source(source):
        raise ValueError("tracker sync needs a URL source with config.tracker == 'github'")
    repo = tracker_repo(source.uri)
    comments = _by_number(client.iter_pages(repo, "issues/comments", _COMMENTS), "issue_url")
    reviews = _by_number(client.iter_pages(repo, "pulls/comments", _COMMENTS), "pull_request_url")
    redact = redactor(store, str(source.id))
    chunks: list[Chunk] = []
    for issue in client.iter_pages(repo, "issues", _ITEMS):
        if "pull_request" not in issue:  # the issues listing includes PRs
            chunks += issue_chunks(
                issue, comments[issue["number"]], max_chars=max_chars, redact=redact
            )
    for pull in client.iter_pages(repo, "pulls", _ITEMS):
        number = pull["number"]
        chunks += pull_chunks(
            pull, comments[number], reviews[number], max_chars=max_chars, redact=redact
        )
    return _reconcile(store, str(source.id), _then((), chunks, redact), prune=True)
