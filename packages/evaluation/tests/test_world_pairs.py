"""How well a model tells whether two things are one, on recorded replies (#765).

No live model: the fixture holds what a model answered to these very requests. A changed
question makes the recording worthless, so the test then asks for a new one.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from itertools import batched
from pathlib import Path
from typing import Any

from scf_contracts import ModelRequest
from scf_world.duplicates import PAIRS_PER_CALL, Pair, Thing, build_pair_request, parse_pair_reply

FIXTURE = Path(__file__).parent / "fixtures" / "world" / "pairs.json"
#: Raising a floor is the builder's choice; lowering one is the owner's (design 11.8).
PRECISION_FLOOR = 0.90
RECALL_FLOOR = 0.70


def _load() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text())


def _batches(fixture: dict[str, Any]) -> list[tuple[Pair, ...]]:
    def thing(row: dict[str, Any], kind: str) -> Thing:
        name = row["name"]
        facts = tuple(f"{name} {fact}" for fact in row["facts"])
        return Thing(uuid.uuid4(), name, kind, facts=facts)

    pairs = [
        Pair(thing(row["one"], row["kind"]), thing(row["other"], row["kind"]), "names")
        for row in fixture["pairs"]
    ]
    return list(batched(pairs, PAIRS_PER_CALL))


def requests(fixture: dict[str, Any]) -> list[ModelRequest]:
    """The questions the fixture's replies answer."""
    return [build_pair_request(pairs) for pairs in _batches(fixture)]


def question_hash(request: ModelRequest) -> str:
    said = f"{request.system}\n{request.messages[0].content}"
    return hashlib.sha256(said.encode()).hexdigest()


def test_the_set_is_large_enough_and_half_are_lookalikes() -> None:
    same = [row["same"] for row in _load()["pairs"]]
    assert len(same) >= 50
    assert 0.4 <= sum(same) / len(same) <= 0.6


def test_the_replies_answer_the_question_as_it_is_now() -> None:
    fixture = _load()
    assert [reply["question"] for reply in fixture["replies"]] == [
        question_hash(request) for request in requests(fixture)
    ], "the question changed: record new replies to it"


def test_precision_and_recall_stay_above_their_floors() -> None:
    fixture = _load()
    said = [
        answer.verdict == "same"
        for pairs, reply in zip(_batches(fixture), fixture["replies"], strict=True)
        for answer in parse_pair_reply(reply["content"], pairs)
    ]
    same = [row["same"] for row in fixture["pairs"]]
    right = sum(a and b for a, b in zip(said, same, strict=True))
    precision, recall = right / sum(said), right / sum(same)
    assert precision >= PRECISION_FLOOR, f"precision {precision:.3f}"
    assert recall >= RECALL_FLOOR, f"recall {recall:.3f}"
