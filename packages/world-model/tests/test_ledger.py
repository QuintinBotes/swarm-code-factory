"""Pure tests for scf_world.ledger (statements, dedup identity, keys)."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from scf_world import (
    Layer,
    Mood,
    Statement,
    WorldValidationError,
    dedup_key,
    normalise_phrase,
    parse_bound,
    validate_key,
)
from scf_world.values import ValueType, read_value, show_value

NUMBER, AMOUNT, DATE = ValueType.NUMBER, ValueType.AMOUNT, ValueType.DATE


def _statement(**overrides: object) -> Statement:
    base = Statement(
        subject_id=uuid.UUID("00000000-0000-0000-0000-0000000000aa"),
        phrase="Based   In",
        predicate_key=None,
        object_id=None,
        value="  Berlin ",
        layer=Layer.OPEN,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_normalise_phrase() -> None:
    assert normalise_phrase("  Works   FOR\n Acme ") == "works for acme"


def test_dedup_key_is_stable_and_normalised() -> None:
    a = _statement()
    b = _statement(phrase="based in", value="berlin")
    assert dedup_key(a) == dedup_key(b)  # case/whitespace-insensitive
    assert dedup_key(a) == dedup_key(a)  # stable


def test_dedup_key_prefers_predicate_over_phrase() -> None:
    a = _statement(predicate_key="based_in", phrase="based in", layer=Layer.TYPED)
    b = _statement(predicate_key="based_in", phrase="headquartered in", layer=Layer.TYPED)
    assert dedup_key(a) == dedup_key(b)


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject_id": uuid.uuid4()},
        {"value": "Munich"},
        {"mood": Mood.PLAN},
        {"layer": Layer.MEMORY},
        {"valid_from": parse_bound("2020")},
        {"valid_to": parse_bound("2025", is_end=True)},
        {"predicate_key": "based_in"},
    ],
)
def test_dedup_key_changes_with_each_component(overrides: dict[str, object]) -> None:
    assert dedup_key(_statement(**overrides)) != dedup_key(_statement())


def test_statement_requires_exactly_one_target() -> None:
    with pytest.raises(WorldValidationError):
        Statement(
            subject_id=uuid.uuid4(),
            phrase="knows",
            predicate_key=None,
            object_id=uuid.uuid4(),
            value="x",
            layer=Layer.OPEN,
        )
    with pytest.raises(WorldValidationError):
        Statement(
            subject_id=uuid.uuid4(),
            phrase="knows",
            predicate_key=None,
            object_id=None,
            value=None,
            layer=Layer.OPEN,
        )


def test_statement_rejects_empty_span_and_bad_confidence() -> None:
    with pytest.raises(WorldValidationError):
        Statement(
            subject_id=uuid.uuid4(),
            phrase="based in",
            predicate_key=None,
            object_id=None,
            value="Berlin",
            layer=Layer.OPEN,
            valid_from=parse_bound("2024-01-01"),
            valid_to=parse_bound("2023-01-01", is_end=True),
        )
    with pytest.raises(WorldValidationError):
        _statement(confidence=1.5)


def test_validate_key() -> None:
    assert validate_key("based_in") == "based_in"
    assert validate_key("a" * 40) == "a" * 40
    for bad in ("", "BasedIn", "based-in", "a" * 41, "has space", "abc\n"):
        with pytest.raises(WorldValidationError):
            validate_key(bad)


def test_values_that_mean_the_same_are_one_fact_and_other_values_are_not() -> None:
    def key(words: str) -> str:
        return dedup_key(_statement(value=words, value_norm=read_value(words, AMOUNT)))

    assert key("5 kg") == key("5,000.0 g") == key("5000 grams")
    assert key("90 min") == key("1.5 hours")
    assert len({key(words) for words in ("5 EUR", "5 USD", "5 kg", "about 5 kg", "5 lb")}) == 5
    assert dedup_key(_statement(value="5 KG")) != key("5 kg")  # one that was never read


@pytest.mark.parametrize(
    ("words", "kind", "unit", "shown"),
    [
        ("1.2 million euros", AMOUNT, None, "1,200,000 EUR"),
        ("EUR 1,200,000", AMOUNT, None, "1,200,000 EUR"),
        ("€1.2m", AMOUNT, None, "1,200,000 EUR"),
        ("€1.200.000,00", AMOUNT, "EUR", "1,200,000 EUR"),
        ("1 200 000 €", AMOUNT, None, "1,200,000 EUR"),
        ("1.2m EUR", AMOUNT, None, "1,200,000 EUR"),
        ("5 million", AMOUNT, "EUR", "5,000,000 EUR"),
        ("5k", AMOUNT, "EUR", "5,000 EUR"),
        ("US$5bn", AMOUNT, None, "5,000,000,000 USD"),
        ("$5", AMOUNT, "USD", "5 USD"),
        ("-€5", AMOUNT, None, "-5 EUR"),
        ("5 pounds", AMOUNT, "GBP", "5 GBP"),
        ("5000 g", AMOUNT, "kg", "5 kg"),
        ("5", AMOUNT, "kg", "5 kg"),
        ("5 KG", AMOUNT, "kg", "5 kg"),
        ("1 mile", AMOUNT, "km", "1.609344 km"),
        ("2 million km", AMOUNT, "km", "2,000,000 km"),
        ("90 minutes", AMOUNT, "h", "1.5 h"),
        ("5 GB", AMOUNT, "MB", "5,000 MB"),
        ("2 years", AMOUNT, "month", "24 month"),
        ("12", AMOUNT, "seats", "12 seats"),
        ("15 percent", AMOUNT, None, "15%"),
        ("1,200,000", NUMBER, None, "1,200,000"),
        ("1'200", NUMBER, None, "1,200"),
        ("1 200", NUMBER, None, "1,200"),
        ("1,234.50", NUMBER, None, "1,234.5"),
        ("1.234,5", NUMBER, None, "1,234.5"),
        ("12,5", NUMBER, None, "12.5"),
        ("0.125", NUMBER, None, "0.125"),
        ("3 thousand", NUMBER, None, "3,000"),
        ("1.2 million", NUMBER, None, "1,200,000"),
        ("-7", NUMBER, None, "-7"),
        ("3 April 2026", DATE, None, "2026-04-03"),
        ("April 3rd, 2026", DATE, None, "2026-04-03"),
        ("13/04/2026", DATE, None, "2026-04-13"),
        ("04.04.2026", DATE, None, "2026-04-04"),
        ("April 2026", DATE, None, "2026-04"),
        ("2026", DATE, None, "2026"),
        ("Yes", ValueType.BOOLEAN, None, "yes"),
        ("false", ValueType.BOOLEAN, None, "no"),
        ("HIGH", ValueType.CHOICE, None, "High"),
        # Not read: they read two ways, or are no such value.
        ("1,200", NUMBER, None, None),
        ("1.200", NUMBER, None, None),
        ("12,34,567", NUMBER, None, None),
        ("about 5", NUMBER, None, None),
        ("10 m", NUMBER, None, None),
        ("3k", NUMBER, None, None),
        ("5 6", NUMBER, None, None),
        ("five", NUMBER, None, None),
        ("1,200 EUR", AMOUNT, None, None),
        ("$5", AMOUNT, None, None),
        ("5 pounds", AMOUNT, None, None),
        ("5", AMOUNT, None, None),
        ("5 Mb", AMOUNT, None, None),
        ("5 to 10 kg", AMOUNT, None, None),
        ("5 EUR", AMOUNT, "kg", None),
        ("5 USD in EUR", AMOUNT, "EUR", None),
        ("12 chairs", AMOUNT, "seats", None),
        ("03/04/2026", DATE, None, None),
        ("31 February 2026", DATE, None, None),
        ("next week", DATE, None, None),
        ("maybe", ValueType.BOOLEAN, None, None),
        ("medium", ValueType.CHOICE, None, None),
        ("9" * 200, NUMBER, None, None),
    ],
)
def test_a_value_is_read_one_way_or_not_at_all(
    words: str, kind: ValueType, unit: str | None, shown: str | None
) -> None:
    norm = read_value(words, kind, unit=unit, choices=["Low", "High"])
    assert norm is not None
    assert (norm["type"] == "unread") == (shown is None)
    assert show_value(norm, unit) == shown
