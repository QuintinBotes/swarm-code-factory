"""What a value means: a number, an amount with its unit, a date, yes or no, or a choice (#769).

Pure module — no I/O. :func:`read_value` turns the ways people write one value into one
form, so that two of them compare as equal; a fact keeps the words beside it. It never
guesses: words that can't be read, or that read two ways ("1,200", "03/04/2026", "$5"
where no dollar is named), are ``unread``.

Units convert only where the factor is exact. Currencies never convert.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Context, Decimal, Inexact
from enum import StrEnum
from typing import Any

type ValueNorm = Mapping[str, Any]

UNREAD: ValueNorm = {"type": "unread"}
#: Longer than any value of these types, so nothing long is ever parsed.
_LONGEST = 100
#: Exact or not at all.
_EXACT = Context(prec=120, traps=[Inexact])


class ValueType(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    AMOUNT = "amount"
    DATE = "date"
    BOOLEAN = "boolean"
    CHOICE = "choice"


#: unit -> (the unit it is kept in, how many of those it is, other ways to write it).
#: A plural "s" need not be listed. A name with two meanings (ton, pint, pound) is left out.
_UNITS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "mm": ("m", "0.001", ("millimetre", "millimeter")),
    "cm": ("m", "0.01", ("centimetre", "centimeter")),
    "m": ("m", "1", ("metre", "meter")),
    "km": ("m", "1000", ("kilometre", "kilometer")),
    "in": ("m", "0.0254", ("inch", "inches")),
    "ft": ("m", "0.3048", ("foot", "feet")),
    "yd": ("m", "0.9144", ("yard",)),
    "mi": ("m", "1609.344", ("mile",)),
    "mg": ("g", "0.001", ("milligram",)),
    "g": ("g", "1", ("gram",)),
    "kg": ("g", "1000", ("kilogram", "kilo")),
    "t": ("g", "1000000", ("tonne", "metric ton")),
    "lb": ("g", "453.59237", ("lbs",)),
    "oz": ("g", "28.349523125", ("ounce",)),
    "ms": ("s", "0.001", ("millisecond",)),
    "s": ("s", "1", ("sec", "second")),
    "min": ("s", "60", ("minute",)),
    "h": ("s", "3600", ("hr", "hour")),
    "day": ("s", "86400", ("d",)),
    "week": ("s", "604800", ("wk",)),
    # A month is no exact number of days.
    "month": ("month", "1", ()),
    "year": ("month", "12", ("yr",)),
    "B": ("B", "1", ("byte",)),
    "kB": ("B", "1000", ("KB", "kilobyte")),
    "MB": ("B", "1000000", ("megabyte",)),
    "GB": ("B", "1000000000", ("gigabyte",)),
    "TB": ("B", "1000000000000", ("terabyte",)),
    "KiB": ("B", "1024", ("kibibyte",)),
    "MiB": ("B", "1048576", ("mebibyte",)),
    "GiB": ("B", "1073741824", ("gibibyte",)),
    "TiB": ("B", "1099511627776", ("tebibyte",)),
    "%": ("%", "1", ("percent", "per cent", "pct")),
}
_CURRENCIES = frozenset(
    re.findall(
        r"[A-Z]{3}",
        "AED AUD BGN BRL CAD CHF CLP CNY COP CZK DKK EGP EUR GBP HKD HUF IDR ILS INR ISK JPY KES "
        "KRW MAD MXN MYR NGN NOK NZD PEN PHP PKR PLN RON RSD RUB SAR SEK SGD THB TRY TWD UAH USD "
        "VND ZAR",
    )
)
_CURRENCY_NAMES = {
    "€": "EUR",
    "euro": "EUR",
    "£": "GBP",
    "pound sterling": "GBP",
    "us$": "USD",
    "us dollar": "USD",
    "swiss franc": "CHF",
    "yen": "JPY",
    "₹": "INR",
    "zloty": "PLN",
}
#: A sign that several currencies share means the one the relation is in, if it is one of them.
_SHARED = {
    "$": frozenset({"AUD", "CAD", "HKD", "MXN", "NZD", "SGD", "TWD", "USD"}),
    "¥": frozenset({"CNY", "JPY"}),
    "kr": frozenset({"DKK", "ISK", "NOK", "SEK"}),
}
_SHARED |= {"dollar": _SHARED["$"], "pound": frozenset({"GBP"})}
_TIMES = {
    "thousand": 3,
    "million": 6,
    "billion": 9,
    "trillion": 12,
}
#: Short forms: only of a plain number or of money, as "5 m" of anything else is metres.
_SHORT_TIMES = {"k": 3, "m": 6, "mn": 6, "mln": 6, "bn": 9, "b": 9}

_SPACES = re.compile(r"[\s\u00a0\u2009\u202f]+")
_DIGITS = re.compile(r"\d[\d.,' ]*\d|\d")
_MONTHS = {
    name[:length]: number
    for number, name in enumerate(
        (
            *("january", "february", "march", "april", "may", "june", "july"),
            *("august", "september", "october", "november", "december"),
        ),
        start=1,
    )
    for length in (3, len(name))
} | {"sept": 9}


def _number(digits: str) -> Decimal | None:
    """The number ``digits`` write; ``None`` when they are none, or could be two."""
    text = digits.replace("'", " ").strip()
    marks = {mark for mark in ".," if mark in text}
    grouping, decimal = "", ""
    if len(marks) == 2:
        decimal = max(marks, key=text.rindex)
        grouping = "," if decimal == "." else "."
        if text.count(decimal) > 1 or " " in text:
            return None
    elif marks:
        [mark] = marks
        whole, _, rest = text.partition(mark)
        if text.count(mark) > 1:
            grouping = mark
        elif len(rest) == 3 and len(whole.replace(" ", "")) <= 3 and whole != "0":
            return None  # "1,200": twelve hundred, or one and a fifth
        else:
            decimal = mark
    if " " in text:
        if grouping:
            return None
        grouping = " "
    whole, _, rest = text.partition(decimal) if decimal else (text, "", "")
    if grouping:
        first, *groups = whole.split(grouping)
        if not 1 <= len(first) <= 3 or any(len(group) != 3 for group in groups):
            return None
        whole = "".join((first, *groups))
    if not whole.isdecimal() or (decimal and not rest.isdecimal()):
        return None
    return Decimal(f"{whole}.{rest or 0}")


def _plain(number: Decimal) -> str:
    """One way to write a number: no exponent, no zeros that say nothing."""
    said = format(number, "f")
    if "." in said:
        said = said.rstrip("0").rstrip(".")
    return "0" if said in ("", "-0") else said


def _currency(name: str, unit: str | None) -> str | None:
    """The currency ``name`` stands for, where the relation is in ``unit``."""
    if name.upper() in _CURRENCIES:
        return name.upper()
    for form in (name.casefold(), name.casefold().removesuffix("s")):
        if form in _CURRENCY_NAMES:
            return _CURRENCY_NAMES[form]
        if form in _SHARED and unit in _SHARED[form]:
            return unit
    return None


def canonical_unit(name: str) -> str:
    """The way a unit is written here; as given when it is none of the known ones."""
    name = " ".join(name.split())
    if name.upper() in _CURRENCIES:
        return name.upper()
    if name.casefold() in _CURRENCY_NAMES:
        return _CURRENCY_NAMES[name.casefold()]
    known = _unit(name)
    return known if known is not None else name


def _unit(name: str) -> str | None:
    if name in _UNITS:
        return name
    folded = name.casefold()
    for unit, (_, _, names) in _UNITS.items():
        if name in names or folded in names or folded.removesuffix("s") in names:
            return unit
    if folded.removesuffix("s") in ("day", "week", "month", "year"):
        return folded.removesuffix("s")
    # "KG" and "Km" are clear, but "Mb" is no megabyte.
    return next(
        (u for u in _UNITS if u.casefold() == folded and _UNITS[u][0] != "B" and len(u) > 1), None
    )


def _split(text: str) -> tuple[str, Decimal, str] | None:
    """The words before a number, the number with its sign, and the words after it."""
    found = list(_DIGITS.finditer(text))
    if len(found) != 1:
        return None
    before, after = text[: found[0].start()].strip(), text[found[0].end() :].strip()
    sign = before[-1:] in ("-", "\u2212")
    if sign:
        before = before[:-1].strip()
    elif before[:1] in ("-", "\u2212"):  # "-€5"
        sign, before = True, before[1:].strip()
    number = _number(found[0].group())
    return None if number is None else (before, -number if sign else number, after)


def _scaled(number: Decimal, words: str, *, short: bool) -> tuple[Decimal, str]:
    """``number`` times the "million" that ``words`` begin with; the words that are left."""
    first, _, rest = words.partition(" ")
    power = _TIMES.get(first.casefold())
    if power is None and short:
        power = _SHORT_TIMES.get(first.casefold())
    if power is None:
        return number, words
    return number.scaleb(power, _EXACT), rest.strip()


def _read_number(text: str) -> ValueNorm:
    split = _split(text)
    if split is None or split[0]:
        return UNREAD
    number, left = _scaled(split[1], split[2], short=True)
    return UNREAD if left else {"type": "number", "n": _plain(number)}


def _read_amount(text: str, unit: str | None) -> ValueNorm:
    split = _split(text)
    if split is None:
        return UNREAD
    before, number, after = split
    if before and not after:
        currency = _currency(before, unit)
    elif before:
        currency = _currency(before, unit)
        number, left = _scaled(number, after, short=True)
        if left:
            return UNREAD
    else:
        # Only money is written "5m EUR" or "5k euros".
        scaled, money = _scaled(number, after, short=True)
        number, name = _scaled(number, after, short=False)
        currency = _currency(name, unit) or _currency(money, unit)
        if currency is None and unit in _CURRENCIES and not money:  # "5k", of a relation in euros
            currency = unit
        if currency is not None and _currency(name, unit) is None:
            number = scaled
        if currency is None:
            return _measure(number, name, unit)
    if currency is None or (unit is not None and unit not in _CURRENCIES):
        return UNREAD
    return {"type": "amount", "n": _plain(number), "unit": currency}


def _measure(number: Decimal, name: str, unit: str | None) -> ValueNorm:
    """A number of ``name``, or of the relation's ``unit`` when none is said."""
    if unit is not None and unit not in _UNITS:  # its own, such as "seats", or a currency
        same = name.casefold().removesuffix("s") == unit.casefold().removesuffix("s")
        return {"type": "amount", "n": _plain(number), "unit": unit} if same or not name else UNREAD
    known = _unit(name) if name else unit
    if known is None:
        return UNREAD
    base, factor, _ = _UNITS[known]
    if unit is not None and _UNITS[unit][0] != base:
        return UNREAD
    return {
        "type": "amount",
        "n": _plain(_EXACT.multiply(number, Decimal(factor))),
        "unit": base,
    }


_NUMERIC_DATE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})")
_ISO_DATE = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")
_DAY_MONTH = re.compile(r"(?:(\d{1,2})(?:st|nd|rd|th)? )?([a-z]+)\.?,? (\d{4})")
_MONTH_DAY = re.compile(r"([a-z]+)\.? (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})")


def _read_date(text: str) -> ValueNorm:
    """A year, a month or a day, no more exact than the words."""
    said = text.casefold()
    year: str
    month: int | None = None
    day: str | None = None
    if match := _ISO_DATE.fullmatch(said):
        year, day = match[1], match[3]
        month = int(match[2]) if match[2] else None
    elif match := _NUMERIC_DATE.fullmatch(said):
        one, other, year = int(match[1]), int(match[2]), match[3]
        if one != other and one <= 12 and other <= 12:
            return UNREAD  # 3 April, or 4 March
        month, day = (other, match[1]) if one > 12 or one == other else (one, match[2])
    elif match := _MONTH_DAY.fullmatch(said):
        month, day, year = _MONTHS.get(match[1], 0), match[2], match[3]
    elif match := _DAY_MONTH.fullmatch(said):
        month, day, year = _MONTHS.get(match[2], 0), match[1], match[3]
    else:
        return UNREAD
    try:
        exact = date(int(year), 1 if month is None else month, int(day or 1))
    except ValueError:
        return UNREAD
    length = 10 if day else 7 if month is not None else 4
    return {"type": "date", "d": exact.isoformat()[:length]}


def read_value(
    words: str, value_type: ValueType, *, unit: str | None = None, choices: Sequence[str] = ()
) -> ValueNorm | None:
    """What ``words`` say as a ``value_type``; ``None`` for text."""
    if value_type is ValueType.TEXT:
        return None
    text = _SPACES.sub(" ", words).strip()
    if not text or len(text) > _LONGEST:
        return UNREAD
    match value_type:
        case ValueType.NUMBER:
            return _read_number(text)
        case ValueType.AMOUNT:
            return _read_amount(text, unit)
        case ValueType.DATE:
            return _read_date(text)
        case ValueType.BOOLEAN:
            said = {"yes": True, "true": True, "no": False, "false": False}.get(text.casefold())
            return UNREAD if said is None else {"type": "boolean", "b": said}
        case ValueType.CHOICE:
            chosen = next((c for c in choices if c.casefold() == text.casefold()), None)
            return UNREAD if chosen is None else {"type": "choice", "c": chosen}


def amount(number: Decimal, unit: str) -> ValueNorm:
    """``number`` of a relation's ``unit``."""
    return _measure(number, "", unit)


def norm_key(norm: ValueNorm | None) -> str | None:
    """Equal for equal values; ``None`` when only the words can be compared."""
    if norm is None or norm.get("type") == "unread":
        return None
    return json.dumps(norm, sort_keys=True)


def show_value(norm: ValueNorm | None, unit: str | None = None) -> str | None:
    """A read value in one way of writing, in ``unit`` where that is exact."""
    if norm is None:
        return None
    match norm.get("type"):
        case "number":
            return _grouped(norm["n"])
        case "amount":
            number, said = Decimal(norm["n"]), norm["unit"]
            if unit in _UNITS and _UNITS[unit][0] == said:
                try:
                    number = _EXACT.divide(number, Decimal(_UNITS[unit][1]))
                    said = unit
                except Inexact:
                    pass
            return f"{_grouped(_plain(number))}{'' if said == '%' else ' '}{said}"
        case "date":
            return str(norm["d"])
        case "boolean":
            return "yes" if norm["b"] else "no"
        case "choice":
            return str(norm["c"])
    return None


def _grouped(number: str) -> str:
    whole, point, rest = number.partition(".")
    return f"{int(whole):,}{point}{rest}" if whole != "-0" else number


__all__ = [
    "UNREAD",
    "ValueNorm",
    "ValueType",
    "amount",
    "canonical_unit",
    "norm_key",
    "read_value",
    "show_value",
]
