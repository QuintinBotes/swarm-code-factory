"""Identity recall channel 1: exact and suffix-stripped name matching.

Pure module — no I/O. A name matches another when their normalised forms are
equal, or when stripping trailing corporate suffixes (and punctuation) makes
them equal, restricted to compatible types: same class, ancestor/descendant,
or either untyped. Classes declared disjoint never match.

``initials`` and ``other_names`` find what may be another name for a thing: the first is
only a reason to ask (#765), the second is what a text says in so many words.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from scf_world.ledger import ClassDef

#: Trailing corporate suffixes stripped for recall (spec list, verbatim).
NAME_SUFFIXES: frozenset[str] = frozenset(
    {
        "inc",
        "ltd",
        "llc",
        "gmbh",
        "corp",
        "corporation",
        "company",
        "co",
        "plc",
        "ag",
        "sa",
        "bv",
    }
)

_TRAILING_PUNCT = ".,;:!?"


def normalise_name(name: str) -> str:
    """Casefold, collapse whitespace, and drop trailing punctuation."""
    normalised = " ".join(name.casefold().split())
    return normalised.strip().rstrip(_TRAILING_PUNCT).strip()


def strip_suffixes(name: str) -> str:
    """Normalise ``name`` and remove trailing corporate-suffix tokens.

    "Acme, Inc." -> "acme"; repeated suffixes ("Acme Corp Inc") all go. A
    name made only of suffixes keeps its last token rather than vanishing.
    """
    tokens = normalise_name(name).replace(",", " ").split()
    while len(tokens) > 1 and tokens[-1].rstrip(_TRAILING_PUNCT) in NAME_SUFFIXES:
        tokens.pop()
    return " ".join(token.rstrip(_TRAILING_PUNCT) for token in tokens).strip()


def names_match(a: str, b: str) -> bool:
    """True iff names are equal exactly or after suffix stripping."""
    if not a.strip() or not b.strip():
        return False
    if normalise_name(a) == normalise_name(b):
        return True
    stripped_a, stripped_b = strip_suffixes(a), strip_suffixes(b)
    return bool(stripped_a) and stripped_a == stripped_b


#: Words left out of initials: "Bank of England" is BE as well as BOE.
_SMALL_WORDS = frozenset({"a", "and", "&", "at", "for", "in", "of", "on", "the", "to"})


def initials(name: str) -> set[str]:
    """What a name of several words may be shortened to, in lower case."""
    found: set[str] = set()
    for form in (normalise_name(name).replace(",", " "), strip_suffixes(name)):
        words = [word for word in re.split(r"[\s/-]+", form) if word]
        for kept in (words, [word for word in words if word not in _SMALL_WORDS]):
            letters = "".join(word[0] for word in kept if word[0].isalnum())
            if len(letters) > 1:
                found.add(letters)
    return found


#: Words that say what somebody did, not what they were called: "formerly CEO".
_ROLES = frozenset(
    {
        *("analyst", "architect", "ceo", "cfo", "chair", "chairman", "chief", "coo", "cto"),
        *("designer", "developer", "director", "engineer", "head", "lead", "manager"),
        *("member", "minister", "partner", "president", "professor", "secretary"),
        *("senior", "vp"),
    }
)
_WORD = r"[A-Z0-9][\w&.'\u2019-]*"
_NAME = rf"{_WORD}(?:\s+(?:(?:and|de|for|of|the|van|von|&)\s+)*{_WORD})*"
_QUOTED_NAME = rf"[\"\u201c\u2018']?(?P<other>{_NAME})"
_CALLED = re.compile(
    r"[\s,(\u2013-]*(?:(?:is|was|were|are|which is|who is)\s+)?"
    r"(?:(?:(?i:also|formerly|previously)\s+(?i:known\s+as|called|named))"
    rf"|(?i:a\.?k\.?a\.?|f/?k/?a))\s+(?:the\s+)?{_QUOTED_NAME}"
)
_FORMERLY = re.compile(
    rf"\s*[,(\u2013-]\s*(?i:formerly|previously)\s+{_QUOTED_NAME}[\"\u201d\u2019']?(?=\s*(?:[,;.)\u2013-]|$))"
)
_IN_BRACKETS = re.compile(r"\s*\((?P<other>[A-Z][A-Za-z0-9&.-]{0,8}[A-Z0-9.])\)")
_SUFFIX = rf"(?:,?\s+(?i:{'|'.join(sorted(NAME_SUFFIXES))})\b\.?)?"


def _abbreviates(short: str, name: str) -> bool:
    """Whether the letters of ``short`` are in ``name``, in order, from its first on."""
    left = iter(name.casefold())
    letters = [letter for letter in short.casefold() if letter.isalnum()]
    return name[:1].casefold() == letters[0] and all(letter in left for letter in letters)


def other_names(text: str, name: str) -> list[str]:
    """What ``text`` says ``name`` is or was also called.

    It reads "X, also known as Y", "X, formerly Y" and "X (ABC)", where ABC shortens X.
    """
    found: list[str] = []
    for place in re.finditer(rf"(?<!\w){re.escape(name)}(?!\w){_SUFFIX}", text):
        for pattern in (_CALLED, _FORMERLY, _IN_BRACKETS):
            match = pattern.match(text, place.end())
            if match is None:
                continue
            other = match["other"].rstrip(".,;:'\u2019")
            words = other.casefold().split()
            if pattern is _FORMERLY and _ROLES & {words[0], words[-1]}:
                continue
            if pattern is _IN_BRACKETS and not _abbreviates(other, name):
                continue
            if normalise_name(other) != normalise_name(name) and other not in found:
                found.append(other)
    return found


def ancestors(key: str, classes: Mapping[str, ClassDef]) -> set[str]:
    """``key`` plus its parents, theirs, and so on (cycle-safe)."""
    seen: set[str] = set()
    left = [key]
    while left:
        current = left.pop()
        if current not in seen:
            seen.add(current)
            entry = classes.get(current)
            left.extend(entry.parent_keys if entry is not None else ())
    return seen


def classes_disjoint(a: str, b: str, classes: Mapping[str, ClassDef]) -> bool:
    """True iff ``a`` and ``b`` (or their ancestors) are declared disjoint."""
    if a == b:
        return False
    a_chain, b_chain = ancestors(a, classes), ancestors(b, classes)
    for key in a_chain:
        entry = classes.get(key)
        if entry is not None and b_chain & set(entry.disjoint_with):
            return True
    for key in b_chain:
        entry = classes.get(key)
        if entry is not None and a_chain & set(entry.disjoint_with):
            return True
    return False


def types_compatible(a: str | None, b: str | None, classes: Mapping[str, ClassDef]) -> bool:
    """True iff two entity types may denote the same thing.

    Either untyped is compatible; declared disjointness never is; otherwise
    only the same class or an ancestor/descendant pair qualifies.
    """
    if a is None or b is None:
        return True
    if classes_disjoint(a, b, classes):
        return False
    return a == b or a in ancestors(b, classes) or b in ancestors(a, classes)


__all__ = [
    "NAME_SUFFIXES",
    "ancestors",
    "classes_disjoint",
    "initials",
    "names_match",
    "normalise_name",
    "other_names",
    "strip_suffixes",
    "types_compatible",
]
