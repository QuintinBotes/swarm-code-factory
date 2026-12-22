"""Recordings in search: when something was said, and by whom (#785)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.models import KnowledgeSource, Workspace
from scf_knowledge import sync
from scf_knowledge.allowance import scan_pages
from scf_knowledge.chunking import chunk_markdown
from scf_knowledge.stores import PgVectorStore
from scf_knowledge.sync import sync_source

SAID = """<!-- time 0:00:00 0:00:06 Speaker 1 -->

Shall we renew the contract?

<!-- time 1:02:05 1:02:09 Speaker 2 -->

For one year."""


def test_a_passage_knows_its_time_and_its_speaker() -> None:
    first, second = chunk_markdown("Call.mp3", SAID)
    assert "Shall we renew" in first.content
    assert "<!--" not in first.content + second.content
    places = [
        {key: chunk.metadata[key] for key in ("start", "end", "speaker")}
        for chunk in (first, second)
    ]
    assert places == [
        {"start": 0, "end": 6, "speaker": "Speaker 1"},
        {"start": 3725, "end": 3729, "speaker": "Speaker 2"},
    ]


def test_recordings_are_off_until_they_are_switched_on(db_engine: Engine) -> None:
    source_id = uuid.uuid4()
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        workspace = Workspace(id=uuid.uuid4(), name="W", slug="w")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            id=source_id, workspace_id=workspace.id, name="r", kind="repo", uri="r"
        )
        session.add(source)
        session.flush()
        for world, pages in (
            ({}, None),
            ({"pages_per_day": 5}, None),
            ({"pages_per_day": 5, "read_scans": True}, None),
            ({"pages_per_day": 0, "read_recordings": True}, None),
            ({"pages_per_day": 5, "read_recordings": True}, (5, 5)),
        ):
            source.config = {"world": world}
            assert scan_pages(session, source, now=now, recording=True) == pages, world
        assert scan_pages(session, source, now=now) is None  # and scans stay off


def test_a_sync_leaves_the_recordings_of_a_repository_alone(
    db_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(name: str, *_: object, **__: object) -> None:
        raise AssertionError(name)

    monkeypatch.setattr(sync.FileReading.__init__, "__kwdefaults__", {"ask": ask})
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    source = uuid.uuid4()
    with factory() as session:
        workspace = uuid.uuid4()
        session.add(Workspace(id=workspace, name="W", slug="w"))
        session.flush()
        config = {"world": {"pages_per_day": 5, "read_scans": True, "read_recordings": True}}
        session.add(
            KnowledgeSource(
                id=source, workspace_id=workspace, name="r", kind="repo", uri="r", config=config
            )
        )
        session.commit()
    for name, start in (("a.mp3", b"ID3\0"), ("b.ogg", b"OggS\0"), ("c.md", b"Hello.")):
        (tmp_path / name).write_bytes(start)
    result = sync_source(PgVectorStore(factory, None), str(source), str(tmp_path))
    assert (result.indexed, result.files_skipped) == (1, {"binary": 1})
