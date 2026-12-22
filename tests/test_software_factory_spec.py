"""The Software Factory Specification v0.1 agrees with its index, schemas and examples (#216)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jsonschema import Draft202012Validator

SPEC_DIR = Path(__file__).resolve().parents[1] / "docs" / "software-factory-spec" / "v0.1"
SPEC = (SPEC_DIR / "spec.md").read_text(encoding="utf-8")
INDEX = yaml.safe_load((SPEC_DIR / "requirements.yaml").read_text(encoding="utf-8"))
EXAMPLES = SPEC_DIR / "examples"
LEVELS = ["traceable", "attested", "verified", "contained"]
PREFIX = {"TRC": "traceable", "ATT": "attested", "VER": "verified", "CON": "contained"}

ROW = re.compile(
    r"^\| ([A-Z]{3}-\d\d) \| (MUST NOT|MUST|SHOULD NOT|SHOULD|MAY) \| (machine|person) \| (.+) \|$"
)
KEYWORD = re.compile(r"\b(MUST|SHALL|SHOULD|MAY|REQUIRED|RECOMMENDED|OPTIONAL)\b")
#: Implementation names no normative text may use: the reference implementation's
#: product name and its Python packages.
DENY = [
    "Swarm Code Factory",
    "SCF",
    "scf_contracts",
    "scf_db",
    "scf_workflow",
    "scf_agent",
    "scf_coordinator",
    "scf_spec",
    "scf_board",
    "scf_knowledge",
    "scf_integrations",
    "scf_mcp",
    "scf_policy",
    "scf_authz",
    "scf_skill",
    "scf_eval",
    "scf_approval",
    "scf_api",
    "scf_worker",
    "scf_mcp_gateway",
    "scf_orchestration_policy",
    "scf_deploy",
    "scf_auth",
    "scf_marketplace",
    "scf_obs",
    "scf_cli_bridge",
    "scf_world",
    "scf_risk",
    "scf_reader",
]


def _rows() -> list[re.Match[str]]:
    return [m for line in SPEC.splitlines() if (m := ROW.match(line))]


def _normative_text() -> str:
    return SPEC.split("## 10 Implementations")[0]


# --- the document and its index (criteria 2, 3, 8) ---------------------------


def test_every_keyword_is_in_an_identified_requirement() -> None:
    stray = [line for line in SPEC.splitlines() if KEYWORD.search(line) and not ROW.match(line)]
    assert stray == []
    for m in _rows():
        assert m[2] in m[4], f"{m[1]} does not use its keyword {m[2]}"


def test_index_and_document_list_the_same_requirements_once() -> None:
    doc = Counter(m[1] for m in _rows())
    index = Counter(r["id"] for r in INDEX["requirements"])
    assert [i for i, n in doc.items() if n > 1] == []
    assert [i for i, n in index.items() if n > 1] == []
    assert sorted(doc) == sorted(index), "identifiers differ between spec.md and the index"


def test_index_agrees_with_the_document_on_level_keyword_and_check() -> None:
    by_id = {r["id"]: r for r in INDEX["requirements"]}
    for m in _rows():
        entry = by_id[m[1]]
        assert (entry["level"], entry["keyword"], entry["check"]) == (PREFIX[m[1][:3]], m[2], m[3])


def test_four_cumulative_levels_each_with_requirements() -> None:
    assert INDEX["levels"] == LEVELS
    sections = re.findall(r"^### 6\.\d Level (\d): (\w+)$", SPEC, re.M)
    assert sections == [(str(i + 1), level) for i, level in enumerate(LEVELS)]
    assert {r["level"] for r in INDEX["requirements"]} == set(LEVELS)
    assert "each including every requirement of the levels before it" in SPEC


def test_each_level_has_machine_and_person_checks_stated() -> None:
    for level in LEVELS:
        checks = {r["check"] for r in INDEX["requirements"] if r["level"] == level}
        assert checks == {"machine", "person"}, level


def test_normative_text_names_no_implementation() -> None:
    text = _normative_text()
    found = [name for name in DENY if re.search(rf"\b{re.escape(name)}\b", text)]
    assert found == []


# --- schemas and examples (criteria 4, 5, 6) ----------------------------------


def _schema(name: str) -> dict[str, Any]:
    return json.loads((SPEC_DIR / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))


def _errors(name: str, doc: Any) -> list[str]:
    return [e.message for e in Draft202012Validator(_schema(name)).iter_errors(doc)]


def _bundle(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    items = {
        e["type"]: json.loads((root / e["path"]).read_text(encoding="utf-8"))
        for e in manifest["evidence"]
    }
    return manifest, items


def _schema_errors(root: Path) -> list[str]:
    manifest, items = _bundle(root)
    errors = _errors("manifest", manifest)
    for kind, doc in items.items():
        errors += _errors(kind, doc)
    if "attestation" in items:
        statement = json.loads(base64.b64decode(items["attestation"]["payload"]))
        errors += _errors("statement", statement) + _errors(
            "change-provenance", statement.get("predicate")
        )
    return errors


def _digests_match(root: Path) -> bool:
    manifest, _ = _bundle(root)
    return all(
        hashlib.sha256((root / e["path"]).read_bytes()).hexdigest() == e["digest"]["sha256"]
        for e in manifest["evidence"]
    )


def _signature_verifies(root: Path) -> bool:
    key = load_pem_public_key((EXAMPLES / "example-key.pub.pem").read_bytes())
    assert isinstance(key, Ed25519PublicKey)
    env = _bundle(root)[1]["attestation"]
    payload, kind = base64.b64decode(env["payload"]), env["payloadType"].encode()
    pae = b"DSSEv1 %d %s %d %s" % (len(kind), kind, len(payload), payload)
    for sig in env["signatures"]:
        try:
            key.verify(base64.b64decode(sig["sig"]), pae)
            return True
        except InvalidSignature:
            continue
    return False


def _reviewer_is_not_builder(root: Path) -> bool:
    items = _bundle(root)[1]
    predicate = json.loads(base64.b64decode(items["attestation"]["payload"]))["predicate"]
    builders = {b["identity"] for b in predicate["builders"]}
    return items["review-verdict"]["reviewer"]["identity"] not in builders


def _credentials_scoped_to_change(root: Path) -> bool:
    manifest, items = _bundle(root)
    return all(
        c["repository"] == manifest["change"]["repository"] and c["expires_at"] > c["issued_at"]
        for c in items["credential-scope"]["credentials"]
    )


#: The requirement each invalid example breaks, with a check that shows it is broken.
BREAK_CHECKS: dict[str, Callable[[Path], bool]] = {
    "TRC-04": _digests_match,
    "ATT-03": _signature_verifies,
    "VER-11": _reviewer_is_not_builder,
    "CON-04": _credentials_scoped_to_change,
}


def _applies(req: str, level: str) -> bool:
    return LEVELS.index(PREFIX[req[:3]]) <= LEVELS.index(level)


def _invalid() -> list[tuple[str, str]]:
    return [
        (p.stem, p.read_text(encoding="utf-8").strip())
        for p in sorted((EXAMPLES / "invalid").glob("*.breaks"))
    ]


@pytest.mark.parametrize("path", sorted((SPEC_DIR / "schemas").glob("*.schema.json")), ids=str)
def test_every_published_schema_is_a_valid_2020_12_schema(path: Path) -> None:
    schema = json.loads(path.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)


def test_every_manifest_evidence_type_has_a_schema() -> None:
    types = _schema("manifest")["properties"]["evidence"]["items"]["properties"]["type"]["enum"]
    for kind in types:
        assert (SPEC_DIR / "schemas" / f"{kind}.schema.json").is_file(), kind


@pytest.mark.parametrize("level", LEVELS)
def test_valid_example_passes_at_its_level(level: str) -> None:
    root = EXAMPLES / "valid" / level
    assert _bundle(root)[0]["claimed_level"] == level
    assert _schema_errors(root) == []
    for req, check in BREAK_CHECKS.items():
        if _applies(req, level):
            assert check(root), f"valid {level} example fails {req}"


def test_there_is_an_invalid_example_per_level_naming_one_requirement() -> None:
    by_id = {r["id"]: r for r in INDEX["requirements"]}
    broken_levels = set()
    for name, req in _invalid():
        assert req in by_id, f"{name} names {req!r}, which is not in the index"
        assert (EXAMPLES / "invalid" / name / "manifest.json").is_file(), name
        broken_levels.add(by_id[req]["level"])
    assert broken_levels == set(LEVELS)


@pytest.mark.parametrize(("name", "req"), _invalid())
def test_invalid_example_breaks_only_its_named_requirement(name: str, req: str) -> None:
    root = EXAMPLES / "invalid" / name
    level = _bundle(root)[0]["claimed_level"]
    assert _schema_errors(root) == [], "the break must not be a schema error"
    assert not BREAK_CHECKS[req](root), f"{name} does not break {req}"
    for other, check in BREAK_CHECKS.items():
        if other != req and _applies(other, level):
            assert check(root), f"{name} also breaks {other}"


@pytest.mark.parametrize(
    ("schema", "doc"),
    [
        ("decision-record", {"human_decisions": False, "decisions": [{"subject": "change"}]}),
        ("decision-record", {"human_decisions": True, "decisions": []}),
        (
            "outcome-verdict",
            {
                "verdict": "worked",
                "decided_at": "2026-11-21T00:00:00Z",
                "window_days": 7,
                "evidence": [],
            },
        ),
        (
            "credential-scope",
            {
                "credentials": [
                    {
                        "repository": "r",
                        "permissions": {},
                        "issued_at": "t",
                        "expires_at": "t",
                        "token": "x",
                    }
                ]
            },
        ),
    ],
)
def test_schema_rejects_documents_the_specification_forbids(schema: str, doc: Any) -> None:
    assert _errors(schema, doc) != []


def test_metric_with_zero_denominator_must_be_unavailable() -> None:
    metrics = _bundle(EXAMPLES / "valid" / "contained")[1]["metrics"]
    zero = next(m for m in metrics["metrics"] if m["denominator"] == 0)
    assert _errors("metrics", metrics) == []
    assert (
        _errors("metrics", {**metrics, "metrics": [{**zero, "available": True, "value": 0}]}) != []
    )


def test_no_private_key_is_published() -> None:
    for path in SPEC_DIR.rglob("*"):
        if path.is_file():
            assert "PRIVATE KEY" not in path.read_text(encoding="utf-8", errors="ignore"), path


# --- a policy as decider (ADR-0021, #608) -------------------------------------


def test_a_change_a_policy_approved_is_still_valid_at_level_4() -> None:
    """CON-08: the decider is not a builder. CON-09: the person's decision is listed too."""
    root = EXAMPLES / "valid" / "contained-policy-decider"
    manifest, items = _bundle(root)
    assert manifest["claimed_level"] == "contained"
    assert _schema_errors(root) == []
    for req, check in BREAK_CHECKS.items():
        assert check(root), f"the policy-decided example fails {req}"

    record = items["decision-record"]
    by_subject = {d["subject"]: d["decider"] for d in record["decisions"]}
    waiting = {
        c["id"]
        for c in items["criterion-proof"]["criteria"]
        if c["verdict"] == "waiting_for_person"
    }
    assert waiting <= set(by_subject)  # CON-07
    predicate = json.loads(base64.b64decode(items["attestation"]["payload"]))["predicate"]
    builders = {b["identity"] for b in predicate["builders"]}
    assert builders.isdisjoint(d["identity"] for d in by_subject.values())  # CON-08
    assert by_subject["change"]["kind"] == "agent"  # never said to be a person
    assert re.fullmatch(
        r"policy:[a-z0-9._-]+@sha256:[0-9a-f]{64}", by_subject["change"]["identity"]
    )
    people = [d for d in by_subject.values() if d["kind"] == "person"]
    assert record["human_decisions"] is True and len(people) == len(waiting) > 0  # CON-09
