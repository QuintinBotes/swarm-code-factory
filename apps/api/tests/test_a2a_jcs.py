"""RFC 8785 canonical JSON, and what an Agent Card signature covers (#212)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from scf_api.a2a.card import build_agent_card
from scf_api.a2a.signing import canonicalize, signed_content

#: Published examples, retrieved 2026-12-22: RFC 8785 §3.2.2 (its numbers are floats, so
#: they are left out) and the RFC author's test data, github.com/cyberphone/json-canonicalization
#: ``testdata`` (``structures`` with its 56.0 written as the integer it canonicalises to).
PUBLISHED = {
    "rfc8785-section-3.2.2": (
        r'{"string": "\u20ac$\u000F\u000aA\u0027\u0042\u0022\u005c\\\"\/",'
        r' "literals": [null, true, false]}',
        r"""{"literals":[null,true,false],"string":"€$\u000f\nA'B\"\\\\\"/"}""",
    ),
    "french": (
        '{"peach": "This sorting order", "péché": "is wrong according to French", '
        '"pêche": "but canonicalization MUST", "sin":   "ignore locale"}',
        '{"peach":"This sorting order","péché":"is wrong according to French",'
        '"pêche":"but canonicalization MUST","sin":"ignore locale"}',
    ),
    "structures": (
        r'{"1": {"f": {"f": "hi","F": 5} ,"\n": 56}, "10": { }, "": "empty", "a": { },'
        r' "111": [ {"e": "yes","E": "no" } ], "A": { }}',
        r'{"":"empty","1":{"\n":56,"f":{"F":5,"f":"hi"}},"10":{},"111":[{"E":"no","e":"yes"}],'
        r'"A":{},"a":{}}',
    ),
    "arrays": (
        '[56, {"d": true, "10": null, "1": [ ]}]',
        '[56,{"1":[],"10":null,"d":true}]',
    ),
}


@pytest.mark.parametrize("name", PUBLISHED)
def test_published_examples(name: str) -> None:
    given, expected = PUBLISHED[name]

    assert canonicalize(json.loads(given)) == expected.encode()


def test_names_sort_by_utf_16_code_units() -> None:
    """RFC 8785 §3.2.3's own test data and order: the emoji precedes U+FB33."""
    given = json.loads(
        r'{"\u20ac": "Euro Sign", "\r": "Carriage Return",'
        r' "\ufb33": "Hebrew Letter Dalet With Dagesh", "1": "One",'
        r' "\ud83d\ude00": "Emoji: Grinning Face", "\u0080": "Control",'
        r' "\u00f6": "Latin Small Letter O With Diaeresis"}'
    )

    assert list(json.loads(canonicalize(given)).values()) == [
        "Carriage Return",
        "One",
        "Control",
        "Latin Small Letter O With Diaeresis",
        "Euro Sign",
        "Emoji: Grinning Face",
        "Hebrew Letter Dalet With Dagesh",
    ]


def test_a_card_with_non_ascii_text_keeps_it_unescaped() -> None:
    card = {**build_agent_card("https://scf.example.com"), "description": "Ändert Code: 変更 😀"}

    canonical = canonicalize(signed_content(card))

    assert "Ändert Code: 変更 😀".encode() in canonical and b"\\u" not in canonical
    assert json.loads(canonical) == card


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (1.5, TypeError),
        ({"a": [56.0]}, TypeError),
        (float("nan"), TypeError),
        (2**53, ValueError),
        ("\ud800", UnicodeEncodeError),
    ],
)
def test_a_value_it_cannot_write_exactly_is_refused(value: Any, error: type[Exception]) -> None:
    with pytest.raises(error):
        canonicalize(value)


def test_the_specifications_example_of_default_value_removal() -> None:
    """A2A v1.0.1 §8.4.1, "Example of Default Value Removal", as printed there."""
    fragment = {
        "name": "Example Agent",
        "description": "",
        "capabilities": {"streaming": False, "pushNotifications": False, "extensions": []},
        "skills": [],
    }

    assert canonicalize(signed_content(fragment)) == (
        b'{"capabilities":{"pushNotifications":false,"streaming":false},'
        b'"description":"","name":"Example Agent","skills":[]}'
    )


def test_defaults_are_left_out_at_every_level_and_required_fields_kept() -> None:
    card = {
        "documentationUrl": "",
        "supportedInterfaces": [{"url": "", "protocolBinding": "JSONRPC", "tenant": ""}],
        "skills": [{"id": "a", "tags": [], "examples": [], "inputModes": []}],
        "securitySchemes": {"key": {"httpAuthSecurityScheme": {"scheme": "", "description": ""}}},
        "securityRequirements": [{"schemes": {"key": {"list": []}}}],
        "signatures": [{"protected": "x", "signature": "y"}],
    }

    assert signed_content(card) == {
        "documentationUrl": "",
        "supportedInterfaces": [{"url": "", "protocolBinding": "JSONRPC"}],
        "skills": [{"id": "a", "tags": []}],
        "securitySchemes": {"key": {"httpAuthSecurityScheme": {"scheme": ""}}},
        "securityRequirements": [{"schemes": {"key": {}}}],
    }
    assert signed_content({"securitySchemes": {}, "securityRequirements": []}) == {}


def test_the_served_card_holds_no_default_value_to_remove() -> None:
    """A client that skips the removal step still verifies SCF's signature."""
    card = build_agent_card("https://scf.example.com")

    assert signed_content(card) == card
