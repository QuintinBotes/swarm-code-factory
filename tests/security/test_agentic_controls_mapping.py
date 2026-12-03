"""The agentic controls mapping stays honest (#215).

``security/agentic-controls.yaml`` maps each OWASP agentic risk (ASI01 to ASI10)
and each Agent Baseline v1.0-draft control to what SCF does, with a status and
evidence. These tests hold it to the published identifier lists, check every
evidence link against the tree, enforce what each status needs, and keep
``docs/security/agentic-controls-mapping.md`` in step with it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAPPING_PATH = REPO_ROOT / "security" / "agentic-controls.yaml"
DOC_PATH = REPO_ROOT / "docs" / "security" / "agentic-controls-mapping.md"

pytestmark = pytest.mark.security

STATUSES = {"implemented", "partial", "not_implemented", "not_applicable"}

#: The published identifiers, re-checked at each source on the date in the file's header.
EXPECTED_IDS = {
    "owasp_agentic": [f"ASI{n:02d}" for n in range(1, 11)],
    "agent_baseline": [
        f"{prefix}-{n:02d}"
        for prefix, count in (
            ("DIS", 7),
            ("CON", 4),
            ("AUT", 9),
            ("VAL", 4),
            ("OBS", 6),
            ("RES", 5),
        )
        for n in range(1, count + 1)
    ],
}

_TRACKED = re.compile(r"^#\d+$")
_DOC_ROW = re.compile(r"^\|\s*([A-Z]{3}(?:\d{2}|-\d{2}))\s*\|[^|]*\|\s*`?([a-z_]+)`?\s*\|")


def _load(path: Path = MAPPING_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def _entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for key in EXPECTED_IDS for entry in data.get(key) or []]


def id_problems(data: dict[str, Any]) -> list[str]:
    problems = []
    for key, expected in EXPECTED_IDS.items():
        ids = [entry.get("id") for entry in data.get(key) or []]
        problems += [f"{key}: missing {i}" for i in expected if i not in ids]
        problems += [f"{key}: unknown {i}" for i in ids if i not in expected]
        problems += [f"{key}: duplicate {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    return problems


def entry_problems(entry: dict[str, Any]) -> list[str]:
    """What is wrong with one entry's status, statement, gap, tracking and reason."""
    name = entry.get("id")
    status = entry.get("status")
    problems = []
    if status not in STATUSES:
        problems.append(f"{name}: unknown status {status!r}")
    if not str(entry.get("statement") or "").strip():
        problems.append(f"{name}: empty statement")
    evidence = entry.get("evidence")
    if not isinstance(evidence, list):
        problems.append(f"{name}: evidence must be a list")
        evidence = []
    if status in {"implemented", "partial"} and not evidence:
        problems.append(f"{name}: {status} with no evidence")
    tests = [link for link in evidence if _is_test_file(str(link.get("path") or ""))]
    if status == "implemented" and not tests:
        problems.append(f"{name}: implemented but links no test file")
    if status in {"partial", "not_implemented"} and not str(entry.get("gap") or "").strip():
        problems.append(f"{name}: {status} without a gap note")
    if status == "not_applicable" and not str(entry.get("reason") or "").strip():
        problems.append(f"{name}: not_applicable without a reason")
    for ref in entry.get("tracked_by") or []:
        if not _TRACKED.match(str(ref)):
            problems.append(f"{name}: tracked_by {ref!r} is not a roadmap issue id like '#185'")
    return problems


def link_problems(entry: dict[str, Any], root: Path = REPO_ROOT) -> list[str]:
    """Evidence links that name a missing file, or a symbol or heading the file lacks."""
    problems = []
    for link in entry.get("evidence") or []:
        rel = str(link.get("path") or "")
        target = (root / rel).resolve()
        if not rel or Path(rel).is_absolute() or not target.is_relative_to(root):
            problems.append(f"{entry.get('id')}: {rel!r} is not a repository-relative path")
            continue
        if not target.is_file():
            problems.append(f"{entry.get('id')}: {rel} does not exist")
            continue
        symbol = link.get("symbol")
        if symbol and str(symbol) not in target.read_text(encoding="utf-8"):
            problems.append(f"{entry.get('id')}: {symbol!r} is not in {rel}")
    return problems


def doc_statuses(text: str) -> dict[str, list[str]]:
    """Each identifier in the document's tables, with every status shown for it."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        match = _DOC_ROW.match(line)
        if match:
            found.setdefault(match.group(1), []).append(match.group(2))
    return found


def _is_test_file(path: str) -> bool:
    return Path(path).name.startswith("test_") and path.endswith(".py")


# --- the committed mapping ---------------------------------------------------------

MAPPING = _load()


def test_the_header_records_each_source_and_the_date_it_was_checked() -> None:
    for key in EXPECTED_IDS:
        source = MAPPING["sources"][key]
        for field in ("title", "edition", "published", "url", "licence", "checked"):
            assert str(source.get(field) or "").strip(), f"{key} source has no {field}"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(source["checked"]))


def test_each_published_identifier_appears_exactly_once() -> None:
    assert id_problems(MAPPING) == []


@pytest.mark.parametrize("entry", _entries(MAPPING), ids=lambda e: str(e.get("id")))
def test_entry_meets_the_rules_for_its_status(entry: dict[str, Any]) -> None:
    assert entry_problems(entry) == []


@pytest.mark.parametrize("entry", _entries(MAPPING), ids=lambda e: str(e.get("id")))
def test_every_evidence_link_resolves(entry: dict[str, Any]) -> None:
    assert link_problems(entry) == []


def test_the_document_shows_the_same_identifiers_and_statuses() -> None:
    shown = doc_statuses(DOC_PATH.read_text(encoding="utf-8"))
    expected = {entry["id"]: [entry["status"]] for entry in _entries(MAPPING)}
    assert shown == expected


# --- the checks themselves fail on what they guard against ---------------------------


def _good() -> dict[str, Any]:
    return {
        "id": "ASI01",
        "status": "implemented",
        "statement": "Does a thing.",
        "evidence": [{"path": "tests/security/test_agentic_controls_mapping.py"}],
    }


def test_a_missing_duplicated_or_unknown_identifier_is_reported() -> None:
    data = {"owasp_agentic": [{"id": i} for i in EXPECTED_IDS["owasp_agentic"]]}
    data["agent_baseline"] = [{"id": i} for i in EXPECTED_IDS["agent_baseline"]]
    assert id_problems(data) == []
    data["owasp_agentic"] = [*data["owasp_agentic"][1:], {"id": "ASI02"}, {"id": "ASI11"}]
    assert id_problems(data) == [
        "owasp_agentic: missing ASI01",
        "owasp_agentic: unknown ASI11",
        "owasp_agentic: duplicate ASI02",
    ]


def test_an_unknown_status_or_empty_statement_is_reported() -> None:
    assert entry_problems(_good()) == []
    assert entry_problems({**_good(), "status": "done"}) == ["ASI01: unknown status 'done'"]
    assert entry_problems({**_good(), "statement": " "}) == ["ASI01: empty statement"]


def test_each_status_needs_what_it_promises() -> None:
    no_test = {**_good(), "evidence": [{"path": "SECURITY.md"}]}
    assert entry_problems(no_test) == ["ASI01: implemented but links no test file"]
    partial = {**_good(), "status": "partial"}
    assert entry_problems(partial) == ["ASI01: partial without a gap note"]
    assert entry_problems({**partial, "gap": "x", "tracked_by": ["#185"]}) == []
    assert entry_problems({**partial, "gap": "x", "tracked_by": ["soon"]}) == [
        "ASI01: tracked_by 'soon' is not a roadmap issue id like '#185'"
    ]
    absent = {**_good(), "status": "not_implemented", "evidence": []}
    assert entry_problems(absent) == ["ASI01: not_implemented without a gap note"]
    outside = {**_good(), "status": "not_applicable", "evidence": []}
    assert entry_problems(outside) == ["ASI01: not_applicable without a reason"]


def test_a_moved_file_or_a_vanished_symbol_is_reported(tmp_path: Path) -> None:
    (tmp_path / "code.py").write_text("def present():\n    pass\n", encoding="utf-8")
    entry = {"id": "ASI01", "evidence": [{"path": "code.py", "symbol": "present"}]}
    assert link_problems(entry, tmp_path) == []
    entry["evidence"] = [{"path": "code.py", "symbol": "gone"}, {"path": "moved.py"}]
    assert link_problems(entry, tmp_path) == [
        "ASI01: 'gone' is not in code.py",
        "ASI01: moved.py does not exist",
    ]
    entry["evidence"] = [{"path": "../outside.py"}]
    assert link_problems(entry, tmp_path) == [
        "ASI01: '../outside.py' is not a repository-relative path"
    ]


def test_a_document_row_that_disagrees_is_seen() -> None:
    text = (
        "| ASI01 | Agent Goal Hijack | `partial` | x |\n| DIS-01 | Registry | `implemented` | y |"
    )
    assert doc_statuses(text) == {"ASI01": ["partial"], "DIS-01": ["implemented"]}
