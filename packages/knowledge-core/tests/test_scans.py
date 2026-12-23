"""Scans and pictures of a source, read only where an admin allows it (#785)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace
from scf_knowledge import allowance, sync
from scf_knowledge.service import KnowledgeService
from scf_knowledge.stores import PgVectorStore
from scf_knowledge.sync import IndexResult, left_for_later, sync_source
from scf_reader.client import FileRefusedError, FileWaitsError

SOURCE = uuid.UUID(int=2)
PNG = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    with factory() as session:
        session.add(Workspace(id=uuid.UUID(int=1), name="W", slug="w"))
        session.flush()
        session.add(
            KnowledgeSource(
                id=SOURCE, workspace_id=uuid.UUID(int=1), name="r", kind="repo", uri="r"
            )
        )
        session.commit()
    return factory


def allow(factory: sessionmaker[Session], pages: int, *, scans: bool = True) -> None:
    with factory() as session:
        source = session.get_one(KnowledgeSource, SOURCE)
        source.config = {"world": {"pages_per_day": pages, "read_scans": scans}}
        session.commit()


def used(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return allowance.used_today(session, SOURCE, now=datetime.now(UTC))


class Reader:
    """Stands in for the file reader: pages by file name, of which a scan says its name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **pages: int) -> None:
        self.pages = pages
        self.asked: list[tuple[str, int | None]] = []
        monkeypatch.setattr(sync.FileReading.__init__, "__kwdefaults__", {"ask": self})

    def __call__(self, name: str, data: bytes, *, scans: int | None = None) -> dict[str, Any]:
        self.asked.append((name, scans))
        pages = self.pages[name.partition(".")[0]]
        if scans is None:
            raise FileRefusedError("This looks like a scan: there is no text in it")
        if pages > scans:
            waits = FileWaitsError("the daily limit is reached")
            waits.pages = pages
            raise waits
        return {"text": f"The words of {name}.", "scanned": pages}


def run(factory: sessionmaker[Session], root: Path) -> IndexResult:
    return sync_source(PgVectorStore(factory, None), str(SOURCE), root)


def stored(factory: sessionmaker[Session]) -> set[str | None]:
    with factory() as session:
        return set(session.scalars(select(RetrievalChunk.path)))


def test_the_service_can_do_all_that_a_sync_asks_of_a_store() -> None:
    service = KnowledgeService.from_session_factory(sessionmaker(), None, None)
    asked = [
        protocol
        for protocol in vars(sync).values()
        if getattr(protocol, "_is_runtime_protocol", False) and protocol.__module__ == sync.__name__
    ]
    assert sync.ScanStore in asked
    assert [protocol.__name__ for protocol in asked if not isinstance(service, protocol)] == []


def test_pictures_are_left_alone_until_they_are_switched_on(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader(monkeypatch, letter=1, plan=2)
    (tmp_path / "letter.png").write_bytes(PNG)
    (tmp_path / "plan.pdf").write_bytes(b"%PDF-1")
    (tmp_path / "a.md").write_text("Hello.")
    for scans, pages in ((False, 10), (True, 0)):
        allow(factory, pages, scans=scans)
        run(factory, tmp_path)
    assert {name for name, _ in reader.asked} == {"plan.pdf"}
    assert (stored(factory), used(factory)) == ({"a.md"}, 0)

    allow(factory, 10)
    reader.asked.clear()
    assert run(factory, tmp_path).files_skipped == {}
    assert sorted(reader.asked) == [("letter.png", 10), ("plan.pdf", 9)]
    assert stored(factory) == {"a.md", "letter.png", "plan.pdf"}
    assert used(factory) == 3
    run(factory, tmp_path)
    assert len(reader.asked) == 2  # the same bytes cost nothing again

    allow(factory, 10, scans=False)
    run(factory, tmp_path)
    assert stored(factory) == {"a.md"}


def test_a_scan_waits_for_tomorrow_and_one_over_the_limit_says_so(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow(factory, 3)
    Reader(monkeypatch, a=2, b=2, c=9)
    (tmp_path / "a.tiff").write_bytes(b"II*\0a")
    run(factory, tmp_path)
    for name in "bc":
        (tmp_path / f"{name}.tiff").write_bytes(b"II*\0" + name.encode())
    result = run(factory, tmp_path)
    assert sorted(result.files_skipped_sample) == [
        "b.tiff (later: the daily limit is reached)",
        "c.tiff (it has 9 scanned pages, more than the daily limit of 3)",
    ]
    assert (stored(factory), used(factory)) == ({"a.tiff"}, 2)
    assert left_for_later(result)
    allow(factory, 5)
    # c.tiff is over the limit on any day.
    assert not left_for_later(run(factory, tmp_path))
    assert (stored(factory), used(factory)) == ({"a.tiff", "b.tiff"}, 4)
