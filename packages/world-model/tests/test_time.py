"""Pure tests for scf_world.time (spec §3.1: two clocks, precisions)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from conftest import T0, make_fact

from scf_world import Precision, held_at, holds_at, parse_bound
from scf_world.time import DocumentDate, bucket_end, bucket_start, ensure_utc, resolve_relative


def _dt(
    year: int, month: int = 1, day: int = 1, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "instant", "precision"),
    [
        ("2024", _dt(2024), Precision.YEAR),
        ("2024-03", _dt(2024, 3), Precision.MONTH),
        ("2024-03-15", _dt(2024, 3, 15), Precision.DAY),
        ("2024-03-15T10:00:00Z", _dt(2024, 3, 15, 10), Precision.SECOND),
        ("2024-03-15T10:30Z", _dt(2024, 3, 15, 10, 30), Precision.MINUTE),
        ("2024-03-15T10Z", _dt(2024, 3, 15, 10), Precision.HOUR),
        ("2024-03-15T12:00:00+02:00", _dt(2024, 3, 15, 10), Precision.SECOND),
    ],
)
def test_parse_bound_start_forms(text: str, instant: datetime, precision: Precision) -> None:
    bound = parse_bound(text)
    assert bound.instant == instant
    assert bound.precision is precision
    assert bound.end_after_period is False


@pytest.mark.parametrize(
    ("text", "instant", "precision"),
    [
        ("2024", _dt(2025), Precision.YEAR),
        ("2024-03", _dt(2024, 4), Precision.MONTH),
        ("2024-12", _dt(2025), Precision.MONTH),
        ("2024-03-15", _dt(2024, 3, 16), Precision.DAY),
        ("2024-03-15T10:30Z", _dt(2024, 3, 15, 10, 31), Precision.MINUTE),
        ("2024-03-15T10:00:00Z", _dt(2024, 3, 15, 10, 0, 1), Precision.SECOND),
    ],
)
def test_parse_bound_end_is_exclusive_bucket_end(
    text: str, instant: datetime, precision: Precision
) -> None:
    # "Left in 2024" -> valid_to = 2025-01-01, precision year (§3.1 example).
    bound = parse_bound(text, is_end=True)
    assert bound.instant == instant
    assert bound.precision is precision
    assert bound.end_after_period is True


def test_parse_bound_hour_with_half_hour_offset_keeps_its_period() -> None:
    # 10:00 at +05:30 is the period [04:30Z, 05:30Z), not the UTC hour
    # bucket [04:00Z, 05:00Z) (minor 5).
    start = parse_bound("2024-03-01T10+05:30")
    assert start.precision is Precision.HOUR
    assert start.instant == _dt(2024, 3, 1, 4, 30)
    end = parse_bound("2024-03-01T10+05:30", is_end=True)
    assert end.instant == _dt(2024, 3, 1, 5, 30)
    assert end.precision is Precision.HOUR


def test_parse_bound_unknown_and_invalid() -> None:
    assert parse_bound(None).is_unknown
    assert parse_bound("").is_unknown
    assert parse_bound("  ").precision is Precision.UNKNOWN
    with pytest.raises(ValueError):
        parse_bound("last year")
    with pytest.raises(ValueError):
        parse_bound("15/03/2024")
    with pytest.raises(ValueError):
        parse_bound("2024-13-40")


def test_bucket_round_trip() -> None:
    moment = _dt(2024, 3, 15, 10, 30, 45)
    assert bucket_start(moment, Precision.YEAR) == _dt(2024)
    assert bucket_end(moment, Precision.YEAR) == _dt(2025)
    assert bucket_end(moment, Precision.MONTH) == _dt(2024, 4)
    assert bucket_end(moment, Precision.DAY) == _dt(2024, 3, 16)
    assert bucket_end(moment, Precision.HOUR) == _dt(2024, 3, 15, 11)
    assert bucket_end(moment, Precision.MINUTE) == _dt(2024, 3, 15, 10, 31)
    assert bucket_end(moment, Precision.SECOND) == _dt(2024, 3, 15, 10, 30, 46)
    with pytest.raises(ValueError):
        bucket_end(moment, Precision.UNKNOWN)


def test_holds_at_edges() -> None:
    subject = uuid.uuid4()
    fact = make_fact(subject=subject, valid_from=_dt(2020), valid_to=_dt(2025))
    assert holds_at(fact, _dt(2020))  # start inclusive
    assert holds_at(fact, _dt(2024, 12, 31))
    assert not holds_at(fact, _dt(2025))  # end exclusive
    assert not holds_at(fact, _dt(2019, 12, 31))

    open_fact = make_fact(subject=subject)
    assert holds_at(open_fact, _dt(1900))
    assert holds_at(open_fact, _dt(2999))


def test_held_at_edges() -> None:
    subject = uuid.uuid4()
    invalidated = _dt(2026, 6, 1)
    fact = make_fact(
        subject=subject,
        recorded_at=T0,
        invalidated_at=invalidated,
    )
    assert not held_at(fact, _dt(2025, 12, 31))
    assert held_at(fact, T0)  # recorded inclusive
    assert held_at(fact, _dt(2026, 5, 31))
    assert not held_at(fact, invalidated)  # invalidated exclusive

    live = make_fact(subject=subject, recorded_at=T0)
    assert held_at(live, _dt(2999))


def test_a_moment_outside_the_calendar_is_a_value_error() -> None:
    for text in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"):
        with pytest.raises(ValueError, match="out of range"):
            ensure_utc(datetime.fromisoformat(text))


#: Sunday 3 May 2026: the last day of its week, in the second quarter.
WRITTEN = DocumentDate(_dt(2026, 5, 3), Precision.DAY)


@pytest.mark.parametrize(
    ("words", "start", "precision"),
    [
        ("last year", _dt(2025), Precision.YEAR),
        ("Last  Year", _dt(2025), Precision.YEAR),
        ("this year", _dt(2026), Precision.YEAR),
        ("next year", _dt(2027), Precision.YEAR),
        ("last quarter", _dt(2026, 1), Precision.QUARTER),
        ("this quarter", _dt(2026, 4), Precision.QUARTER),
        ("next quarter", _dt(2026, 7), Precision.QUARTER),
        ("last month", _dt(2026, 4), Precision.MONTH),
        ("this month", _dt(2026, 5), Precision.MONTH),
        ("next month", _dt(2026, 6), Precision.MONTH),
        ("last week", _dt(2026, 4, 20), Precision.WEEK),
        ("this week", _dt(2026, 4, 27), Precision.WEEK),
        ("next week", _dt(2026, 5, 4), Precision.WEEK),
        ("a year ago", _dt(2025), Precision.YEAR),
        ("two years ago", _dt(2024), Precision.YEAR),
        ("10 years ago", _dt(2016), Precision.YEAR),
        ("three quarters ago", _dt(2025, 7), Precision.QUARTER),
        ("two months ago", _dt(2026, 3), Precision.MONTH),
        ("six months ago", _dt(2025, 11), Precision.MONTH),
        ("three weeks ago", _dt(2026, 4, 6), Precision.WEEK),
        ("five days ago", _dt(2026, 4, 28), Precision.DAY),
        ("two years from now", _dt(2028), Precision.YEAR),
        ("a quarter from now", _dt(2026, 7), Precision.QUARTER),
        ("eight months from now", _dt(2027, 1), Precision.MONTH),
        ("in two weeks", _dt(2026, 5, 11), Precision.WEEK),
        ("in 30 days", _dt(2026, 6, 2), Precision.DAY),
        ("yesterday", _dt(2026, 5, 2), Precision.DAY),
        ("today", _dt(2026, 5, 3), Precision.DAY),
        ("tomorrow", _dt(2026, 5, 4), Precision.DAY),
        ("since last year", _dt(2025), Precision.YEAR),
        ("until next month", _dt(2026, 6), Precision.MONTH),
        ("earlier this year", _dt(2026), Precision.YEAR),
    ],
)
def test_words_become_a_date_as_exact_as_they_are(
    words: str, start: datetime, precision: Precision
) -> None:
    bound = resolve_relative(words, WRITTEN)
    assert (bound.instant, bound.precision) == (start, precision)
    assert resolve_relative(words, WRITTEN, is_end=True).instant == bucket_end(start, precision)
    assert resolve_relative(words, None).is_unknown  # nothing else is ever counted from


@pytest.mark.parametrize(
    "words",
    [
        *("recently", "soon", "currently", "now", "years ago", "last", "in two weeks ago"),
        *("a while ago", "last March", "the last two years", "two years", "9999 years ago", ""),
        "999999999999 days ago",
    ],
)
def test_words_that_name_no_date_stay_unknown(words: str) -> None:
    assert resolve_relative(words, WRITTEN).is_unknown


def test_words_are_never_more_exact_than_the_documents_date() -> None:
    may = DocumentDate(_dt(2026, 5), Precision.MONTH)
    assert resolve_relative("last year", may).instant == _dt(2025)
    assert resolve_relative("last month", may).instant == _dt(2026, 4)
    assert resolve_relative("yesterday", may).is_unknown
    assert resolve_relative("last week", may).is_unknown


def test_a_quarter_and_a_week_are_read_as_they_are_written() -> None:
    assert parse_bound("2026-Q2").instant == _dt(2026, 4)
    assert parse_bound("2026-Q4", is_end=True).instant == _dt(2027)
    assert parse_bound("2026-W01").instant == _dt(2025, 12, 29)
    assert parse_bound("2026-W18", is_end=True).instant == _dt(2026, 5, 4)
    with pytest.raises(ValueError):
        parse_bound("2026-W60")


def test_a_fact_known_on_a_day_holds_from_that_day() -> None:
    fact = make_fact(subject=uuid.uuid4(), known_on=_dt(2026, 5, 3), valid_to=_dt(2027))
    assert not holds_at(fact, _dt(2026, 5, 2))
    assert holds_at(fact, _dt(2026, 5, 3))
    assert not holds_at(fact, _dt(2027))
