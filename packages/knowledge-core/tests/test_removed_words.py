"""Words removed for good are recognised by their hashes, and masked (#759)."""

from __future__ import annotations

import random
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import Chunk, KnowledgeScope
from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace, WorldRemoval
from scf_knowledge.chunking import chunk_markdown
from scf_knowledge.removed import Removals, least_words, mask_passages, names_lock, widened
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


def _passages(chunks: list[Chunk]) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            content=c.content,
            chunk_metadata=c.metadata,
            start_line=c.start_line,
            end_line=c.end_line,
        )
        for c in chunks
    ]


def _masked(source: str, quote: str) -> list[str]:
    chunks = chunk_markdown("a.md", source, max_chars=300)
    passages = _passages(chunks)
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


def test_a_cell_of_a_removed_row_is_masked_in_every_piece_of_the_row() -> None:
    said = " ".join(f"w{n:03}" for n in range(300))
    row = f"| Jane Smith | jane.smith | {said} | Elm street |"
    source = f"| Name | Login | Notes | Address |\n|---|---|---|---|\n{row}\n| Bob | b | - | - |"
    texts = _masked(source, row)
    assert len(texts) > 4
    joined = "\n".join(texts)
    assert not any(word in joined for word in ("Jane", "smith", "w000", "w150", "w299", "Elm"))
    assert "Bob" in joined and "Address" in joined

    # Of a quote that begins in the middle of a cell, that part of it goes everywhere.
    texts = _masked(source, "Smith | jane.smith | " + said[:600])
    joined = "\n".join(texts)
    assert "Smith" not in joined and "jane.smith" not in joined
    assert joined.count("Jane") == len(texts) - 1 and "Elm street" in joined


def test_two_rows_of_one_person_are_not_taken_for_one() -> None:
    notes = [" ".join(f"{letter}{n:03}" for n in range(100)) for letter in "ab"]
    rows = [f"| Jane Smith | {note} | Elm street |" for note in notes]
    source = "\n".join(["| Name | Notes | Address |", "| --- | --- | --- |", *rows])
    joined = "\n".join(_masked(source, "\n".join(rows)))
    assert not any(word in joined for word in ("Jane", "a050", "b050", "Elm"))


@pytest.mark.parametrize("lines_known", [True, False])
def test_no_word_of_a_quote_is_left_wherever_a_table_is_cut(lines_known: bool) -> None:
    chance = random.Random(784)
    left: list[tuple[int, str]] = []
    for table in range(1500):
        count = chance.randint(2, 5)
        unique = iter(range(1000, 10_000))

        def cell(long: bool, unique: Iterator[int] = unique) -> str:
            size = chance.randint(20, 70) if long else chance.randint(1, 3)
            said = [f"q{next(unique)}" for _ in range(size)]
            if long and chance.random() < 0.3:  # one word that is longer than a piece
                said.insert(chance.randrange(size), "".join(f"q{next(unique)}" for _ in range(70)))
            return " ".join(said)

        rows = []
        for _ in range(chance.randint(1, 4)):
            long = chance.randrange(count) if chance.random() < 0.7 else None
            rows.append(f"| {' | '.join(cell(n == long) for n in range(count))} |")
        head = f"| {' | '.join(f'Column {n}' for n in range(count))} |\n|{'---|' * count}"
        text = "\n".join(rows)
        words = re.findall(r"\w+", text)
        first = chance.randrange(len(words))
        quote = words[first : first + chance.randint(1, len(words))]
        if chance.random() < 0.3:  # whole rows
            quote = re.findall(r"\w+", chance.choice(rows))
        chunks = chunk_markdown("a.md", f"{head}\n{text}", max_chars=300)
        passages = _passages(chunks)
        if not lines_known:
            passages = [
                SimpleNamespace(content=p.content, chunk_metadata=p.chunk_metadata)
                for p in passages
            ]
        joined = "\n".join(mask_passages(_removals(" ".join(quote)), "a.md", passages))
        gone = {number for word in quote for number in re.findall(r"q\d{4}", word)}
        kept = set(re.findall(r"q\d{4}", text)) - gone
        if any(number in joined for number in gone):
            left.append((table, "left"))
        if not all(number in joined for number in kept - _cut_words(chunks, kept)):
            left.append((table, "too much"))
    assert left == []


def _cut_words(chunks: list[Chunk], numbers: set[str]) -> set[str]:
    """Those that no passage has whole, for they were cut there."""
    return {number for number in numbers if not any(number in c.content for c in chunks)}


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


LATER = "The key hangs behind the red door"


def _removal(workspace_id: uuid.UUID, quote: str) -> WorldRemoval:
    return WorldRemoval(
        workspace_id=workspace_id,
        request_id=uuid.uuid4(),
        target_table="world_evidence",
        target_id=uuid.uuid4(),
        actor="user:a",
        reason_kind="other",
        fingerprints={"quotes": Removals(KEY).quote(quote)},
    )


class Interrupted:
    """An embedder that does something else before it answers."""

    model = "interrupted"
    dimension = 1536

    def __init__(self, meanwhile: Callable[[], None]) -> None:
        self._meanwhile = meanwhile

    def embed(self, texts: list[str]) -> list[list[float]]:
        self._meanwhile()
        return [[1.0] * self.dimension for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [1.0] * self.dimension


def test_words_removed_while_a_sync_embeds_are_not_stored(
    factory: sessionmaker[Session], source: KnowledgeSource
) -> None:
    def remove() -> None:
        with factory() as session:
            session.add(_removal(source.workspace_id, LATER))
            session.commit()

    store = PgVectorStore(factory, Interrupted(remove), removal_key=lambda: KEY)
    kept = Chunk(content="Nothing of note.", chunk_type="markdown", path="b.md")
    store.index(
        str(source.id),
        [Chunk(content=f"Note: {LATER}.", chunk_type="markdown", path="a.md"), kept],
    )
    with factory() as session:
        rows = {row.path: row for row in session.query(RetrievalChunk)}
    assert rows["a.md"].content == "Note: [removed]."
    # Its vector would be of the words as they were.
    assert (rows["a.md"].embedding is None, rows["b.md"].embedding is None) == (True, False)


@pytest.mark.parametrize("db_engine", ["postgres"], indirect=True)
def test_a_write_waits_for_a_removal_that_is_not_committed_yet(
    factory: sessionmaker[Session], source: KnowledgeSource
) -> None:
    store = PgVectorStore(factory, None, removal_key=lambda: KEY)
    chunk = Chunk(content=f"Note: {LATER}.", chunk_type="markdown", path="a.md")
    writing = threading.Thread(target=store.index, args=(str(source.id), [chunk]))
    with factory() as session:
        lock = func.pg_advisory_xact_lock(names_lock(source.workspace_id))
        session.execute(select(lock))
        session.add(_removal(source.workspace_id, LATER))
        session.flush()
        writing.start()
        writing.join(timeout=1)
        waited = writing.is_alive()
        session.commit()
    writing.join(timeout=30)
    with factory() as session:
        contents = [row.content for row in session.query(RetrievalChunk)]
    assert (waited, contents) == (True, ["Note: [removed]."])
