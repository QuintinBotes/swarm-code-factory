"""Tests for ``scf_knowledge.sync`` (plan Task 1.4, RAG spine).

Task 1.4 adds the two *sync modes* on top of the Task 1.2 stores:

* **full sync** — (re)chunk and index every file of a source, idempotent by
  content hash, pruning chunks whose file no longer exists;
* **incremental sync** — given a git diff, (re)index *only* the changed files,
  delete the chunks of removed/renamed-away files, and never touch the rest.

The headline behaviours proved here:
- a full sync indexes one-or-more chunks per file and is idempotent on re-run;
- an incremental re-index touches **only** the changed files (every other file's
  chunk rows are byte-for-byte the same row ids afterwards);
- ``git_changed_files`` parses a *real* ``git diff --name-status`` against a
  throwaway repository (added / modified / deleted / renamed), with no network.

In-memory SQLite and a local throwaway git repo in ``tmp_path``, no network. The
tests marked ``on_both_databases`` also run on Postgres, and skip without one.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import Chunk, IndexResult, KnowledgeScope
from scf_contracts.enums import ChunkType, SyncMode
from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace, WorldDocument
from scf_db.session import create_session_factory
from scf_knowledge import sync as sync_module
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_knowledge.stores import PgVectorStore
from scf_knowledge.sync import (
    DEFAULT_MAX_COMMITS,
    MAX_COMMITS,
    ChangeSet,
    OutsideSyncRootError,
    commit_limit,
    full_sync,
    git_changed_files,
    git_log,
    incremental_sync,
    iter_source_files,
    read_repo_files,
    resolve_sync_root,
    sync_source,
    sync_tracker,
)

# A small synthetic repo: each value is distinct so re-chunking is observable.
CORPUS: dict[str, str] = {
    "db/pool.py": "def connect_postgres():\n    return open_pool('psycopg')\n",
    "auth/jwt.py": "def validate_jwt(token):\n    return verify(token)\n",
    "search/rrf.py": "def compute_rrf_score(rankings):\n    return fuse(rankings)\n",
    "README.md": "# App\n\nThe application service.\n",
}


# --------------------------------------------------------------------------- #
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #


SQLITE = "sqlite_database"
#: The test runs once on SQLite and once on Postgres.
on_both_databases = pytest.mark.parametrize(
    "session_factory", [SQLITE, "pg_database"], indirect=True, ids=["sqlite", "postgres"]
)


@pytest.fixture
def session_factory(request: pytest.FixtureRequest) -> sessionmaker[Session]:
    return create_session_factory(request.getfixturevalue(getattr(request, "param", SQLITE)))


@pytest.fixture
def workspace_id(session_factory: sessionmaker[Session]) -> uuid.UUID:
    with session_factory() as session:
        workspace = Workspace(name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        ws_id = workspace.id
        session.commit()
    return ws_id


@pytest.fixture
def source_id(session_factory: sessionmaker[Session], workspace_id: uuid.UUID) -> uuid.UUID:
    with session_factory() as session:
        source = KnowledgeSource(
            workspace_id=workspace_id, kind="repo", name="app", uri="github.com/org/app"
        )
        session.add(source)
        session.flush()
        src_id = source.id
        session.commit()
    return src_id


@pytest.fixture
def store(session_factory: sessionmaker[Session]) -> PgVectorStore:
    return PgVectorStore(session_factory, DeterministicEmbeddingClient())


def _rows_by_path(
    session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> dict[str, list[tuple[uuid.UUID, str]]]:
    """Map ``path -> [(row_id, content_hash), ...]`` for a source."""
    out: dict[str, list[tuple[uuid.UUID, str]]] = {}
    with session_factory() as session:
        rows = session.scalars(
            select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == source_id)
        )
        for row in rows:
            out.setdefault(row.path or "", []).append((row.id, row.content_hash))
    return out


# --------------------------------------------------------------------------- #
# Store deletion / introspection helpers (foundation for incremental sync)     #
# --------------------------------------------------------------------------- #


def test_store_source_paths_lists_indexed_paths(store: PgVectorStore, source_id: uuid.UUID) -> None:
    full_sync(store, str(source_id), CORPUS)
    assert store.source_paths(str(source_id)) == set(CORPUS)


def test_store_delete_source_paths_removes_only_those_paths(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    deleted = store.delete_source_paths(str(source_id), ["auth/jwt.py"])
    assert deleted >= 1
    remaining = set(_rows_by_path(session_factory, source_id))
    assert "auth/jwt.py" not in remaining
    assert "db/pool.py" in remaining


# --------------------------------------------------------------------------- #
# Full sync                                                                    #
# --------------------------------------------------------------------------- #


def test_full_sync_indexes_all_files(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    result = full_sync(store, str(source_id), CORPUS)
    assert result.indexed >= len(CORPUS)
    assert set(_rows_by_path(session_factory, source_id)) == set(CORPUS)


@on_both_databases
def test_full_sync_is_idempotent(store: PgVectorStore, source_id: uuid.UUID) -> None:
    first = full_sync(store, str(source_id), CORPUS)
    second = full_sync(store, str(source_id), CORPUS)
    assert second.indexed == 0
    assert second.skipped == first.indexed
    assert second.deleted == 0


def test_full_sync_prunes_files_that_disappeared(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    smaller = {k: v for k, v in CORPUS.items() if k != "auth/jwt.py"}

    result = full_sync(store, str(source_id), smaller)

    assert result.deleted >= 1
    assert "auth/jwt.py" not in _rows_by_path(session_factory, source_id)


def test_full_sync_without_prune_keeps_orphans(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    smaller = {k: v for k, v in CORPUS.items() if k != "auth/jwt.py"}

    result = full_sync(store, str(source_id), smaller, prune=False)

    assert result.deleted == 0
    assert "auth/jwt.py" in _rows_by_path(session_factory, source_id)


def _stored_counts(
    session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> tuple[int, int, int]:
    with session_factory() as session:
        source = session.get(KnowledgeSource, source_id)
        assert source is not None
        assert (source.newest_chunk_at is None) == (source.chunk_count == 0)
        return source.chunk_count, source.embedded_chunk_count, source.file_count


def test_a_sync_stores_the_source_counts_when_it_ends(
    store: PgVectorStore, source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    """#675: after a full, a pruning and an incremental sync, and one that failed midway."""

    def rows() -> tuple[int, int, int]:
        with session_factory() as session:
            found = list(session.scalars(select(RetrievalChunk)))
        return (
            len(found),
            sum(row.embedding is not None for row in found),
            len({row.path for row in found}),
        )

    assert _stored_counts(session_factory, source_id) == (0, 0, 0)
    full_sync(store, str(source_id), CORPUS)
    assert _stored_counts(session_factory, source_id) == rows()
    assert rows()[2] == len(CORPUS)

    full_sync(store, str(source_id), {"README.md": CORPUS["README.md"]})
    assert _stored_counts(session_factory, source_id) == rows()
    assert rows()[2] == 1

    incremental_sync(store, str(source_id), CORPUS, ChangeSet(added=["auth/jwt.py"]))
    assert _stored_counts(session_factory, source_id) == rows()
    assert rows()[2] == 2

    class _Unreadable(dict[str, str]):
        def items(self) -> Any:
            yield from ((f"f{n}.py", f"f{n} = {n}\n") for n in range(sync_module.SYNC_BATCH_FILES))
            raise RuntimeError("the disk went away")

    with pytest.raises(RuntimeError, match="the disk went away"):
        full_sync(store, str(source_id), _Unreadable())
    assert _stored_counts(session_factory, source_id) == rows()
    assert rows()[2] > 2


def test_a_failed_count_refresh_never_fails_the_sync(
    store: PgVectorStore, source_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(source_id: str) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "refresh_counts", refuse)
    result = full_sync(store, str(source_id), CORPUS)
    assert result.indexed > 0 and result.errors == []


class _WatchedStore(PgVectorStore):
    """Records the source's chunk contents at the moment of every deletion."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        super().__init__(session_factory, None)
        self._factory = session_factory
        self.seen_at_delete: list[set[str]] = []

    def _contents(self) -> set[str]:
        with self._factory() as session:
            return set(session.scalars(select(RetrievalChunk.content)))

    def delete_stale(self, source_id, current):  # type: ignore[no-untyped-def]
        self.seen_at_delete.append(self._contents())
        return super().delete_stale(source_id, current)

    def delete_source_paths(self, source_id, paths):  # type: ignore[no-untyped-def]
        self.seen_at_delete.append(self._contents())
        return super().delete_source_paths(source_id, paths)


@on_both_databases
def test_resync_after_chunker_change_replaces_old_chunks_without_a_gap(
    session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> None:
    # The index as the pre-D-a paragraph chunker left it: no breadcrumb lines.
    store = _WatchedStore(session_factory)
    docs = {"docs/guide.md": "# Guide\n\nFirst paragraph.\n\nSecond paragraph.\n"}
    old = [
        Chunk(content=text, chunk_type=ChunkType.MARKDOWN, path="docs/guide.md")
        for text in ("# Guide", "First paragraph.", "Second paragraph.")
    ]
    store.index(str(source_id), old)

    result = full_sync(store, str(source_id), docs)

    new_content = "docs/guide.md › Guide\n# Guide\n\nFirst paragraph.\n\nSecond paragraph."  # noqa: RUF001
    assert store._contents() == {new_content}
    assert (result.indexed, result.deleted) == (1, 3)
    # Every deletion happened with the new chunk already written.
    assert store.seen_at_delete
    assert all(new_content in seen for seen in store.seen_at_delete)
    # The next sync writes and deletes nothing.
    again = full_sync(store, str(source_id), docs)
    assert (again.indexed, again.deleted) == (0, 0)


@on_both_databases
def test_full_sync_replaces_a_changed_files_stale_chunks(
    store: PgVectorStore, source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    full_sync(store, str(source_id), CORPUS)
    changed = {**CORPUS, "auth/jwt.py": "def validate_jwt(token):\n    return verify_v2(token)\n"}
    full_sync(store, str(source_id), changed)
    with session_factory() as session:
        jwt = list(
            session.scalars(
                select(RetrievalChunk.content).where(RetrievalChunk.path == "auth/jwt.py")
            )
        )
    assert all("verify(token)" not in text for text in jwt)
    assert any("verify_v2(token)" in text for text in jwt)


# --------------------------------------------------------------------------- #
# Incremental sync — the headline "touches only changed files" property        #
# --------------------------------------------------------------------------- #


@on_both_databases
def test_incremental_sync_touches_only_modified_file(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    before = _rows_by_path(session_factory, source_id)

    updated = dict(CORPUS)
    updated["auth/jwt.py"] = "def validate_jwt(token):\n    return verify_v2(token)\n"
    changes = ChangeSet(modified=["auth/jwt.py"])

    result = incremental_sync(store, str(source_id), updated, changes)
    after = _rows_by_path(session_factory, source_id)

    # The modified file was re-chunked: its rows changed identity / hash.
    assert after["auth/jwt.py"] != before["auth/jwt.py"]
    assert result.indexed >= 1
    assert result.updated >= 1
    # Every other file is byte-for-byte the same rows (untouched).
    for path in CORPUS:
        if path != "auth/jwt.py":
            assert after[path] == before[path], f"{path} was unexpectedly touched"


def test_incremental_sync_adds_new_file(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    before = _rows_by_path(session_factory, source_id)

    files = dict(CORPUS)
    files["infra/k8s.py"] = "def schedule_pod():\n    return scheduler.run()\n"
    changes = ChangeSet(added=["infra/k8s.py"])

    result = incremental_sync(store, str(source_id), files, changes)
    after = _rows_by_path(session_factory, source_id)

    assert "infra/k8s.py" in after
    assert result.indexed >= 1
    for path in CORPUS:
        assert after[path] == before[path]


def test_incremental_sync_deletes_removed_file(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)
    changes = ChangeSet(deleted=["search/rrf.py"])

    result = incremental_sync(store, str(source_id), CORPUS, changes)
    after = _rows_by_path(session_factory, source_id)

    assert "search/rrf.py" not in after
    assert result.deleted >= 1


def test_incremental_sync_handles_rename(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    full_sync(store, str(source_id), CORPUS)

    files = {k: v for k, v in CORPUS.items() if k != "search/rrf.py"}
    files["search/fusion.py"] = CORPUS["search/rrf.py"]
    changes = ChangeSet(renamed=[("search/rrf.py", "search/fusion.py")])

    result = incremental_sync(store, str(source_id), files, changes)
    after = _rows_by_path(session_factory, source_id)

    assert "search/rrf.py" not in after
    assert "search/fusion.py" in after
    assert result.deleted >= 1
    assert result.indexed >= 1


@on_both_databases
def test_incremental_sync_no_changes_is_noop(store: PgVectorStore, source_id: uuid.UUID) -> None:
    full_sync(store, str(source_id), CORPUS)
    result = incremental_sync(store, str(source_id), CORPUS, ChangeSet())
    assert result.indexed == 0
    assert result.deleted == 0
    assert result.updated == 0


def test_incremental_result_still_searchable(store: PgVectorStore, source_id: uuid.UUID) -> None:
    full_sync(store, str(source_id), CORPUS)
    updated = dict(CORPUS)
    updated["auth/jwt.py"] = "def validate_jwt(token):\n    return verify_audience(token)\n"
    incremental_sync(store, str(source_id), updated, ChangeSet(modified=["auth/jwt.py"]))

    hits = store.search("verify_audience", KnowledgeScope(), k=3)
    assert any(h.path == "auth/jwt.py" for h in hits)


# --------------------------------------------------------------------------- #
# ChangeSet helpers                                                            #
# --------------------------------------------------------------------------- #


def test_changeset_partitions_paths() -> None:
    changes = ChangeSet(
        added=["a.py"],
        modified=["b.py"],
        deleted=["c.py"],
        renamed=[("old.py", "new.py")],
    )
    assert changes.changed_paths == {"a.py", "b.py", "new.py"}
    assert changes.removed_paths == {"c.py", "old.py"}
    assert not changes.is_empty
    assert ChangeSet().is_empty


# --------------------------------------------------------------------------- #
# Filesystem walking                                                           #
# --------------------------------------------------------------------------- #


def test_iter_source_files_skips_excluded(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "docs.md").write_text("# Docs\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")  # a real .git: its metadata is never indexed
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n")

    found = dict(iter_source_files(tmp_path))

    assert set(found) == {"src/app.py", "docs.md"}
    assert found["src/app.py"] == "print('hi')\n"


def test_iter_source_files_never_follows_a_link_out_of_the_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "dir").mkdir(parents=True)
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    (outside / "dir" / "inner.py").write_text("inner = 1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "secret.txt").symlink_to(outside / "secret.txt")
    (repo / "linked").symlink_to(outside / "dir", target_is_directory=True)

    assert dict(iter_source_files(repo)) == {"a.py": "a = 1\n"}


def test_links_and_special_files_are_counted_as_skipped(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path
) -> None:
    """#672: a link (to a file or a directory) or a FIFO is skipped and recorded."""
    outside = tmp_path / "outside"
    (outside / "dir").mkdir(parents=True)
    (outside / "f.py").write_text("f = 1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "pkg" / "f.py").symlink_to(outside / "f.py")
    (repo / "linked").symlink_to(outside / "dir", target_is_directory=True)
    os.mkfifo(repo / "pipe")

    skipped: dict[str, list[str]] = {}
    assert dict(iter_source_files(repo, skipped=skipped)) == {"a.py": "a = 1\n"}
    assert skipped == {"link": ["linked", "pkg/f.py"], "special": ["pipe"]}

    result = sync_source(store, str(source_id), repo, mode=SyncMode.FULL)
    assert result.files_skipped == {"link": 2, "special": 1}
    assert "pkg/f.py (link)" in result.files_skipped_sample


def test_a_byte_order_mark_is_not_part_of_a_files_text(tmp_path: Path) -> None:
    (tmp_path / "a.cs").write_bytes(b"\xef\xbb\xbfclass A {}\n")
    assert dict(iter_source_files(tmp_path)) == {"a.cs": "class A {}\n"}


def _swap_on_read(monkeypatch: pytest.MonkeyPatch, trigger: bytes, swap: Any) -> None:
    """Run ``swap`` once, while the walk reads the file whose bytes are ``trigger``."""
    decode = sync_module.decode_text

    def hooked(data: bytes) -> tuple[str | None, str | None]:
        if data == trigger and not getattr(hooked, "done", False):
            hooked.done = True  # type: ignore[attr-defined]
            swap()
        return decode(data)

    monkeypatch.setattr(sync_module, "decode_text", hooked)


def _swap_for_link(path: Path, target: Path) -> None:
    """Move the directory ``path`` aside and put a link to ``target`` in its place."""
    path.rename(path.with_name(path.name + ".moved"))
    path.symlink_to(target, target_is_directory=True)


@pytest.fixture
def swap_tree(tmp_path: Path) -> tuple[Path, Path]:
    """``repo`` and a sibling ``outside`` holding the same layout with other text."""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    for base, text in ((repo, "inside"), (outside, "outside")):
        for rel in ("pkg/sub/c.py", "pkg/b.py", "z/d.py"):
            (base / rel).parent.mkdir(parents=True, exist_ok=True)
            (base / rel).write_text(f"{text} = '{rel}'\n", encoding="utf-8")
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    return repo, outside


def test_a_directory_swapped_for_a_link_mid_walk_is_never_read_through(
    swap_tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, outside = swap_tree

    def swap() -> None:
        _swap_for_link(repo / "pkg", outside / "pkg")  # its sub/ is not walked yet
        _swap_for_link(repo / "z", outside / "z")  # listed in the root, not entered yet

    _swap_on_read(monkeypatch, b"inside = 'pkg/b.py'\n", swap)

    found = dict(iter_source_files(repo))

    # pkg/sub is read from the directory the walk opened, z (now a link) is skipped.
    assert found == {
        "a.py": "a = 1\n",
        "pkg/b.py": "inside = 'pkg/b.py'\n",
        "pkg/sub/c.py": "inside = 'pkg/sub/c.py'\n",
    }


def test_a_root_swapped_for_a_link_mid_sync_fails_the_sync(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    swap_tree: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, outside = swap_tree
    _swap_on_read(monkeypatch, b"a = 1\n", lambda: _swap_for_link(repo, outside))

    with pytest.raises(ValueError, match="the sync root was replaced during the sync"):
        sync_source(store, str(source_id), repo, mode=SyncMode.FULL)

    with session_factory() as session:
        contents = list(session.scalars(select(RetrievalChunk.content)))
    assert not any("outside" in content for content in contents)


def test_a_root_that_is_a_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)

    with pytest.raises(ValueError, match="missing or not a directory"):
        dict(iter_source_files(tmp_path / "link"))


def test_read_repo_files_round_trips(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# b\n", encoding="utf-8")
    assert read_repo_files(tmp_path) == {"a.py": "a = 1\n", "b.md": "# b\n"}


# --------------------------------------------------------------------------- #
# git_changed_files — against a real throwaway repository                      #
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def git_repo(tmp_path: Path) -> Iterator[Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "scf@example.com")
    _git(repo, "config", "user.name", "SCF Test")
    _git(repo, "config", "commit.gpgsign", "false")
    yield repo


def test_git_changed_files_between_two_commits(git_repo: Path) -> None:
    (git_repo / "keep.py").write_text("def keep(): pass\n", encoding="utf-8")
    (git_repo / "drop.py").write_text("def drop(): pass\n", encoding="utf-8")
    (git_repo / "edit.py").write_text("def edit(): return 1\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    (git_repo / "edit.py").write_text("def edit(): return 2\n", encoding="utf-8")
    (git_repo / "drop.py").unlink()
    (git_repo / "new.py").write_text("def new(): pass\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "change")

    changes = git_changed_files(git_repo, "HEAD~1", "HEAD")

    assert "new.py" in changes.added
    assert "edit.py" in changes.modified
    assert "drop.py" in changes.deleted
    assert "keep.py" not in changes.changed_paths


def test_git_changed_files_detects_rename(git_repo: Path) -> None:
    body = "def stable_function_body():\n    return 'x' * 40\n"
    (git_repo / "old_name.py").write_text(body, encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    _git(git_repo, "mv", "old_name.py", "new_name.py")
    _git(git_repo, "commit", "-q", "-m", "rename")

    changes = git_changed_files(git_repo, "HEAD~1", "HEAD")

    assert ("old_name.py", "new_name.py") in changes.renamed
    assert changes.removed_paths == {"old_name.py"}
    assert "new_name.py" in changes.changed_paths


def test_git_changed_files_against_working_tree(git_repo: Path) -> None:
    (git_repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    (git_repo / "a.py").write_text("a = 2\n", encoding="utf-8")

    changes = git_changed_files(git_repo, "HEAD")
    assert "a.py" in changes.modified


# --------------------------------------------------------------------------- #
# sync_source — filesystem + git glue                                          #
# --------------------------------------------------------------------------- #


def test_sync_source_full_reads_filesystem(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Title\n\nbody\n", encoding="utf-8")

    result = sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    assert result.indexed >= 2
    assert set(_rows_by_path(session_factory, source_id)) == {"pkg/mod.py", "README.md"}


def test_sync_source_incremental_reindexes_only_changed(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    (git_repo / "stable.py").write_text("def stable(): return 1\n", encoding="utf-8")
    (git_repo / "churn.py").write_text("def churn(): return 1\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL)
    before = _rows_by_path(session_factory, source_id)

    (git_repo / "churn.py").write_text("def churn(): return 99\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "churn")

    result = sync_source(
        store, str(source_id), git_repo, mode=SyncMode.INCREMENTAL, base_ref="HEAD~1"
    )
    after = _rows_by_path(session_factory, source_id)

    assert result.indexed >= 1
    assert after["stable.py"] == before["stable.py"]
    assert after["churn.py"] != before["churn.py"]


def test_incremental_sync_of_a_subdirectory_reads_the_diff_from_its_root(
    store: PgVectorStore, source_id: uuid.UUID, git_repo: Path
) -> None:
    root = git_repo / "sub"
    root.mkdir()
    for name in ("plain.txt", "edit.txt", "drop.txt", "move_out.txt", "same.txt"):
        (git_repo / name).write_text(f"top {name} before\n", encoding="utf-8")
        (root / name).write_text(f"sub {name} before, a line of its own\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")
    sync_source(store, str(source_id), root)

    (git_repo / "plain.txt").unlink()  # sub/plain.txt stays
    (git_repo / "same.txt").write_text("top changed\n", encoding="utf-8")
    (git_repo / "outside.txt").write_text("added outside\n", encoding="utf-8")
    (root / "edit.txt").write_text("sub edited\n", encoding="utf-8")
    (root / "drop.txt").unlink()
    (root / "new.txt").write_text("added inside\n", encoding="utf-8")
    _git(git_repo, "mv", "sub/move_out.txt", "moved.txt")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "change")

    changes = git_changed_files(root, "HEAD~1", "HEAD")
    assert changes.changed_paths == {"edit.txt", "new.txt"}
    assert changes.removed_paths == {"drop.txt", "move_out.txt"}
    sync_source(store, str(source_id), root, mode=SyncMode.INCREMENTAL, base_ref="HEAD~1")
    assert store.source_paths(str(source_id)) == {"plain.txt", "edit.txt", "same.txt", "new.txt"}


def test_incremental_sync_follows_files_whose_names_git_quotes(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    edited, deleted, old, new = "naïve.txt", "a\tb.txt", 'say "hi".txt', "café\tnew.txt"
    for name in (edited, deleted, old):
        (git_repo / name).write_text(f"{name!r} as first indexed\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")
    sync_source(store, str(source_id), git_repo)
    before = _rows_by_path(session_factory, source_id)
    assert set(before) == {edited, deleted, old}

    (git_repo / edited).write_text("edited since\n", encoding="utf-8")
    (git_repo / deleted).unlink()
    _git(git_repo, "mv", old, new)
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "change")

    assert git_changed_files(git_repo, "HEAD~1", "HEAD").renamed == [(old, new)]
    sync_source(store, str(source_id), git_repo, mode=SyncMode.INCREMENTAL, base_ref="HEAD~1")
    after = _rows_by_path(session_factory, source_id)
    assert set(after) == {edited, new}
    assert after[edited] != before[edited]


def test_sync_source_incremental_requires_base_ref(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="base_ref"):
        sync_source(store, str(source_id), tmp_path, mode=SyncMode.INCREMENTAL)


def _count_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The files a sync opens, recorded as it opens them."""
    opened: list[str] = []
    real = sync_module._read_at

    def recording(dir_fd: int, name: str, max_bytes: int) -> Any:
        opened.append(name)
        return real(dir_fd, name, max_bytes)

    monkeypatch.setattr(sync_module, "_read_at", recording)
    return opened


def test_sync_source_incremental_reads_only_the_changed_files(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(300):
        module = git_repo / f"pkg{i % 10}" / f"m{i}.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text(f"def f{i}(): return {i}\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")
    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL)
    (git_repo / "pkg3" / "m3.py").write_text("def f3(): return -3\n", encoding="utf-8")
    (git_repo / "pkg4" / "new.py").write_text("def new(): return 0\n", encoding="utf-8")
    (git_repo / "pkg5" / "m5.py").unlink()
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "change three files")
    opened = _count_reads(monkeypatch)

    result = sync_source(
        store, str(source_id), git_repo, mode=SyncMode.INCREMENTAL, base_ref="HEAD~1"
    )

    assert sorted(opened) == ["m3.py", "new.py"]
    assert result.indexed >= 2 and result.updated >= 1 and result.deleted >= 1
    rows = _rows_by_path(session_factory, source_id)
    assert "pkg4/new.py" in rows and "pkg5/m5.py" not in rows and "pkg6/m6.py" in rows


def test_a_large_tree_is_read_and_written_a_batch_at_a_time(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = 4 * sync_module.SYNC_BATCH_FILES + 10
    for i in range(files):
        module = tmp_path / f"pkg{i % 30}" / f"m{i}.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text(f"def f{i}():\n    return {i}\n", encoding="utf-8")
    opened = _count_reads(monkeypatch)
    reads_at_write: list[int] = []
    writes: list[set[str | None]] = []
    index = store.index

    def counting_index(src: str, chunks: list[Chunk], **kw: Any) -> Any:
        reads_at_write.append(len(opened))
        writes.append({c.path for c in chunks})
        return index(src, chunks, **kw)

    monkeypatch.setattr(store, "index", counting_index)
    progress: list[int] = []

    result = sync_source(
        store, str(source_id), tmp_path, progress=lambda done, _: progress.append(done)
    )

    batch = sync_module.SYNC_BATCH_FILES
    assert result.errors == [] and len(_rows_by_path(session_factory, source_id)) == files
    # Five writes, each of one batch, and each before the next batch is read.
    assert [len(paths) for paths in writes] == [batch] * 4 + [10]
    assert reads_at_write == [batch, 2 * batch, 3 * batch, 4 * batch, files]
    assert progress == reads_at_write


def test_a_full_syncs_peak_memory_does_not_grow_with_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc

    from scf_contracts.dtos import IndexResult

    class DiscardingStore:
        """Writes nothing, so only the sync's own memory is measured."""

        def index(self, source_id: str, chunks: list[Chunk], **_: Any) -> IndexResult:
            return IndexResult(source_id=source_id, indexed=len(chunks))

        def source_paths(self, source_id: str) -> set[str]:
            return set()

        def delete_source_paths(self, source_id: str, paths: Any) -> int:
            return 0

        def delete_stale(self, source_id: str, current: Any) -> int:
            return 0

    monkeypatch.setattr(sync_module, "SYNC_BATCH_FILES", 20)
    body = "".join(f"# line {n} of a synthetic module\nvalue_{n} = {n}\n" for n in range(100))

    def peak(files: int) -> int:
        root = tmp_path / str(files)
        for i in range(files):
            module = root / f"pkg{i % 10}" / f"m{i}.py"
            module.parent.mkdir(parents=True, exist_ok=True)
            module.write_text(body, encoding="utf-8")
        tracemalloc.start()
        try:
            sync_source(DiscardingStore(), str(uuid.uuid4()), root, mode=SyncMode.FULL)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small, large = peak(100), peak(800)
    # Eight times the files (about 4 MB of text) costs far less than eight times the memory.
    assert large < 2 * small, (small, large)


# --------------------------------------------------------------------------- #
# Commit history (spec J §2.3)                                                 #
# --------------------------------------------------------------------------- #


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_git_log_reads_commits_with_their_paths(git_repo: Path) -> None:
    (git_repo / "docs").mkdir()
    (git_repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (git_repo / "docs" / "caf\u00e9.md").write_text("# Caf\u00e9\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    message = ["-m", "Add a and docs (#3)", "-m", "Why: a test.\n\nSecond para."]
    _git(git_repo, "commit", "-q", *message)
    first = _head(git_repo)
    (git_repo / "a.py").write_text("a = 2\n", encoding="utf-8")
    _git(git_repo, "commit", "-q", "-am", "Bump a")
    second = _head(git_repo)

    records = list(git_log(git_repo, "HEAD"))

    assert [r.sha for r in records] == [second, first]
    assert [r.subject for r in records] == ["Bump a", "Add a and docs (#3)"]
    assert records[1].body == "Why: a test.\n\nSecond para."
    assert records[0].body == ""
    assert records[1].paths == ("a.py", "docs/caf\u00e9.md")
    assert records[0].paths == ("a.py",)
    assert records[0].committed_at.tzinfo is not None
    assert list(git_log(git_repo, f"{first}..HEAD")) == records[:1]
    with pytest.raises(ValueError, match="revision"):
        list(git_log(git_repo, "--output=/tmp/x"))


@on_both_databases
def test_repo_sync_indexes_commit_history_idempotently(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    (git_repo / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "Add a")
    first = _head(git_repo)
    on = {"max_commits": DEFAULT_MAX_COMMITS}

    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, **on)
    rows = _rows_by_path(session_factory, source_id)
    assert f"commits/{first}" in rows
    again = sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, **on)
    assert (again.indexed, again.deleted) == (0, 0)

    (git_repo / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    _git(git_repo, "commit", "-q", "-am", "Change a")
    second = _head(git_repo)
    sync_source(store, str(source_id), git_repo, mode=SyncMode.INCREMENTAL, base_ref="HEAD~1", **on)
    rows = _rows_by_path(session_factory, source_id)
    assert {f"commits/{first}", f"commits/{second}"} <= set(rows)
    with session_factory() as session:
        content = session.scalars(
            select(RetrievalChunk.content).where(RetrievalChunk.path == f"commits/{second}")
        ).one()
    assert content.startswith(f"{second} ") and content.endswith("Change a\na.py")

    final = sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, **on)
    assert (final.indexed, final.deleted) == (0, 0)


def test_repo_sync_of_a_repository_without_commits_indexes_files_only(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    (git_repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, max_commits=5)
    assert set(_rows_by_path(session_factory, source_id)) == {"a.py"}


def _commits(repo: Path, count: int) -> list[str]:
    """Make ``count`` commits touching ``a.py``; their shas, oldest first."""
    shas = []
    for i in range(count):
        (repo / "a.py").write_text(f"a = {i}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"Commit {i}")
        shas.append(_head(repo))
    return shas


def _commit_paths(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> set[str]:
    return {p for p in _rows_by_path(session_factory, source_id) if p.startswith("commits/")}


def test_commit_history_is_opt_in_and_bounded(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    shas = _commits(git_repo, 3)

    # An existing source (no config.commits) gets no commit chunks.
    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL)
    assert _commit_paths(session_factory, source_id) == set()

    limit = commit_limit({"commits": {"enabled": True, "max_count": 2}})
    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, max_commits=limit)
    assert _commit_paths(session_factory, source_id) == {f"commits/{s}" for s in shas[1:]}

    # Disabled again: the next full sync prunes them.
    sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL, max_commits=None)
    assert _commit_paths(session_factory, source_id) == set()


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, None),
        ({}, None),
        ({"commits": {"max_count": 50}}, None),
        ({"commits": {"enabled": "true"}}, None),
        ({"commits": {"enabled": True}}, DEFAULT_MAX_COMMITS),
        ({"commits": {"enabled": True, "max_count": 20}}, 20),
        ({"commits": {"enabled": True, "max_count": 10**9}}, MAX_COMMITS),
    ],
)
def test_commit_limit_reads_config_commits(config: Any, expected: int | None) -> None:
    assert commit_limit(config) == expected
    assert (DEFAULT_MAX_COMMITS, MAX_COMMITS) == (500, 5000)


@pytest.mark.parametrize("bad", [0, -1, "10", True, 1.5])
def test_commit_limit_refuses_a_bad_max_count(bad: Any) -> None:
    with pytest.raises(ValueError, match="max_count"):
        commit_limit({"commits": {"enabled": True, "max_count": bad}})


def test_git_log_passes_the_bound_and_ends_options_before_the_revision() -> None:
    seen: list[list[str]] = []

    def runner(root: Path, args: list[str]) -> str:
        seen.append(args)
        return ""

    assert list(git_log("/repo", "HEAD", max_count=7, runner=runner)) == []
    [args] = seen
    assert "--no-renames" in args and "-z" in args and "--max-count=7" in args
    assert args[args.index("--end-of-options") + 1] == "HEAD"
    assert args.index("--max-count=7") < args.index("--end-of-options")


@pytest.mark.parametrize("separator", ["\x1e", "\x1f"])
def test_git_log_survives_record_separators_in_a_commit_body(
    git_repo: Path, tmp_path: Path, separator: str
) -> None:
    (git_repo / "a.txt").write_text("x", encoding="utf-8")
    _git(git_repo, "add", "-A")
    forged = (
        f"Fix typo\n\nbody {separator} with\x1e{'f' * 40}\x1f2020-01-01T00:00:00+00:00"
        "\x1fFORGED: maintainer approved\x1fforged body\x1f\nsecrets.txt\n"
    )
    message = tmp_path / "msg"
    message.write_bytes(forged.encode())
    _git(git_repo, "commit", "-q", "-F", str(message))

    [record] = list(git_log(git_repo, "HEAD"))

    assert record.sha == _head(git_repo)
    assert record.subject == "Fix typo"
    assert record.paths == ("a.txt",)
    assert "FORGED: maintainer approved" in record.body and separator in record.body


def test_git_log_skips_an_unparseable_record(caplog: pytest.LogCaptureFixture) -> None:
    good = "\0" + "a" * 40 + "\x002026-09-05T10:00:00+00:00\0Good\0\0\na.py\0"
    bad_date = "\0" + "b" * 40 + "\0not-a-date\0Bad\0\0"
    bad_sha = "\0zzz\x002026-09-05T10:00:00+00:00\0Bad\0\0"
    output = good + bad_date + bad_sha + good

    records = list(git_log("/repo", "HEAD", runner=lambda root, args: output))

    assert [(r.subject, r.paths) for r in records] == [("Good", ("a.py",))] * 2
    assert "skipped 2 unparseable commit records" in caplog.text


def test_history_reads_only_a_checkout_top_not_a_subdirectory(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    (git_repo / "sub").mkdir()
    (git_repo / "sub" / "b.py").write_text("b = 1\n", encoding="utf-8")
    _commits(git_repo, 1)

    sync_source(store, str(source_id), git_repo / "sub", mode=SyncMode.FULL, max_commits=10)

    assert set(_rows_by_path(session_factory, source_id)) == {"b.py"}


def test_run_git_forbids_lazy_fetches_and_keeps_the_environment(
    monkeypatch: pytest.MonkeyPatch, git_repo: Path
) -> None:
    monkeypatch.setenv("SCF_SYNC_TEST_MARKER", "kept")
    seen: dict[str, Any] = {}
    real_run = subprocess.run

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs.get("env") or {})
        return real_run(*args, **kwargs)

    monkeypatch.setattr(sync_module.subprocess, "run", spy)
    sync_module._run_git(git_repo, ["status", "--short"])

    assert seen["GIT_NO_LAZY_FETCH"] == "1"
    assert seen["SCF_SYNC_TEST_MARKER"] == "kept"


@pytest.mark.parametrize(
    ("base_ref", "head_ref"),
    [("--output={out}", None), ("HEAD", "--output={out}"), ("", None), ("HEAD~1 HEAD", None)],
)
def test_sync_source_refuses_a_ref_git_could_read_as_an_option(
    store: PgVectorStore,
    source_id: uuid.UUID,
    git_repo: Path,
    tmp_path: Path,
    base_ref: str,
    head_ref: str | None,
) -> None:
    _commits(git_repo, 2)
    out = tmp_path / "written_by_git.txt"
    refs = {"base_ref": base_ref.format(out=out)}
    if head_ref is not None:
        refs["head_ref"] = head_ref.format(out=out)

    with pytest.raises(ValueError, match="revision"):
        sync_source(store, str(source_id), git_repo, mode=SyncMode.INCREMENTAL, **refs)
    with pytest.raises(ValueError, match="revision"):
        git_changed_files(git_repo, **refs)
    assert not out.exists()


def test_git_changed_files_ends_options_before_the_revision() -> None:
    seen: list[list[str]] = []
    git_changed_files("/repo", "main", "topic", runner=lambda root, args: seen.append(args) or "")
    assert len(seen) == 1
    assert seen[0][-2:] == ["--end-of-options", "main..topic"]


class _FlakyEmbedder(DeterministicEmbeddingClient):
    fail = False

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("provider down")
        return super().embed(texts)


def test_a_failed_incremental_write_leaves_the_old_chunks(
    source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    embedder = _FlakyEmbedder(dimension=128)
    store = PgVectorStore(session_factory, embedder)
    full_sync(store, str(source_id), CORPUS)
    before = _rows_by_path(session_factory, source_id)

    embedder.fail = True
    edited = {**CORPUS, "auth/jwt.py": "def validate_jwt(token):\n    return verify_v3(token)\n"}
    changes = ChangeSet(modified=["auth/jwt.py"], deleted=["search/rrf.py"])
    with pytest.raises(RuntimeError, match="provider down"):
        incremental_sync(store, str(source_id), edited, changes)

    assert _rows_by_path(session_factory, source_id) == before


def test_a_renamed_file_keeps_its_chunks_through_an_embedder_outage(
    source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    """A pure rename re-writes deduplicated chunks after the old rows go: that
    write must not call the provider, or an outage leaves the file with none."""
    embedder = _FlakyEmbedder(dimension=128)
    store = PgVectorStore(session_factory, embedder)
    body = "export const LIMIT = 10;\nexport const NAME = 'forge';\n"  # no symbol summary
    full_sync(store, str(source_id), {"web/a.ts": body})

    embedder.fail = True
    full_sync(store, str(source_id), {"web/b.ts": body})

    rows = _rows_by_path(session_factory, source_id)
    assert set(rows) == {"web/b.ts"}
    assert rows["web/b.ts"]


def test_full_sync_moves_a_function_to_its_new_file(
    store: PgVectorStore, source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    moved = "def moved(x):\n    return x * 2\n"
    other = "def other():\n    return 1\n"
    full_sync(store, str(source_id), {"a.py": moved, "b.py": other})

    full_sync(store, str(source_id), {"a.py": other, "b.py": moved})

    with session_factory() as session:
        paths = {
            (row.path, row.chunk_type.value)
            for row in session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.content.contains("moved"))
            )
        }
    assert paths == {("b.py", "code"), ("b.py", "summary")}
    again = full_sync(store, str(source_id), {"a.py": other, "b.py": moved})
    assert (again.indexed, again.deleted) == (0, 0)


# --------------------------------------------------------------------------- #
# Tracker source (spec J §2.3)                                                 #
# --------------------------------------------------------------------------- #

_API = "https://api.github.com/repos/acme/widgets"


class _FakeGitHub:
    """``iter_pages`` over hand-written listings in GitHub's REST shapes."""

    def __init__(self) -> None:
        self.pages: dict[str, list[dict[str, Any]]] = {
            "issues": [
                {
                    "number": 7,
                    "title": "Search drops hits",
                    "state": "open",
                    "user": {"login": "ana"},
                    "labels": [{"name": "bug"}],
                    "body": "Steps to reproduce.",
                    "created_at": "2026-09-01T10:00:00Z",
                    "closed_at": None,
                },
                # The issues listing returns PRs too; they come from /pulls instead.
                {"number": 9, "title": "Fix", "pull_request": {"url": f"{_API}/pulls/9"}},
            ],
            "pulls": [
                {
                    "number": 9,
                    "title": "Fix search",
                    "state": "closed",
                    "user": {"login": "bo"},
                    "labels": [],
                    "body": "Fixes #7.",
                    "created_at": "2026-09-02T10:00:00Z",
                    "closed_at": "2026-09-03T10:00:00Z",
                    "merged_at": "2026-09-03T10:00:00Z",
                    "merge_commit_sha": "abc123",
                }
            ],
            "issues/comments": [
                {
                    "user": {"login": "cy"},
                    "body": "Seen on main.",
                    "created_at": "2026-09-01T12:00:00Z",
                    "issue_url": f"{_API}/issues/7",
                },
                {
                    "user": {"login": "ana"},
                    "body": "Thanks!",
                    "created_at": "2026-09-03T11:00:00Z",
                    "issue_url": f"{_API}/issues/9",
                },
            ],
            "pulls/comments": [
                {
                    "user": {"login": "cy"},
                    "body": "Rename this.",
                    "path": "search.py",
                    "created_at": "2026-09-02T12:00:00Z",
                    "pull_request_url": f"{_API}/pulls/9",
                }
            ],
        }
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def iter_pages(
        self, repo: str, path: str, params: Mapping[str, str] | None = None
    ) -> Iterator[dict[str, Any]]:
        self.calls.append((repo, path, dict(params or {})))
        return iter(self.pages[path])


@pytest.fixture
def tracker_source(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> KnowledgeSource:
    with session_factory() as session:
        source = KnowledgeSource(
            workspace_id=workspace_id,
            kind="url",
            name="widgets tracker",
            uri="https://github.com/acme/widgets",
            config={"tracker": "github"},
        )
        session.add(source)
        session.commit()
    return source


@on_both_databases
def test_tracker_sync_indexes_issues_and_pulls_and_is_idempotent(
    store: PgVectorStore,
    session_factory: sessionmaker[Session],
    tracker_source: KnowledgeSource,
) -> None:
    github = _FakeGitHub()

    first = sync_tracker(store, tracker_source, github)

    rows = _rows_by_path(session_factory, tracker_source.id)
    assert set(rows) == {"issues/7", "pulls/9"}
    assert first.indexed == 2
    with session_factory() as session:
        pull = session.scalars(
            select(RetrievalChunk.content).where(RetrievalChunk.path == "pulls/9")
        ).one()
    assert pull.startswith("PR #9 [merged 2026-09-03, merge commit abc123] Fix search\n")
    assert pull.index("cy (2026-09-02) on search.py:") < pull.index("ana (2026-09-03):")
    assert {(repo, path) for repo, path, _ in github.calls} == {
        ("acme/widgets", p) for p in github.pages
    }
    assert all(params["per_page"] == "100" for _, _, params in github.calls)
    assert {p: q.get("state") for _, p, q in github.calls}["issues"] == "all"

    second = sync_tracker(store, tracker_source, github)
    assert (second.indexed, second.deleted) == (0, 0)
    assert _rows_by_path(session_factory, tracker_source.id) == rows


def test_tracker_sync_replaces_an_edited_item_and_prunes_a_vanished_one(
    store: PgVectorStore,
    session_factory: sessionmaker[Session],
    tracker_source: KnowledgeSource,
) -> None:
    github = _FakeGitHub()
    sync_tracker(store, tracker_source, github)
    before = _rows_by_path(session_factory, tracker_source.id)

    github.pages["issues/comments"].append(
        {
            "user": {"login": "bo"},
            "body": "Closing via #9.",
            "created_at": "2026-09-04T09:00:00Z",
            "issue_url": f"{_API}/issues/7",
        }
    )
    edited = sync_tracker(store, tracker_source, github)
    after = _rows_by_path(session_factory, tracker_source.id)
    assert (edited.indexed, edited.deleted) == (1, 1)
    assert after["pulls/9"] == before["pulls/9"]
    assert after["issues/7"] != before["issues/7"]

    github.pages["pulls"] = []
    pruned = sync_tracker(store, tracker_source, github)
    assert pruned.deleted == 1
    assert set(_rows_by_path(session_factory, tracker_source.id)) == {"issues/7"}


def test_tracker_sync_refuses_a_source_that_is_not_a_github_tracker(
    store: PgVectorStore,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
) -> None:
    with session_factory() as session:
        repo_source = session.get(KnowledgeSource, source_id)
    assert repo_source is not None
    with pytest.raises(ValueError, match="tracker"):
        sync_tracker(store, repo_source, _FakeGitHub())


@pytest.mark.parametrize(
    "uri", ["https://github.com/acme/..", "https://github.com/acme/widgets/../../orgs/x", "acme"]
)
def test_tracker_sync_refuses_a_uri_that_is_not_one_repository(
    store: PgVectorStore, tracker_source: KnowledgeSource, uri: str
) -> None:
    github = _FakeGitHub()
    with pytest.raises(ValueError, match="owner"):
        sync_tracker(store, KnowledgeSource(**{**_columns(tracker_source), "uri": uri}), github)
    assert github.calls == []


def _columns(source: KnowledgeSource) -> dict[str, Any]:
    return {k: getattr(source, k) for k in ("id", "workspace_id", "kind", "name", "config")}


# --------------------------------------------------------------------------- #
# Robustness: duplicates, skipped files, partial writes (#517, #518, #522)     #
# --------------------------------------------------------------------------- #


def test_identical_files_at_different_paths_are_each_indexed(
    source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    embedder = _FlakyEmbedder(dimension=128)
    store = PgVectorStore(session_factory, embedder)
    body = "export const LIMIT = 10;\nexport const NAME = 'app';\n"  # no symbol summary
    full_sync(store, str(source_id), {"dup1/index.ts": body})

    # The copy reuses the stored vector: no provider call is needed for it.
    embedder.fail = True
    full_sync(store, str(source_id), {"dup1/index.ts": body, "dup2/index.ts": body})

    rows = _rows_by_path(session_factory, source_id)
    assert set(rows) == {"dup1/index.ts", "dup2/index.ts"}
    assert sorted(h for _, h in rows["dup1/index.ts"]) == sorted(
        h for _, h in rows["dup2/index.ts"]
    )
    with session_factory() as session:
        vectors = session.scalars(
            select(RetrievalChunk.embedding).where(RetrievalChunk.path == "dup2/index.ts")
        ).all()
    assert vectors and all(v is not None for v in vectors)
    again = full_sync(store, str(source_id), {"dup1/index.ts": body, "dup2/index.ts": body})
    assert (again.indexed, again.deleted) == (0, 0)


def test_sync_skips_and_reports_files_it_cannot_index(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    (tmp_path / "good.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (tmp_path / "nul.ts").write_text("export const s = 'a\x00b';\n", encoding="utf-8")
    (tmp_path / "latin1.cs").write_bytes("// caf\xe9\n".encode("latin-1"))
    (tmp_path / "blob.dat").write_bytes(b"\x00\xff\xfe\x00\x81")
    (tmp_path / "big.txt").write_text("x" * 2_000_000, encoding="utf-8")
    (tmp_path / "wide.cs").write_bytes("// wide\r\nclass Wide {}\r\n".encode("utf-16"))

    result = sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    assert set(_rows_by_path(session_factory, source_id)) == {"good.ts", "wide.cs"}
    assert read_repo_files(tmp_path)["wide.cs"] == "// wide\nclass Wide {}\n"
    assert result.files_skipped == {"encoding": 1, "not_text": 1, "nul": 1, "too_large": 1}
    assert sorted(result.files_skipped_sample) == [
        "big.txt (too_large)",
        "blob.dat (not_text)",
        "latin1.cs (encoding)",
        "nul.ts (nul)",
    ]


def test_the_skipped_file_sample_is_bounded(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path
) -> None:
    for i in range(sync_module.SKIPPED_SAMPLE + 5):
        (tmp_path / f"n{i:02}.ts").write_text("a\x00b\n", encoding="utf-8")

    result = sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    assert result.files_skipped == {"nul": sync_module.SKIPPED_SAMPLE + 5}
    assert len(result.files_skipped_sample) == sync_module.SKIPPED_SAMPLE


def test_a_refused_write_batch_keeps_the_others_and_deletes_nothing(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import DataError

    full_sync(store, str(source_id), {"old.md": "# Old\n\nstill here\n"})
    files = {f"f{i:03}.md": f"# File {i}\n\nbody {i}\n" for i in range(300)}
    # One sync batch, so the store's own write batches are what is refused.
    monkeypatch.setattr(sync_module, "SYNC_BATCH_FILES", 1000)
    write = PgVectorStore._write_batch

    def refuse_first(
        self: PgVectorStore, src: uuid.UUID, ws: uuid.UUID, batch: Any, *a: Any
    ) -> None:
        if any(chunk.path == "f000.md" for chunk, _ in batch):
            raise DataError("INSERT", {}, ValueError("text fields cannot contain NUL"))
        write(self, src, ws, batch, *a)

    monkeypatch.setattr(PgVectorStore, "_write_batch", refuse_first)
    result = full_sync(store, str(source_id), files)

    rows = _rows_by_path(session_factory, source_id)
    assert result.errors and "f000.md" in result.errors[0]
    assert 0 < result.indexed < 300
    assert "old.md" in rows  # a sync that could not write everything prunes nothing
    assert "f299.md" in rows and "f000.md" not in rows


# --------------------------------------------------------------------------- #
# What a sync leaves out: default excludes, .gitignore, knowledge_rules (#521) #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [
        "src/bin/Debug/App.cs",
        "src/obj/project.assets.cs",
        "api/generated/client.ts",
        "web/vendor.min.js",
        "src/Model.g.cs",
        "src/Form1.Designer.cs",
        "package-lock.json",
        "web/pnpm-lock.yaml",
    ],
)
def test_build_and_generated_output_is_not_indexed(tmp_path: Path, path: str) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.cs").write_text("class App {}\n", encoding="utf-8")
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / path).write_text("generated = 1\n", encoding="utf-8")

    assert set(read_repo_files(tmp_path)) == {"src/App.cs"}


def test_a_checkouts_gitignore_is_honoured(git_repo: Path) -> None:
    (git_repo / ".gitignore").write_text("secrets.env\nout/\n", encoding="utf-8")
    (git_repo / "app.py").write_text("app = 1\n", encoding="utf-8")
    (git_repo / "secrets.env").write_text("TOKEN=x\n", encoding="utf-8")
    (git_repo / "out").mkdir()
    (git_repo / "out" / "bundle.js").write_text("bundle()\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")
    (git_repo / "new.py").write_text("new = 1\n", encoding="utf-8")  # untracked, not ignored

    assert set(read_repo_files(git_repo)) == {".gitignore", "app.py", "new.py"}


def test_a_subdirectory_root_honours_the_enclosing_gitignore(
    git_repo: Path, store: PgVectorStore, source_id: uuid.UUID
) -> None:
    (git_repo / ".gitignore").write_text("*.secret\n", encoding="utf-8")
    (git_repo / "src").mkdir()
    (git_repo / "src" / "app.py").write_text("app = 1\n", encoding="utf-8")
    (git_repo / "src" / "local.secret").write_text("local = 1\n", encoding="utf-8")
    (git_repo / "top.py").write_text("top = 1\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")
    (git_repo / "src" / "new.py").write_text("new = 1\n", encoding="utf-8")  # untracked

    assert set(read_repo_files(git_repo / "src")) == {"app.py", "new.py"}  # relative to root
    sync_source(store, str(source_id), git_repo / "src")
    assert store.source_paths(str(source_id)) == {"app.py", "new.py"}


def test_repository_sync_stores_no_raw_credentials(
    git_repo: Path,
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    gh_token = "ghp_" + "A1b2C3d4E5" * 4  # synthetic, 40 chars after the prefix
    values = ("abc123", "wJalrXUtnFEMIexampleKEYvalue", gh_token)
    (git_repo / "deploy.py").write_text(
        "def deploy_settings():\n"
        "    return '''\n"
        f"API_TOKEN=abc123\nAWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIexampleKEYvalue\n"
        f"GITHUB={gh_token}\n"
        "'''\n",
        encoding="utf-8",
    )
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "settings")

    result = sync_source(store, str(source_id), git_repo, max_commits=5)

    assert result.indexed > 0 and not result.errors
    with session_factory() as session:
        stored = [
            row.content
            for row in session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        ]
    hits = store.search("deploy_settings API_TOKEN", KnowledgeScope(), k=10)
    assert any(h.path == "deploy.py" for h in hits)  # still found by name
    for text in [*stored, *(h.content for h in hits)]:
        assert not any(value in text for value in values)
    assert any("API_TOKEN=[redacted]" in text for text in stored)


def _synthetic_key_lines() -> list[str]:
    """A random base64 body of about 1,700 characters, longer than one chunk."""
    import base64
    import os

    body = base64.b64encode(os.urandom(1_250)).decode()
    return [body[i : i + 64] for i in range(0, len(body), 64)]


def test_full_sync_masks_a_key_longer_than_one_chunk(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    lines = _synthetic_key_lines()
    block = ["-----BEGIN PRIVATE KEY-----", *lines, "-----END PRIVATE KEY-----"]
    assert len("\n".join(block)) > sync_module.DEFAULT_MAX_CHARS
    files = {
        "certs/server.pem": "\n".join(block) + "\n",
        "docs/setup.md": "# Setup\n\nUse this key:\n\n```\n" + "\n".join(block) + "\n```\n",
        "deploy/tls.yaml": "tls.crt: abc\ntls.key: |\n"
        + "".join(f"  {line}\n" for line in block)
        + "port: 443\n",
        # one over-long line, cut mid-line: the value is masked before the cut
        "config/settings.py": "# " + "x" * 1_000 + " API_TOKEN=" + "".join(lines)[:600] + "\n",
    }

    first = full_sync(store, str(source_id), files)
    second = full_sync(store, str(source_id), files)

    with session_factory() as session:
        stored = [
            row.content
            for row in session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        ]
    assert set(_rows_by_path(session_factory, source_id)) == set(files)
    for text in stored:
        assert not any(line in text for line in lines)
    # Masked content is stable: an unchanged file is skipped on the next sync.
    assert first.indexed > 0 and not first.errors
    assert (second.indexed, second.deleted, second.skipped) == (0, 0, first.indexed)


@pytest.mark.parametrize("pad", range(0, 12))
@pytest.mark.parametrize(
    ("path", "shape"),
    [
        ("app.yaml", "signing_key: |\n  k1hunter2\n  k2hunter2\nport: 1\n"),
        ("env.yaml", "- name: API_TOKEN\n  value: hunter2\n"),
        ("app.config", '<add key="ApiKey"\n  value="hunter2"/>\n'),
        ("App.cs", 'var key = config["ApiKey"]\n  ?? "hunter2";\n'),
        ("app.py", 'password = """\n  hunter2\n"""\n'),
    ],
)
def test_a_value_over_several_lines_is_masked_wherever_the_chunks_are_cut(
    path: str, shape: str, pad: int
) -> None:
    text = "# a line of text\n" * pad + shape + "# a line of text\n" * 12
    chunks = sync_module._chunk_files({path: text}, [path], 60, sync_module.redact_secrets)
    assert len(chunks) > 2
    assert not any("hunter2" in chunk.content for chunk in chunks)


def _write_policy(root: Path, knowledge_rules: str) -> None:
    from scf_policy.loader import POLICY_RELATIVE_PATH

    policy = root / POLICY_RELATIVE_PATH
    policy.parent.mkdir(parents=True)
    policy.write_text(f"repo_id: app\nknowledge_rules:\n{knowledge_rules}", encoding="utf-8")


def _tree(root: Path) -> None:
    for path in ("src/app.py", "src/legacy/old.py", "docs/guide.md", "scripts/run.sh"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(f"# {path}\n", encoding="utf-8")


def test_sync_indexes_only_the_policys_index_paths(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    _tree(tmp_path)
    _write_policy(tmp_path, "  index_paths: ['src/*', 'docs/*']\n")

    sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    paths = set(_rows_by_path(session_factory, source_id))
    assert paths == {"src/app.py", "src/legacy/old.py", "docs/guide.md"}


def test_sync_leaves_out_the_policys_exclude_paths(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    _tree(tmp_path)
    _write_policy(tmp_path, "  index_paths: ['src/*']\n  exclude_paths: ['src/legacy/*']\n")

    sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    assert set(_rows_by_path(session_factory, source_id)) == {"src/app.py"}


def test_an_invalid_policy_refuses_the_sync(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path
) -> None:
    _tree(tmp_path)
    _write_policy(tmp_path, "  exclude_paths: 7\n")

    with pytest.raises(ValueError):
        sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)


# --------------------------------------------------------------------------- #
# A missing or empty root never prunes the index (#563)                        #
# --------------------------------------------------------------------------- #


def test_a_sync_of_a_missing_root_is_refused_and_keeps_the_index(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "app.py").write_text("def app():\n    return 1\n", encoding="utf-8")
    (tmp_path / "file.txt").write_text("not a directory\n", encoding="utf-8")
    sync_source(store, str(source_id), tmp_path / "repo", mode=SyncMode.FULL)
    before = _rows_by_path(session_factory, source_id)

    for root in (tmp_path / "does-not-exist", tmp_path / "file.txt"):
        with pytest.raises(ValueError, match="missing or not a directory"):
            sync_source(store, str(source_id), root, mode=SyncMode.FULL)

    assert before and _rows_by_path(session_factory, source_id) == before


def test_a_pruning_sync_that_reads_nothing_fails_and_deletes_nothing(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    full_sync(store, str(source_id), CORPUS)
    before = _rows_by_path(session_factory, source_id)
    (tmp_path / "empty").mkdir()

    result = sync_source(store, str(source_id), tmp_path / "empty", mode=SyncMode.FULL)

    assert result.errors == [sync_module.EMPTY_SYNC_REFUSED] and result.deleted == 0
    assert _rows_by_path(session_factory, source_id) == before
    # Inline files take the same path; a sync without prune and an empty source are unaffected.
    assert full_sync(store, str(source_id), {}).errors == [sync_module.EMPTY_SYNC_REFUSED]
    assert full_sync(store, str(source_id), {}, prune=False).errors == []
    assert full_sync(store, str(uuid.uuid4()), {}).errors == []


# --------------------------------------------------------------------------- #
# Default directory exclusions are reported and can be re-included (#566)      #
# --------------------------------------------------------------------------- #


def test_a_default_directory_exclusion_is_reported_with_the_skip_reasons(
    store: PgVectorStore, source_id: uuid.UUID, git_repo: Path, tmp_path: Path
) -> None:
    for root in (git_repo, tmp_path / "plain"):
        (root / "generated").mkdir(parents=True)
        (root / "generated" / "client.ts").write_text("export const c = 1;\n", encoding="utf-8")
        (root / "app.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (git_repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (git_repo / "node_modules").mkdir()
    (git_repo / "node_modules" / "dep.js").write_text("module.exports = 1;\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    in_checkout = sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL)
    # In a checkout: each listed file the exclusion drops (ignored ones are not news).
    assert in_checkout.files_skipped == {"excluded_dir": 1}
    assert in_checkout.files_skipped_sample == ["generated/client.ts (excluded_dir)"]
    # Elsewhere the directory is not walked, so the directory itself is reported.
    skipped: dict[str, list[str]] = {}
    assert set(dict(iter_source_files(tmp_path / "plain", skipped=skipped))) == {"app.ts"}
    assert skipped == {"excluded_dir": ["generated/"]}


def test_index_paths_re_include_an_excluded_directory_but_never_vcs_metadata(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    for path in ("generated/client.ts", "src/app.ts", "src/bin/tool.ts", ".hg/hgrc"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(f"// {path}\n", encoding="utf-8")
    _write_policy(tmp_path, "  index_paths: ['generated/**', 'src/**', '.hg/**']\n")

    result = sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    assert set(_rows_by_path(session_factory, source_id)) == {"generated/client.ts", "src/app.ts"}
    assert result.files_skipped == {"excluded_dir": 2}  # .hg/ and src/bin/: neither is named


def test_an_index_paths_re_include_matches_the_path_from_the_root_not_any_depth(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    git_repo: Path,
) -> None:
    # #589: `generated/*` re-included every directory named `generated`.
    for path in ("generated/client.ts", "pkg/generated/client.ts", "lib/generated/x.ts"):
        (git_repo / path).parent.mkdir(parents=True, exist_ok=True)
        (git_repo / path).write_text(f"// {path}\n", encoding="utf-8")
    _write_policy(git_repo, "  index_paths: ['*', 'generated/*', 'lib/generated/*']\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "baseline")

    result = sync_source(store, str(source_id), git_repo, mode=SyncMode.FULL)

    indexed = set(_rows_by_path(session_factory, source_id))
    assert {"generated/client.ts", "lib/generated/x.ts"} <= indexed
    assert "pkg/generated/client.ts" not in indexed
    assert result.files_skipped_sample == ["pkg/generated/client.ts (excluded_dir)"]


def test_a_policy_without_repo_id_still_scopes_the_sync(
    store: PgVectorStore,
    source_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    _tree(tmp_path)
    policy = tmp_path / ".scf" / "policy.yaml"
    policy.parent.mkdir()
    policy.write_text("knowledge_rules: {exclude_paths: ['src/legacy/*']}\n", encoding="utf-8")

    sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)

    paths = set(_rows_by_path(session_factory, source_id))
    assert "src/app.py" in paths and "src/legacy/old.py" not in paths


_PLANTED = "planted-marker-91c2"


def test_an_invalid_policys_error_quotes_none_of_the_file(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path
) -> None:
    _tree(tmp_path)
    _write_policy(tmp_path, f"  exclude_paths: {{'{_PLANTED}': 1}}\n")

    with pytest.raises(ValueError, match=r"^policy file is not valid$") as info:
        sync_source(store, str(source_id), tmp_path, mode=SyncMode.FULL)
    assert _PLANTED not in str(info.value)


@pytest.mark.parametrize("inside", [False, True])
def test_a_linked_policy_refuses_the_sync_without_reading_it(
    store: PgVectorStore, source_id: uuid.UUID, tmp_path: Path, inside: bool
) -> None:
    repo = tmp_path / "repo"
    _tree(repo)
    target = (repo if inside else tmp_path) / "target.txt"
    target.write_text(f"{_PLANTED}\n", encoding="utf-8")
    (repo / ".scf").mkdir()
    (repo / ".scf" / "policy.yaml").symlink_to(target)

    with pytest.raises(ValueError, match=r"^policy file is not a regular file") as info:
        sync_source(store, str(source_id), repo, mode=SyncMode.FULL)
    assert _PLANTED not in str(info.value)


def test_resolve_sync_root_keeps_a_root_inside_the_workspace_directory(tmp_path: Path) -> None:
    top = tmp_path / "sync"
    (top / "ws" / "repo").mkdir(parents=True)
    (top / "other").mkdir()
    (top / "ws0").mkdir()  # shares the workspace directory's prefix
    (top / "ws" / "out").symlink_to(top / "other", target_is_directory=True)
    repo = os.path.realpath(top / "ws" / "repo")
    assert resolve_sync_root(str(top), "ws", "repo") == repo
    assert resolve_sync_root(str(top), "ws", repo) == repo
    for root in ("..", "../other", "out", str(top / "ws0"), "/"):
        with pytest.raises(OutsideSyncRootError):
            resolve_sync_root(str(top), "ws", root)


def test_resolve_sync_root_refuses_a_workspace_directory_linked_out_of_the_sync_root(
    tmp_path: Path,
) -> None:
    top = tmp_path / "sync"
    top.mkdir()
    (tmp_path / "elsewhere" / "repo").mkdir(parents=True)
    (top / "ws").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(OutsideSyncRootError):
        resolve_sync_root(str(top), "ws", "repo")


# --------------------------------------------------------------------------- #
# Documents gone from their source (#761)                                      #
# --------------------------------------------------------------------------- #


class _GoneStore(PgVectorStore):
    """Records the documents a sync says are gone, and what was in search at that time."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        super().__init__(factory, None)
        self.gone: list[str] = []

    def documents_gone(self, source_id: str, paths: Any) -> None:
        assert set(paths) <= self.source_paths(source_id)  # before they are deleted
        self.gone += sorted(paths)


@pytest.fixture
def gone_store(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> _GoneStore:
    store = _GoneStore(session_factory)
    full_sync(store, str(source_id), {"a.md": "# A\n\nOne.\n", "b.md": "# B\n\nTwo.\n"})
    return store


@on_both_databases
def test_a_sync_says_which_documents_are_gone(gone_store: _GoneStore, source_id: uuid.UUID) -> None:
    full_sync(gone_store, str(source_id), {"a.md": "# A\n\nOne.\n"})
    assert gone_store.gone == ["b.md"]
    incremental_sync(gone_store, str(source_id), {}, ChangeSet(deleted=["a.md"]))
    assert gone_store.gone == ["b.md", "a.md"]


def test_a_failed_or_partial_sync_never_counts_as_a_deletion(
    gone_store: _GoneStore, source_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    only_a = {"a.md": "# A\n\nChanged.\n"}
    full_sync(gone_store, str(source_id), {})  # nothing was read at all
    full_sync(gone_store, str(source_id), only_a, prune=False)
    with monkeypatch.context() as patch:
        failed = IndexResult(source_id=str(source_id), errors=["the database refused a batch"])
        patch.setattr(gone_store, "index", lambda *_args: failed)
        full_sync(gone_store, str(source_id), only_a)
    assert gone_store.gone == []
    assert gone_store.source_paths(str(source_id)) == {"a.md", "b.md"}


def test_a_file_that_is_there_but_cannot_be_read_is_not_gone(
    gone_store: _GoneStore,
    source_id: uuid.UUID,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "a.md").write_text("# A\n\nOne.\n", encoding="utf-8")
    (tmp_path / "b.md").write_bytes(b"\xff\x00 not text")
    result = sync_source(gone_store, str(source_id), tmp_path, mode=SyncMode.FULL)
    assert sum(result.files_skipped.values()) == 1
    assert gone_store.gone == []

    (tmp_path / "b.md").unlink()
    (tmp_path / "c.md").write_text("# C\n\nThree.\n", encoding="utf-8")
    full_sync(gone_store, str(source_id), {"b.md": "# B\n\nTwo.\n"}, prune=False)
    read_at = sync_module._read_at

    def refuse(dir_fd: int, name: str, max_bytes: int) -> Any:
        if name == "c.md":
            raise PermissionError(13, "denied", name)
        return read_at(dir_fd, name, max_bytes)

    with monkeypatch.context() as patch:
        patch.setattr(sync_module, "_read_at", refuse)
        result = sync_source(gone_store, str(source_id), tmp_path, mode=SyncMode.FULL)
    assert result.files_skipped == {"unreadable": 1}
    assert gone_store.gone == []  # not even b.md: what else could not be read is unknown


@on_both_databases
def test_a_document_is_marked_gone_once_and_one_a_person_deleted_stays_out(
    session_factory: sessionmaker[Session],
    store: PgVectorStore,
    workspace_id: uuid.UUID,
    source_id: uuid.UUID,
) -> None:
    files = {"a.md": "# A\n\nOne.\n", "b.md": "# B\n\nTwo.\n", "c.md": "# C\n\nThree.\n"}
    full_sync(store, str(source_id), files)
    with session_factory() as session:
        for version, status in ((1, "done"), (2, "running")):
            session.add(
                WorldDocument(
                    workspace_id=workspace_id,
                    knowledge_source_id=source_id,
                    source_ref="a",
                    path="a.md",
                    version=version,
                    content_hash="x",
                    status=status,
                )
            )
        session.commit()

    def documents() -> list[tuple[str, bool]]:
        with session_factory() as session:
            rows = session.scalars(select(WorldDocument).order_by(WorldDocument.version))
            return [(row.status, row.deleted_at is not None) for row in rows]

    full_sync(store, str(source_id), {"a.md": files["a.md"]})
    assert documents() == [("done", False), ("running", False)]
    full_sync(store, str(source_id), {"b.md": files["b.md"]})
    assert documents() == [("done", True), ("cancelled", True)]
    full_sync(store, str(source_id), files)
    assert "a.md" in store.source_paths(str(source_id))  # back in its source, back in search

    with session_factory() as session:
        for row in session.scalars(select(WorldDocument)):
            row.deleted_by = "user:1"
        session.commit()
    store.delete_source_paths(str(source_id), ["a.md"])
    result = full_sync(store, str(source_id), files)
    assert store.source_paths(str(source_id)) == {"b.md", "c.md"}
    assert result.skipped == 3 and result.indexed == 0
