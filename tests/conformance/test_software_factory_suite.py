"""The conformance suite of the Software Factory Specification (#217).

The suite is loaded by path: it is not part of any installed package.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import json
import re
import shutil
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SUITE_DIR = ROOT / "conformance" / "software_factory"
SPEC_DIR = ROOT / "docs" / "software-factory-spec" / "v0.1"
EXAMPLES = SPEC_DIR / "examples"
KEY = EXAMPLES / "example-key.pub.pem"
INDEX = yaml.safe_load((SPEC_DIR / "requirements.yaml").read_text(encoding="utf-8"))
REPORT_SCHEMA = json.loads((SPEC_DIR / "schemas" / "report.schema.json").read_text())

_spec = importlib.util.spec_from_file_location("sfs_check_bundle", SUITE_DIR / "check_bundle.py")
assert _spec and _spec.loader
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)

Run = Callable[..., tuple[int, dict[str, Any]]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Run:
    """Run the command with the network off; the exit status and the report."""

    def no_network(*_: object, **__: object) -> None:
        raise AssertionError("the suite opened a socket")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    def _run(bundle: Path, *args: str, key: Path | None = KEY) -> tuple[int, dict[str, Any]]:
        status = suite.main([str(bundle), *(["--key", str(key)] if key else []), *args])
        report = json.loads(capsys.readouterr().out)
        assert [e.message for e in Draft202012Validator(REPORT_SCHEMA).iter_errors(report)] == []
        assert [r["id"] for r in report["requirements"]] == [r["id"] for r in INDEX["requirements"]]
        return status, report

    return _run


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    """A copy of the valid `contained` example to alter."""
    return Path(shutil.copytree(EXAMPLES / "valid" / "contained", tmp_path / "bundle"))


def _failed(report: dict[str, Any], *, in_scope: bool = True) -> set[str]:
    scope = suite.LEVELS[: suite.LEVELS.index(report["checked_level"]) + 1]
    return {
        r["id"]
        for r in report["requirements"]
        if r["status"] == "fail" and (not in_scope or r["level"] in scope)
    }


def _of(report: dict[str, Any], identifier: str) -> dict[str, Any]:
    return next(r for r in report["requirements"] if r["id"] == identifier)


def _edit(root: Path, name: str, change: Callable[[Any], None]) -> None:
    path = root / name
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))


def _edit_item(root: Path, kind: str, change: Callable[[Any], None]) -> None:
    """Alter an item and record its new digest, so only the altered content is wrong."""
    path = root / "evidence" / f"{kind}.json"
    _edit(root, f"evidence/{kind}.json", change)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def redigest(manifest: Any) -> None:
        next(e for e in manifest["evidence"] if e["type"] == kind)["digest"]["sha256"] = digest

    _edit(root, "manifest.json", redigest)


def _drop_item(root: Path, kind: str) -> None:
    def drop(manifest: Any) -> None:
        manifest["evidence"] = [e for e in manifest["evidence"] if e["type"] != kind]

    _edit(root, "manifest.json", drop)


# --- the published examples (criteria 1, 2, 3) --------------------------------


@pytest.mark.parametrize("path", sorted((EXAMPLES / "valid").iterdir()), ids=lambda p: p.name)
def test_valid_example_passes_at_its_stated_level(run: Run, path: Path) -> None:
    claimed = json.loads((path / "manifest.json").read_text())["claimed_level"]
    status, report = run(path)
    assert status == 0
    assert report["result"] == "pass"
    assert report["highest_level"] == report["claimed_level"] == claimed
    assert _failed(report) == set()


@pytest.mark.parametrize(
    "breaks", sorted((EXAMPLES / "invalid").glob("*.breaks")), ids=lambda p: p.stem
)
def test_invalid_example_fails_only_the_requirement_it_names(run: Run, breaks: Path) -> None:
    status, report = run(breaks.with_suffix(""))
    assert status == 1
    assert _failed(report) == {breaks.read_text().strip()}


def test_an_invalid_report_is_not_accepted_by_the_report_schema(run: Run) -> None:
    _, report = run(EXAMPLES / "valid" / "attested")
    failed = next(r for r in report["requirements"] if r["status"] == "fail")
    failed["reason"] = None
    assert list(Draft202012Validator(REPORT_SCHEMA).iter_errors(report))


# --- alterations (criterion 4) ------------------------------------------------


def test_one_altered_byte_in_the_signed_payload_fails_the_signature(run: Run, bundle: Path) -> None:
    def flip(envelope: Any) -> None:
        payload = bytearray(base64.b64decode(envelope["payload"]))
        at = payload.index(b"container") + len(b"containe")
        payload[at] ^= 1
        envelope["payload"] = base64.b64encode(payload).decode()

    _edit_item(bundle, "attestation", flip)
    status, report = run(bundle, "--level", "attested")
    assert status == 1
    assert _failed(report) == {"ATT-03"}


def test_an_item_altered_after_the_manifest_was_written_fails_the_digest(
    run: Run, bundle: Path
) -> None:
    _edit(bundle, "evidence/review-verdict.json", lambda doc: None)  # same JSON, other bytes
    status, report = run(bundle)
    assert status == 1
    assert _failed(report) == {"TRC-04"}
    assert "review-verdict.json" in _of(report, "TRC-04")["reason"]


# --- levels (criterion 5) -----------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "requirement", "highest"),
    [
        ("run-record", "TRC-06", None),
        ("attestation", "ATT-01", "traceable"),
        ("check-results", "VER-01", "attested"),
        ("criterion-proof", "VER-05", "attested"),
        ("review-verdict", "VER-10", "attested"),
        ("isolation-declaration", "CON-01", "verified"),
        ("credential-scope", "CON-04", "verified"),
        ("decision-record", "CON-06", "verified"),
    ],
)
def test_a_missing_item_fails_its_requirement_and_caps_the_level(
    run: Run, bundle: Path, kind: str, requirement: str, highest: str | None
) -> None:
    _drop_item(bundle, kind)
    status, report = run(bundle)
    assert status == 1
    assert requirement in _failed(report)
    assert report["highest_level"] == highest


def test_level_option_judges_the_bundle_at_that_level(run: Run, bundle: Path) -> None:
    _drop_item(bundle, "decision-record")
    status, report = run(bundle, "--level", "verified")
    assert (status, report["checked_level"], report["claimed_level"]) == (
        0,
        "verified",
        "contained",
    )


# --- each remaining rule, broken alone (criteria 6 and 8) ---------------------


def _set(path: str, value: Any) -> Callable[[Any], None]:
    def change(doc: Any) -> None:
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        for part in parents:
            doc = doc[part]
        doc[last] = value

    return change


BUILDER = "example-agent:example-model-1"


@pytest.mark.parametrize(
    ("kind", "change", "failed"),
    [
        ("review-verdict", _set("verdict", "maybe"), {"TRC-05"}),
        ("run-record", _set("work_item.revision", "4"), {"TRC-07"}),
        ("run-record", _set("run_id", "run-0043"), {"ATT-05"}),
        ("metrics", _set("metrics.1.available", True), {"TRC-05", "TRC-11"}),
        ("outcome-verdict", _set("verdict", "worked"), {"TRC-05", "TRC-12"}),
        ("check-results", _set("checks.1.outcome", "pending"), {"VER-02"}),
        ("check-results", _set("checks.1.revision", "older"), {"VER-02"}),
        ("check-results", lambda d: d["checks"][0].pop("command_digest"), {"VER-03"}),
        ("criterion-proof", lambda d: d["criteria"].append(d["criteria"][0]), {"VER-05"}),
        ("criterion-proof", _set("criteria.0.before", [0]), {"VER-06"}),
        ("criterion-proof", _set("criteria.0.before", [None]), {"VER-06"}),
        ("criterion-proof", _set("criteria.0.after", [1]), {"VER-06"}),
        ("criterion-proof", _set("criteria.0.tests", []), {"VER-06"}),
        ("criterion-proof", _set("criteria.1.before", [1]), {"VER-06"}),
        ("criterion-proof", _set("criteria.2.check", "lint"), {"VER-06"}),  # agent-reported
        ("criterion-proof", _set("criteria.3.verdict", "proven"), {"VER-06"}),
        ("criterion-proof", _set("head_revision", "older"), {"VER-06"}),
        ("criterion-proof", _set("criteria.0.verdict", "unproven"), {"VER-07"}),
        ("criterion-proof", _set("audit.results.0.verdict", "failed"), {"VER-08"}),
        ("criterion-proof", _set("audit.auditor.identity", BUILDER), {"VER-08"}),
        ("review-verdict", _set("verdict", "request_changes"), {"VER-10"}),
        ("review-verdict", _set("revision", "older"), {"VER-10"}),
        ("review-verdict", _set("reviewer.identity", BUILDER), {"VER-11"}),
        ("isolation-declaration", _set("tier", "vm"), {"CON-01"}),
        ("isolation-declaration", lambda d: d["attempt_classes"].pop(), {"CON-02"}),
        (
            "isolation-declaration",
            lambda d: d["attempt_classes"].append({"class": "time_limit", "status": "not_tested"}),
            {"CON-02"},
        ),
        (
            "credential-scope",
            _set("credentials.0.expires_at", "2026-11-20T09:00:00Z"),
            {"CON-04"},
        ),
        ("credential-scope", _set("credentials.0.expires_at", "later"), {"CON-04"}),
        ("decision-record", _set("decisions.0.subject", "change"), {"CON-07"}),
        ("decision-record", _set("decisions.0.decider.identity", BUILDER), {"CON-08"}),
    ],
)
def test_one_broken_rule_fails_exactly_its_requirement(
    run: Run, bundle: Path, kind: str, change: Callable[[Any], None], failed: set[str]
) -> None:
    _edit_item(bundle, kind, change)
    status, report = run(bundle)
    assert status == 1
    assert _failed(report) == failed


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        (_set("predicateType", "https://example.com/other"), {"ATT-02"}),
        (_set("predicate.policy_digest", {"sha256": "short"}), {"ATT-02"}),
        (_set("subject.0.digest", {"gitCommit": "older"}), {"ATT-04"}),
        (_set("predicate.base_revision", "older"), {"ATT-05"}),
        (_set("predicate.builders.0.model", None), {"ATT-06"}),
    ],
)
def test_a_correctly_signed_statement_must_still_say_the_right_thing(
    run: Run, bundle: Path, tmp_path: Path, change: Callable[[Any], None], failed: set[str]
) -> None:
    key = _resign(bundle, tmp_path, change)
    status, report = run(bundle, key=key)
    assert status == 1
    assert _failed(report) == failed


def _resign(bundle: Path, tmp_path: Path, change: Callable[[Any], None]) -> Path:
    private = Ed25519PrivateKey.generate()
    public = private.public_key()

    def sign(envelope: Any) -> None:
        statement = json.loads(base64.b64decode(envelope["payload"]))
        change(statement)
        payload = json.dumps(statement).encode()
        kind = envelope["payloadType"].encode()
        message = b"DSSEv1 %d %s %d %s" % (len(kind), kind, len(payload), payload)
        envelope["payload"] = base64.b64encode(payload).decode()
        envelope["signatures"] = [
            {
                "keyid": hashlib.sha256(
                    public.public_bytes(Encoding.Raw, PublicFormat.Raw)
                ).hexdigest(),
                "sig": base64.b64encode(private.sign(message)).decode(),
            }
        ]

    _edit_item(bundle, "attestation", sign)
    path = tmp_path / "other.pub.pem"
    path.write_bytes(public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    return path


# --- cannot verify, refused (criterion 7) -------------------------------------


@pytest.mark.parametrize("give_wrong_key", [True, False])
def test_an_unknown_key_is_cannot_verify_not_tampered(
    run: Run, bundle: Path, tmp_path: Path, give_wrong_key: bool
) -> None:
    other = _resign(Path(shutil.copytree(bundle, tmp_path / "x")), tmp_path, lambda s: None)
    status, report = run(bundle, key=other if give_wrong_key else None)
    assert (status, report["result"], report["highest_level"]) == (3, "cannot_verify", "traceable")
    assert _failed(report) == set()
    assert _of(report, "ATT-03")["status"] == "not_tested"
    assert "cannot verify" in _of(report, "ATT-03")["reason"]


def test_an_unknown_version_is_refused_by_name(
    bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(bundle, "manifest.json", _set("spec_version", "0.2"))
    assert suite.main([str(bundle)]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "'0.2'" in out.err and "implements 0.1" in out.err


def test_a_key_that_is_not_a_key_is_refused(bundle: Path) -> None:
    assert suite.main([str(bundle), "--key", str(bundle / "manifest.json")]) == 2


# --- every requirement is covered (criterion 8) -------------------------------


def test_every_requirement_has_a_check_or_a_reason_it_has_none() -> None:
    machine = {r["id"] for r in INDEX["requirements"] if r["check"] == "machine"}
    person = {r["id"] for r in INDEX["requirements"] if r["check"] == "person"}
    assert set(suite.CHECKS) == machine
    assert set(suite.NOT_MACHINE_CHECKABLE) == person
    assert all(suite.NOT_MACHINE_CHECKABLE.values())


def test_the_suite_reads_the_index_as_yaml_does() -> None:
    assert suite.requirement_index(SPEC_DIR) == [
        (r["id"], r["level"]) for r in INDEX["requirements"]
    ]


# --- independence (criteria 9, 10, 13) ----------------------------------------


def test_the_suite_imports_only_the_standard_library_and_its_two_packages() -> None:
    sources = list(SUITE_DIR.rglob("*.py"))
    assert sources
    for path in sources:
        names = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module
                names.add(node.module.split(".")[0])
        assert not [n for n in names if n.startswith("scf_")]
        assert names <= set(sys.stdlib_module_names) | {"cryptography", "jsonschema"}


@pytest.mark.parametrize("how", ["parent", "absolute", "link", "directory", "missing"])
def test_a_path_that_leaves_the_bundle_is_refused(
    run: Run, bundle: Path, tmp_path: Path, how: str
) -> None:
    item = bundle / "evidence" / "metrics.json"
    outside = Path(shutil.copy(item, tmp_path / "outside.json"))
    name = "evidence/metrics.json"
    if how == "link":
        item.unlink()
        item.symlink_to(outside)
    else:
        name = {
            "parent": "../outside.json",
            "absolute": str(outside),
            "directory": "evidence",
            "missing": "evidence/none.json",
        }[how]

    def point(manifest: Any) -> None:
        next(e for e in manifest["evidence"] if e["type"] == "metrics")["path"] = name

    _edit(bundle, "manifest.json", point)
    status, report = run(bundle)
    assert status == 1
    assert _failed(report) == {"TRC-03"}
    assert _of(report, "TRC-04")["status"] == "not_tested"  # it was never read


def test_a_manifest_linked_from_outside_is_not_read(run: Run, bundle: Path, tmp_path: Path) -> None:
    outside = shutil.move(bundle / "manifest.json", tmp_path / "manifest.json")
    (bundle / "manifest.json").symlink_to(outside)
    status, report = run(bundle)
    assert status == 1
    assert _failed(report) == {"TRC-01", "TRC-02"}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff",
        b"[]",
        b"null",
        b'{"spec_version": 1}',
        b"NaN",
        b"[" * 200_000,
    ],
    ids=["empty", "not-utf8", "list", "null", "wrong-type", "nan", "deep"],
)
def test_malformed_input_is_a_failure_and_never_an_exception(
    run: Run, bundle: Path, data: bytes
) -> None:
    (bundle / "evidence" / "metrics.json").write_bytes(data)
    assert run(bundle)[0] == 1
    (bundle / "manifest.json").write_bytes(data)
    status, report = run(bundle)
    assert status == 1
    assert "TRC-01" in _failed(report)
    assert report["highest_level"] is None


def test_a_payload_that_is_not_base64_or_json_fails(run: Run, bundle: Path) -> None:
    for payload, failed in [("%%%", {"ATT-02", "ATT-03"}), ("e30=", {"ATT-02", "ATT-03"})]:
        _edit_item(bundle, "attestation", _set("payload", payload))
        status, report = run(bundle, "--level", "attested")
        assert status == 1
        assert _failed(report) == failed


def test_the_suite_carries_its_licence() -> None:
    assert "Apache License, Version 2.0" in (SUITE_DIR / "NOTICE").read_text()
    assert re.search(
        r"licensed under the\s+\[Apache License", (SUITE_DIR / "README.md").read_text()
    )
    for path in SUITE_DIR.rglob("*.py"):
        assert "SPDX-License-Identifier: Apache-2.0" in path.read_text(), path
