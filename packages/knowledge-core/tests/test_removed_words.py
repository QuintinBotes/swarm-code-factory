"""Words removed for good are recognised by their hashes, and masked (#759)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import KnowledgeScope
from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace, WorldRemoval
from scf_knowledge.chunking import chunk_markdown
from scf_knowledge.removed import Removals, least_words, mask_passages, widened
from scf_knowledge.stores import Bm25Store, PgVectorStore
from scf_knowledge.sync import ChangeSet, full_sync, incremental_sync

KEY = b"k" * 32
QUOTE = "The vault moved to pier nine"


def _removals(*quotes: str) -> Removals:
    blank = Removals(KEY)
    return Removals(KEY, [{"quotes": [h for q in quotes for h in blank.quote(q)]}])


def test_a_quote_is_masked_whatever_its_case_and_spacing() -> None:
    text = "Note: the VAULT\n  moved, to Pier nine. The end."
    assert _removals(QUOTE).mask(text) == "Note: [removed]. The end."
    assert _removals(QUOTE).mask("The vault moved to pier ten") == "The vault moved to pier ten"


def test_quotes_that_overlap_are_masked_as_one() -> None:
    removals = _removals("a b c d e", "d e f g h")
    assert removals.mask("x a b c d e f g h y") == "x [removed] y"


def test_a_quote_that_runs_on_from_one_piece_to_the_next_is_masked_in_both() -> None:
    pieces = ["head\nThe vault moved", "head\nto pier nine today"]
    assert _removals(QUOTE).mask_pieces(pieces, [4, 4]) == [
        "head\n[removed]",
        "head\n[removed] today",
    ]


def _masked(source: str, quote: str) -> list[str]:
    chunks = chunk_markdown("a.md", source, max_chars=300)
    passages = [SimpleNamespace(content=c.content, chunk_metadata=c.metadata) for c in chunks]
    assert not any(" ".join(quote.split()) in " ".join(c.content.split()) for c in chunks)
    return mask_passages(_removals(quote), "a.md", passages)


HEADS = {
    "short": "| Name | What was said |\n| --- | --- |",
    "shortened": f"| Name | {'What was said ' * 14} |\n| --- | --- |",
}


@pytest.mark.parametrize("head", HEADS.values(), ids=HEADS)
def test_a_quote_over_the_cut_between_two_rows_is_masked(head: str) -> None:
    rows = [f"| person {n:03} | note {n:03} |" for n in range(60)]
    chunks = chunk_markdown("a.md", "\n".join([head, *rows]), max_chars=300)
    last = int(chunks[1].content.splitlines()[-1][9:12])  # the row before a cut
    texts = _masked("\n".join([head, *rows]), f"{rows[last]}\n{rows[last + 1]}")
    joined = "\n".join(texts)
    assert f"{last:03}" not in joined
    assert f"{last + 1:03}" not in joined
    assert f"{last - 1:03}" in joined
    assert f"{last + 2:03}" in joined


@pytest.mark.parametrize("space", [" ", ""])
def test_a_quote_inside_a_cell_that_was_cut_is_masked(space: str) -> None:
    said = [f"w{n:03}" for n in range(200)]
    head = HEADS["short"]
    # Without spaces it is one long word, cut inside: it goes as a whole.
    source = f"{head}\n| Ann | {space.join(said)} | the end |\n| Bob | hello |"
    quote = " ".join(said[40:120]) if space else "".join(said)
    joined = "\n".join(_masked(source, quote))
    assert not any(word in joined for word in said[40:120])
    assert ("w039" in joined, "w120" in joined) == (bool(space), bool(space))
    assert all(kept in joined for kept in ("Ann", "the end", "hello"))


def test_what_the_pieces_of_a_table_repeat_is_not_counted_as_theirs() -> None:
    head = f"a.md\n{HEADS['short']}\n"
    assert least_words("a.md", f"{head}| Ann | one two three |") == 3
    assert least_words("a.md", f"{head}| Ann | one |\n| Bob | two |") == 4
    assert least_words("a.md", "a.md\nOne two.") == 2


def test_without_the_key_the_hashes_say_nothing() -> None:
    stored = [{"quotes": Removals(KEY).quote(QUOTE)}]
    assert Removals(b"another key", stored).mask(QUOTE) == QUOTE


def test_a_short_quote_takes_in_its_neighbours() -> None:
    text = "In May the vault moved to pier nine for good."
    assert widened("the vault", text) == {"May the vault moved to"}
    assert widened("ault moved", text) == {"the vault moved to pier"}
    assert widened("not there", text) == set()
    assert widened("only this", "only this") == {"only this"}


@pytest.fixture
def source(factory: sessionmaker[Session]) -> KnowledgeSource:
    with factory() as session:
        workspace = Workspace(id=uuid.uuid4(), name="W", slug=f"w-{uuid.uuid4().hex[:8]}")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            workspace_id=workspace.id, name="docs", kind="repo", uri="docs", config={}
        )
        session.add(source)
        session.flush()
        session.add(
            WorldRemoval(
                workspace_id=workspace.id,
                request_id=uuid.uuid4(),
                target_table="world_evidence",
                target_id=uuid.uuid4(),
                actor="user:a",
                reason_kind="other",
                fingerprints={"quotes": Removals(KEY).quote(QUOTE)},
            )
        )
        session.commit()
        return source


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False)


def test_a_sync_never_stores_what_was_removed(
    factory: sessionmaker[Session], source: KnowledgeSource
) -> None:
    store = PgVectorStore(factory, None, removal_key=lambda: KEY)
    filler = "\n".join(f"Line {n} says little of note to anyone." for n in range(60))
    files = {"a.md": f"# Pier\n\n{filler}\n{QUOTE.replace(' to ', chr(10) + 'to ')}.\n{filler}"}

    full_sync(store, str(source.id), files)
    incremental_sync(store, str(source.id), files, ChangeSet(modified=["a.md"]))

    with factory() as session:
        contents = [row.content for row in session.query(RetrievalChunk)]
    assert any("[removed]" in content for content in contents)
    assert not any("vault" in content or "pier nine" in content for content in contents)
    scope = KnowledgeScope(workspace_id=source.workspace_id)
    assert Bm25Store(factory).search("vault", scope) == []


def test_a_store_without_the_key_refuses_to_index(
    factory: sessionmaker[Session], source: KnowledgeSource
) -> None:
    with pytest.raises(RuntimeError, match="removal key"):
        full_sync(PgVectorStore(factory, None), str(source.id), {"a.md": QUOTE})
