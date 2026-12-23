"""A repository's PDF and Office files, read by the file reader during a sync (#784)."""

from __future__ import annotations

import io
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace
from scf_knowledge.service import KnowledgeService
from scf_knowledge.stores import PgVectorStore
from scf_knowledge.sync import NO_FILE_READER, READER_STOPPED, FileReading, sync_source
from scf_reader import server
from scf_reader.client import READER_URL_ENV, FileRefusedError, ReaderLostError
from scf_reader.kinds import TOO_SLOW

SOURCE = uuid.UUID(int=2)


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


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The names of the files a running reader was asked for."""
    names: list[str] = []
    read_apart = server.read_apart

    def noted(name: str, data: bytes, scans: int | None = None) -> dict[str, object]:
        names.append(name)
        return read_apart(name, data, scans)

    monkeypatch.setattr(server, "read_apart", noted)
    running = server.serve("127.0.0.1", 0)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    monkeypatch.setenv(READER_URL_ENV, f"http://127.0.0.1:{running.server_address[1]}")
    yield names
    running.shutdown()
    running.server_close()


def word(*paragraphs: str) -> bytes:
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def stored(factory: sessionmaker[Session]) -> dict[str, str]:
    with factory() as session:
        rows = session.scalars(select(RetrievalChunk).order_by(RetrievalChunk.path))
        return {row.path or "": row.content.partition("\n")[2] for row in rows}


def test_a_file_is_read_once_until_it_changes(
    factory: sessionmaker[Session], asked: list[str], tmp_path: Path
) -> None:
    store = PgVectorStore(factory, None)
    (tmp_path / "docs").mkdir()
    plan = tmp_path / "docs" / "Plan.docx"
    plan.write_bytes(word("We ship in May."))
    (tmp_path / "a.md").write_text("Hello.")
    result = sync_source(store, str(SOURCE), tmp_path)
    assert (result.files_skipped, asked) == ({}, ["Plan.docx"])
    assert stored(factory) == {"a.md": "Hello.", "docs/Plan.docx": "We ship in May."}

    sync_source(store, str(SOURCE), tmp_path)
    assert asked == ["Plan.docx"]
    assert len(stored(factory)) == 2

    # Other bytes with the same text are read once too, not at every sync from then on.
    plan.write_bytes(word("We ship in May.", ""))
    for _ in range(2):
        sync_source(store, str(SOURCE), tmp_path)
    assert asked == ["Plan.docx"] * 2
    plan.write_bytes(word("We ship in June."))
    sync_source(store, str(SOURCE), tmp_path)
    assert stored(factory)["docs/Plan.docx"] == "We ship in June."

    plan.unlink()
    sync_source(store, str(SOURCE), tmp_path)
    assert stored(factory) == {"a.md": "Hello."}


def test_one_that_is_refused_has_its_reason_and_the_others_are_synced(
    factory: sessionmaker[Session], asked: list[str], tmp_path: Path
) -> None:
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.7 and no more")
    (tmp_path / "ok.docx").write_bytes(word("Fine."))
    result = sync_source(PgVectorStore(factory, None), str(SOURCE), tmp_path)
    assert result.errors == []
    assert result.files_skipped_sample == ["broken.pdf (it is broken: it could not be read)"]
    assert stored(factory) == {"ok.docx": "Fine."}


def test_a_refused_file_is_asked_for_again_only_when_it_changes(
    factory: sessionmaker[Session], asked: list[str], tmp_path: Path
) -> None:
    # As the worker does, through the service.
    store = KnowledgeService.from_session_factory(factory, None, None)
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.7 and no more")
    (tmp_path / "ok.docx").write_bytes(word("Fine."))
    results = [sync_source(store, str(SOURCE), tmp_path) for _ in range(2)]
    assert asked == ["broken.pdf", "ok.docx"]
    assert results[0].files_skipped_sample == results[1].files_skipped_sample
    broken.write_bytes(b"%PDF-1.7 and other bytes")
    sync_source(store, str(SOURCE), tmp_path)
    assert asked == ["broken.pdf", "ok.docx", "broken.pdf"]
    broken.unlink()
    sync_source(store, str(SOURCE), tmp_path)
    assert store.files_refused(str(SOURCE)) == {}


def test_a_sync_that_is_stopped_remembers_what_was_refused(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked = []

    class Stopped(Exception):
        """As the worker's time limit."""

    def ask(name: str, data: bytes) -> dict[str, str]:
        asked.append(name)
        if name == "c.pdf" and stops:
            raise Stopped
        raise FileRefusedError("it is broken")

    monkeypatch.setattr(FileReading.__init__, "__kwdefaults__", {"ask": ask})
    store = PgVectorStore(factory, None)
    stops = False
    (tmp_path / "z.pdf").write_bytes(b"%PDF-z")
    sync_source(store, str(SOURCE), tmp_path)
    stops = True
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (tmp_path / name).write_bytes(name.encode())
    for _ in range(2):
        with pytest.raises(Stopped):
            sync_source(store, str(SOURCE), tmp_path)
    assert asked == ["z.pdf", "a.pdf", "b.pdf", "c.pdf", "c.pdf"]
    assert set(store.files_refused(str(SOURCE))) == {"a.pdf", "b.pdf", "z.pdf"}


def test_what_took_too_long_is_tried_again_only_when_asked(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked = []

    def ask(name: str, data: bytes) -> dict[str, str]:
        asked.append(name)
        raise FileRefusedError(reasons[name])

    reasons = {
        "a.pdf": "it is broken",
        "b.pdf": f"{TOO_SLOW[0]} 120 seconds to read",
        "c.pdf": TOO_SLOW[1],
    }
    monkeypatch.setitem(FileReading.__init__.__kwdefaults__, "ask", ask)
    store = PgVectorStore(factory, None)
    for name in reasons:
        (tmp_path / name).write_bytes(name.encode())
    for again in (False, False, True):
        result = sync_source(store, str(SOURCE), tmp_path, retry_slow=again)
        assert sum(result.files_skipped.values()) == 3
    assert asked == ["a.pdf", "b.pdf", "c.pdf", "b.pdf", "c.pdf"]


def test_a_file_that_stops_the_reader_is_left_out_after_three_times(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked = []

    def ask(name: str, data: bytes) -> dict[str, str]:
        asked.append(name)
        if name == "a.pdf":
            raise ReaderLostError
        return {"text": "Fine."}

    monkeypatch.setitem(FileReading.__init__.__kwdefaults__, "ask", ask)
    store = PgVectorStore(factory, None)
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.7")
    skipped = [sync_source(store, str(SOURCE), tmp_path).files_skipped for _ in range(4)]
    assert skipped[:2] == [{NO_FILE_READER: 2}] * 2
    assert skipped[3] == {READER_STOPPED: 1}
    assert asked == ["a.pdf"] * 3 + ["b.pdf"]
    assert stored(factory) == {"b.pdf": "Fine."}


def test_without_a_reader_what_was_read_stays(
    factory: sessionmaker[Session],
    asked: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = PgVectorStore(factory, None)
    plan = tmp_path / "Plan.docx"
    plan.write_bytes(word("We ship in May."))
    (tmp_path / "a.md").write_text("Hello.")
    sync_source(store, str(SOURCE), tmp_path)
    plan.write_bytes(word("We ship in June."))
    with monkeypatch.context() as without:
        without.delenv(READER_URL_ENV)
        result = sync_source(store, str(SOURCE), tmp_path)
    assert result.files_skipped == {"no_file_reader": 1}
    assert stored(factory)["Plan.docx"] == "We ship in May."
    sync_source(store, str(SOURCE), tmp_path)
    assert stored(factory)["Plan.docx"] == "We ship in June."


def test_slides_sheets_and_csv_say_where_a_passage_is_from(
    factory: sessionmaker[Session], asked: list[str], tmp_path: Path
) -> None:
    deck, book = Presentation(), Workbook()
    deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "The zeppelin plan"
    book.active.append(["Part", "Price"])
    book.active.append(["Hull", 12])
    for name, made in (("a.pptx", deck), ("b.xlsx", book)):
        out = io.BytesIO()
        made.save(out)
        (tmp_path / name).write_bytes(out.getvalue())
    (tmp_path / "c.csv").write_text('Part;Price\n"Hull; steel";12\nSail;3\n')
    (tmp_path / "d.csv").write_text("a note, not a table")

    sync_source(PgVectorStore(factory, None), str(SOURCE), tmp_path)

    assert sorted(asked) == ["a.pptx", "b.xlsx"]
    texts = stored(factory)
    assert texts["c.csv"] == "| Part | Price |\n| --- | --- |\n| Hull; steel | 12 |\n| Sail | 3 |"
    assert "| Hull | 12 |" in texts["b.xlsx"]
    with factory() as session:
        places = {
            row.path: {
                key: value
                for key, value in (row.chunk_metadata or {}).items()
                if key in ("slide", "sheet", "cells")
            }
            for row in session.scalars(select(RetrievalChunk))
        }
    assert places == {
        "a.pptx": {"slide": 1},
        "b.xlsx": {"sheet": "Sheet", "cells": "A1:B2"},
        "c.csv": {},
        "d.csv": {},
    }
