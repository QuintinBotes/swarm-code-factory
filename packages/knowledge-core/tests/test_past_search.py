"""Searching what the documents said at a past date, on both databases (#781)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import Chunk, KnowledgeScope
from scf_contracts.enums import ChunkType
from scf_db.models import KnowledgeSource, RetrievalChunk, RetrievalChunkPast, Workspace
from scf_knowledge import DeterministicEmbeddingClient, KnowledgeService
from scf_knowledge.history import HISTORY_SETTING, forget_past

WS = uuid.UUID("00000000-0000-0000-0000-00000000ab01")
MARCH, APRIL, MAY, JUNE = (datetime(2026, month, 1, tzinfo=UTC) for month in (3, 4, 5, 6))
#: What stands for "just now" in the rows the store wrote.
RECENT = datetime(2026, 12, 1, tzinfo=UTC)


class Index:
    """One source whose changes happen on the dates a test says."""

    def __init__(self, engine: Engine, name: str = "docs") -> None:
        self.factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        self.service = KnowledgeService.from_session_factory(
            self.factory, DeterministicEmbeddingClient(), None
        )
        with self.factory() as session:
            if session.get(Workspace, WS) is None:
                session.add(Workspace(id=WS, name="W", slug="w", settings={}))
                session.flush()
            source = KnowledgeSource(
                workspace_id=WS, name=name, kind="repo", uri=name, history_from=MARCH
            )
            session.add(source)
            session.commit()
            self.source_id = str(source.id)

    def write(self, when: datetime, path: str, *texts: str, kind: ChunkType | None = None) -> None:
        """``path`` says ``texts`` from ``when`` on, as a sync writes it."""
        chunks = [
            Chunk(content=text, path=path, chunk_type=kind or ChunkType.MARKDOWN, start_line=n)
            for n, text in enumerate(texts)
        ]
        self.service.index(self.source_id, chunks)
        self._stamp(when)
        hashes = self._hashes(texts)
        self.service.delete_stale(self.source_id, {path: hashes})
        self._stamp(when)

    def _hashes(self, texts: tuple[str, ...]) -> set[str]:
        with self.factory() as session:
            return set(
                session.scalars(
                    select(RetrievalChunk.content_hash).where(RetrievalChunk.content.in_(texts))
                )
            )

    def drop(self, when: datetime, path: str) -> None:
        self.service.delete_source_paths(self.source_id, [path])
        self._stamp(when)

    def _stamp(self, when: datetime) -> None:
        with self.factory() as session:
            for column in (RetrievalChunk.created_at, RetrievalChunkPast.gone_at):
                session.execute(
                    update(column.class_).where(column > RECENT).values({column.key: when})
                )
            session.commit()

    def search(self, query: str, at: datetime | None = None, **scope: object) -> list[str]:
        found = self.service.search(query, KnowledgeScope(workspace_id=WS, at=at, **scope))
        return [chunk.content for chunk in found]


@pytest.fixture
def index(db_engine: Engine) -> Index:
    return Index(db_engine)


def _three_versions(index: Index) -> None:
    index.write(MARCH, "plan.md", "The launch is planned for spring.")
    index.write(APRIL, "plan.md", "The launch is planned for summer.")
    index.write(MAY, "plan.md", "The launch is planned for autumn.")


@pytest.mark.parametrize("leg", ["both", "bm25", "vector"])
def test_a_search_finds_the_version_that_was_current_then(index: Index, leg: str) -> None:
    _three_versions(index)

    def season(at: datetime | None) -> list[str]:
        scope = KnowledgeScope(workspace_id=WS, at=at)
        if leg == "both":
            found = index.service.search("launch planned", scope)
        else:
            one = index.service.retriever
            ranked = (one.keyword if leg == "bm25" else one.semantic)("launch planned", scope, 10)
            found = [hit.chunk for hit in ranked if hit.chunk]
        return [chunk.content.split()[-1] for chunk in found]

    assert season(MARCH) == ["spring."]
    assert season(APRIL - timedelta(seconds=1)) == ["spring."]
    assert season(APRIL) == ["summer."]
    assert season(MAY + timedelta(days=9)) == ["autumn."]
    assert season(None) == ["autumn."]


def test_only_what_changed_is_kept_and_a_text_that_returns_has_two_lives(index: Index) -> None:
    index.write(MARCH, "a.md", "Alpha stays here.", "Beta was first here.")
    index.write(APRIL, "a.md", "Alpha stays here.", "Beta was second here.")
    index.write(MAY, "a.md", "Alpha stays here.", "Beta was first here.")
    with index.factory() as session:
        past = set(session.scalars(select(RetrievalChunkPast.content)))
    assert past == {"Beta was first here.", "Beta was second here."}
    assert index.search("beta", at=MARCH) == ["Beta was first here."]
    assert index.search("beta", at=APRIL) == ["Beta was second here."]
    assert index.search("beta", at=JUNE) == ["Beta was first here."]


def test_a_document_that_went_is_found_before_that_day_only(index: Index) -> None:
    index.write(MARCH, "gone.md", "The zeppelin leaves on Monday.")
    index.drop(APRIL, "gone.md")
    assert index.search("zeppelin", at=MARCH) == ["The zeppelin leaves on Monday."]
    assert index.search("zeppelin", at=APRIL) == []
    assert index.search("zeppelin") == []


def test_code_and_commits_are_left_to_git(index: Index) -> None:
    index.write(MARCH, "a.py", "def zeppelin(): ...", kind=ChunkType.CODE)
    index.write(MARCH, "commits/abc123", "Commit abc123: add the zeppelin")
    index.write(MARCH, "issues/7", "Issue 7: the zeppelin leaks")
    for path in ("a.py", "commits/abc123", "issues/7"):
        index.drop(APRIL, path)
    assert index.search("zeppelin", at=MARCH) == ["Issue 7: the zeppelin leaks"]


def test_a_source_or_its_index_that_is_deleted_leaves_no_past(index: Index) -> None:
    _three_versions(index)
    index.service.delete_source(index.source_id)
    with index.factory() as session:
        assert session.scalars(select(RetrievalChunkPast.id)).all() == []


def test_a_past_search_keeps_to_its_scope(index: Index, db_engine: Engine) -> None:
    _three_versions(index)
    other = Index(db_engine, "other")
    other.write(MARCH, "plan.md", "The launch is planned for winter.")
    other.drop(APRIL, "plan.md")
    assert index.search("launch", at=MARCH, repos=["other"]) == [
        "The launch is planned for winter."
    ]
    assert index.search("launch", at=MARCH, source_types=["url"]) == []
    elsewhere = KnowledgeScope(workspace_id=uuid.uuid4(), at=MARCH)
    assert index.service.search("launch", elsewhere) == []


def test_filters_and_pages_work_on_a_past_date(index: Index) -> None:
    for name in ("a", "b", "c"):
        index.write(MARCH, f"docs/{name}.md", f"The zeppelin of {name} was red.")
        index.write(MAY, f"docs/{name}.md", f"The zeppelin of {name} is blue.")
    index.write(APRIL, "notes/d.md", "The zeppelin of d was red.")
    index.drop(MAY, "notes/d.md")

    assert index.search("zeppelin", at=APRIL, path_globs=["notes"]) == [
        "The zeppelin of d was red."
    ]
    assert len(index.search("zeppelin", at=APRIL, indexed_before=APRIL)) == 3
    assert index.search("zeppelin", at=APRIL, indexed_after=APRIL) == ["The zeppelin of d was red."]
    assert index.search("zeppelin", at=APRIL, source_ids=[uuid.uuid4()]) == []

    scope = KnowledgeScope(workspace_id=WS, at=APRIL)
    first = index.service.search_page("zeppelin", scope, k=3)
    second = index.service.search_page("zeppelin", scope, k=3, offset=3)
    assert (first.more, second.more) == (True, False)
    found = [chunk.content for chunk in [*first.results, *second.results]]
    assert sorted(found) == [f"The zeppelin of {name} was red." for name in "abcd"]


def test_before_its_history_a_source_says_nothing_and_says_so(index: Index) -> None:
    _three_versions(index)
    early = MARCH - timedelta(days=1)
    assert index.search("launch", at=early) == []
    [start] = index.service.history_starts(KnowledgeScope(workspace_id=WS, at=early))
    assert (start.source_id, start.name, start.starts_at) == (index.source_id, "docs", MARCH)
    assert index.service.history_starts(KnowledgeScope(workspace_id=WS, at=MARCH)) == []
    assert index.service.history_starts(KnowledgeScope(workspace_id=WS)) == []


def test_a_search_without_a_date_never_reads_the_past(index: Index, db_engine: Engine) -> None:
    _three_versions(index)
    said: list[str] = []
    event.listen(
        db_engine, "before_cursor_execute", lambda _c, _cu, statement, *_: said.append(statement)
    )
    index.search("launch planned")
    assert said and not [sql for sql in said if "retrieval_chunk_past" in sql]


def test_what_is_older_than_a_workspace_keeps_is_forgotten(index: Index) -> None:
    _three_versions(index)
    now = MAY + timedelta(days=20)
    with index.factory() as session:
        session.get_one(Workspace, WS).settings = {HISTORY_SETTING: {"days": 30}}
        session.commit()
        assert forget_past(session, now=now) == 1  # spring, gone in April
        session.commit()
        assert forget_past(session, now=now) == 0
    assert index.search("launch", at=APRIL) == []
    [start] = index.service.history_starts(KnowledgeScope(workspace_id=WS, at=APRIL))
    assert start.starts_at == now - timedelta(days=30)
    assert index.search("launch", at=now - timedelta(days=25)) == [
        "The launch is planned for summer."
    ]


def test_a_date_without_a_zone_is_utc_and_another_zone_is_followed(index: Index) -> None:
    _three_versions(index)
    assert index.search("launch", at=datetime(2026, 4, 1)) == ["The launch is planned for summer."]
    tokyo = datetime.fromisoformat("2026-04-01T08:00:00+09:00")  # still March in UTC
    assert index.search("launch", at=tokyo) == ["The launch is planned for spring."]
