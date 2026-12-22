#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check an evidence bundle against the Software Factory Specification.

    python check_bundle.py BUNDLE [--level LEVEL] [--key PUBLIC_KEY.pem ...]

Prints a JSON report and exits 0 (meets the level), 1 (does not), 2 (refused: bad usage
or a specification version this suite does not implement) or 3 (cannot verify: the
signature's key was not given). It runs offline and needs only ``cryptography`` and
``jsonschema``.

There is one function per machine-checkable requirement, named after it (``trc_01``).
A check returns ``None`` when the requirement holds, returns the reason when it does
not, and raises ``NotTested`` when the bundle gives it nothing to check.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_public_key,
)
from jsonschema import Draft202012Validator

SUPPORTED_VERSIONS = ("0.1",)
LEVELS = ("traceable", "attested", "verified", "contained")
SPEC_ROOT = Path(__file__).resolve().parents[2] / "docs" / "software-factory-spec"

EXIT = {"pass": 0, "fail": 1, "cannot_verify": 3}
EXIT_REFUSED = 2

#: Requirements only a person with the factory's records can check, and why.
NOT_MACHINE_CHECKABLE = {
    "TRC-08": "needs the factory's record of which work item revision the run read",
    "TRC-09": "needs the work item revision itself, which the bundle only identifies",
    "TRC-10": "no program can prove that a file holds no secret and no source text",
    "ATT-07": "needs the factory's own record of which agents and models ran",
    "VER-04": "needs the factory's record of who produced each check result",
    "VER-09": "needs the factory's record of what the auditor was shown",
    "VER-12": "needs the factory's record of what the reviewer was shown",
    "CON-03": "needs the isolation-levels document, which the bundle only identifies",
    "CON-05": "needs the factory's record of every credential it issued to the run",
    "CON-09": "needs the factory's record of every decision people made",
}


class Refused(Exception):
    """The suite will not judge this input at all."""


class NotTested(Exception):
    """The bundle gives this check nothing to work on."""


class CannotVerify(NotTested):
    """The verifier does not hold the key a signature was made with."""


def parse(data: bytes) -> Any:
    """Strict RFC 8259 JSON; ``ValueError`` for anything else."""

    def refuse(constant: str) -> None:
        raise ValueError(f"{constant} is not JSON")

    try:
        return json.loads(data.decode("utf-8"), parse_constant=refuse)
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc


class Bundle:
    """What the checks read. Every file is read once, from inside ``root`` only."""

    def __init__(self, root: Path, spec_dir: Path, keys: list[Ed25519PublicKey]) -> None:
        self.root = root.resolve()
        self.keys = keys
        self._validators = {
            path.name.removesuffix(".schema.json"): Draft202012Validator(
                json.loads(path.read_text(encoding="utf-8"))
            )
            for path in (spec_dir / "schemas").glob("*.schema.json")
        }
        self.manifest_error: str | None = None
        self.manifest: dict[str, Any] = {}
        try:
            manifest = parse(self._resolve("manifest.json").read_bytes())
        except (OSError, ValueError) as exc:
            self.manifest_error = f"manifest.json: {exc}"
        else:
            self.manifest = manifest if isinstance(manifest, dict) else {}
            self.manifest_error = self.schema_error("manifest", manifest)

        self.unreadable: list[str] = []
        self.wrong_digest: list[str] = []
        self.invalid: list[str] = []
        self.present: set[str] = set()
        self.parsed: dict[str, list[Any]] = {}
        self.valid: dict[str, list[dict[str, Any]]] = {}
        for entry in [] if self.manifest_error else self.manifest["evidence"]:
            self._load(entry["type"], entry["path"], entry["digest"]["sha256"])

    def _resolve(self, name: str) -> Path:
        if name.startswith("/") or "\\" in name or re.match(r"[A-Za-z]:", name):
            raise ValueError("not a relative path with / separators")
        try:
            path = (self.root / name).resolve(strict=True)
        except RuntimeError as exc:
            raise ValueError("a loop of links") from exc
        if not path.is_relative_to(self.root):
            raise ValueError("resolves outside the bundle")
        if not path.is_file():
            raise ValueError("not a regular file")
        return path

    def _load(self, kind: str, name: str, digest: str) -> None:
        self.present.add(kind)
        try:
            data = self._resolve(name).read_bytes()
        except OSError as exc:
            self.unreadable.append(f"{name}: {exc.strerror}")
            return
        except ValueError as exc:
            self.unreadable.append(f"{name}: {exc}")
            return
        if hashlib.sha256(data).hexdigest() != digest:
            self.wrong_digest.append(name)
        try:
            doc = parse(data)
        except ValueError as exc:
            self.invalid.append(f"{name}: {exc}")
            return
        self.parsed.setdefault(kind, []).append(doc)
        if error := self.schema_error(kind, doc):
            self.invalid.append(f"{name}: {error}")
        else:
            self.valid.setdefault(kind, []).append(doc)

    def schema_error(self, schema: str, doc: Any) -> str | None:
        """Where ``doc`` first breaks the schema. The value itself is not repeated."""
        for error in self._validators[schema].iter_errors(doc):
            return f"{error.json_path} breaks the {schema} schema ({error.validator})"
        return None

    def missing(self, kind: str) -> str | None:
        return None if kind in self.present else f"the bundle has no {kind} item"

    def items(self, kind: str) -> list[dict[str, Any]]:
        """The valid items of a type; a check that needs one has nothing to do without it."""
        if not self.valid.get(kind):
            raise NotTested(self.missing(kind) or f"no {kind} item is readable and valid")
        return self.valid[kind]

    @property
    def change(self) -> dict[str, str]:
        change: dict[str, str] = self.manifest["change"]
        return change

    def statements(self) -> Iterator[Any]:
        """Each attestation's decoded payload; ``ValueError`` when one is not JSON."""
        for envelope in self.items("attestation"):
            yield parse(base64.b64decode(envelope["payload"], validate=True))

    def valid_statements(self) -> list[dict[str, Any]]:
        if att_02(self) is not None:
            raise NotTested("the attestation's statement is not valid")
        return list(self.statements())

    def predicates(self) -> list[dict[str, Any]]:
        return [statement["predicate"] for statement in self.valid_statements()]

    def builders(self) -> set[str]:
        return {b["identity"] for p in self.predicates() for b in p["builders"]}

    def criteria(self) -> list[dict[str, Any]]:
        return [c for proof in self.items("criterion-proof") for c in proof["criteria"]]

    def checks(self) -> list[dict[str, Any]]:
        return [c for results in self.items("check-results") for c in results["checks"]]


def _listed(problem: str, names: list[str]) -> str | None:
    return f"{problem}: {', '.join(names)}" if names else None


# --- level 1: traceable -------------------------------------------------------


def trc_01(b: Bundle) -> str | None:
    return b.manifest_error


def trc_02(b: Bundle) -> str | None:
    if b.manifest.get("spec_version") in SUPPORTED_VERSIONS:
        return None
    return "the manifest names no specification version"


def trc_03(b: Bundle) -> str | None:
    return _listed("not a regular file inside the bundle", b.unreadable)


def trc_04(b: Bundle) -> str | None:
    if b.unreadable and not b.wrong_digest:
        raise NotTested("not every evidence file could be read")
    return _listed("the digest differs from the manifest's", b.wrong_digest)


def trc_05(b: Bundle) -> str | None:
    if b.unreadable and not b.invalid:
        raise NotTested("not every evidence file could be read")
    return _listed("not valid", b.invalid)


def trc_06(b: Bundle) -> str | None:
    count = sum(e["type"] == "run-record" for e in b.manifest["evidence"])
    return None if count == 1 else f"the bundle has {count} run-record items"


def trc_07(b: Bundle) -> str | None:
    wrong = [
        field
        for record in b.items("run-record")
        for field in ("work_item", "change")
        if record[field] != b.manifest[field]
    ]
    return _listed("the run record differs from the manifest", wrong)


def trc_11(b: Bundle) -> str | None:
    # Read from the parsed file, not only from valid items: the schema enforces this rule
    # too, and an item that breaks it must be reported here as well as under TRC-05.
    wrong = []
    for doc in b.parsed.get("metrics", []):
        metrics = doc.get("metrics") if isinstance(doc, dict) else None
        for m in metrics if isinstance(metrics, list) else []:
            if not isinstance(m, dict) or m.get("denominator") != 0:
                continue
            if m.get("available") is not False or m.get("value") is not None or not m.get("reason"):
                wrong.append(str(m.get("name")))
    return _listed("reported as available with a denominator of zero, or without a reason", wrong)


def trc_12(b: Bundle) -> str | None:
    for doc in b.parsed.get("outcome-verdict", []):
        if not isinstance(doc, dict) or doc.get("verdict") != "worked":
            continue
        evidence = doc.get("evidence")
        signals = [
            e.get("signal")
            for e in (evidence if isinstance(evidence, list) else [])
            if isinstance(e, dict)
        ]
        if "window_closed" not in signals or "health_passed" not in signals:
            return "the outcome is `worked` without both window_closed and health_passed"
    return None


# --- level 2: attested --------------------------------------------------------


def att_01(b: Bundle) -> str | None:
    if b.valid.get("attestation"):
        return None
    return b.missing("attestation") or "the attestation is not a DSSE envelope of that type"


def att_02(b: Bundle) -> str | None:
    try:
        for statement in b.statements():
            error = b.schema_error("statement", statement) or b.schema_error(
                "change-provenance", statement["predicate"]
            )
            if error:
                return error
    except ValueError as exc:
        return f"the payload is not base64-encoded JSON: {exc}"
    return None


def pae(payload_type: bytes, payload: bytes) -> bytes:
    """DSSE v1 pre-authentication encoding."""
    return b"DSSEv1 %d %s %d %s" % (len(payload_type), payload_type, len(payload), payload)


def keyid(key: Ed25519PublicKey) -> str:
    return hashlib.sha256(key.public_bytes(Encoding.Raw, PublicFormat.Raw)).hexdigest()


def _verifies(key: Ed25519PublicKey, sig: str, message: bytes) -> bool:
    try:
        key.verify(base64.b64decode(sig, validate=True), message)
    except (InvalidSignature, ValueError):
        return False
    return True


def att_03(b: Bundle) -> str | None:
    held = {keyid(key) for key in b.keys}
    unknown = None
    for envelope in b.items("attestation"):
        try:
            payload = base64.b64decode(envelope["payload"], validate=True)
        except ValueError:
            return "the payload is not base64"
        message = pae(envelope["payloadType"].encode(), payload)
        signatures = envelope["signatures"]
        # keyid is an unsigned hint, so it never decides that a signature is good; it only
        # tells a bad signature from one made with a key this verifier was not given.
        if any(_verifies(key, s["sig"], message) for key in b.keys for s in signatures):
            continue
        if any(s["keyid"] in held for s in signatures):
            return "no signature verifies with the key it names"
        unknown = ", ".join(s["keyid"] for s in signatures)
    if unknown is not None:
        raise CannotVerify(f"cannot verify: no key was given for keyid {unknown}")
    return None


def att_04(b: Bundle) -> str | None:
    head = b.change["head_revision"]
    for statement in b.valid_statements():
        if not any(head in s["digest"].values() for s in statement["subject"]):
            return "no subject of the statement has the change's head revision as a digest"
    return None


def att_05(b: Bundle) -> str | None:
    expected = {"work_item": b.manifest["work_item"], **b.change}
    wrong = {
        field
        for record in b.items("run-record")
        for predicate in b.predicates()
        for field, value in {**expected, "run_id": record["run_id"]}.items()
        if predicate[field] != value
    }
    return _listed("the predicate differs from the manifest or run record", sorted(wrong))


def att_06(b: Bundle) -> str | None:
    # The schema already requires the policy digest and a builder with an identity.
    if all(any(builder["model"] for builder in p["builders"]) for p in b.predicates()):
        return None
    return "no builder is named with its model"


# --- level 3: verified --------------------------------------------------------


def ver_01(b: Bundle) -> str | None:
    return b.missing("check-results")


def _passed(check: dict[str, Any], b: Bundle) -> bool:
    return check["outcome"] == "passed" and check["revision"] == b.change["head_revision"]


def ver_02(b: Bundle) -> str | None:
    independent = [c for c in b.checks() if c["source"] in ("gate", "ci")]
    if not independent:
        return "no check result has source `gate` or `ci`"
    wrong = [c["id"] for c in independent if not _passed(c, b)]
    return _listed("not passed on the head revision", wrong)


def ver_03(b: Bundle) -> str | None:
    wrong = [c["id"] for c in b.checks() if c["source"] == "gate" and "command_digest" not in c]
    return _listed("no command digest", wrong)


def ver_05(b: Bundle) -> str | None:
    if missing := b.missing("criterion-proof"):
        return missing
    proven = Counter(c["id"] for c in b.criteria())
    listed = Counter(i for record in b.items("run-record") for i in record["criteria"])
    wrong = sorted(i for i in proven | listed if (proven[i], listed[i]) != (1, 1))
    return _listed("not listed exactly once in both the run record and the proof", wrong)


def _supported(c: dict[str, Any], b: Bundle) -> bool:
    if c["kind"] in ("change", "keep"):
        ran = len(c["tests"])
        failed_before = [status is not None and status != 0 for status in c["before"]]
        return (
            0 < ran == len(c["before"]) == len(c["after"])
            and all(status == 0 for status in c["after"])
            and (all(failed_before) if c["kind"] == "change" else c["before"] == [0] * ran)
        )
    if c["kind"] == "check":
        # A result the builder reported counts toward no requirement (section 5.5).
        results = b.valid.get("check-results", [])
        named = [
            r
            for doc in results
            for r in doc["checks"]
            if r["id"] == c.get("check") and r["source"] != "agent"
        ]
        return bool(named) and all(_passed(r, b) for r in named)
    return False  # only a person can judge a `person` criterion


def ver_06(b: Bundle) -> str | None:
    for proof in b.items("criterion-proof"):
        if any(proof[r] != b.change[r] for r in ("base_revision", "head_revision")):
            return "the proof is for revisions other than the change's"
    wrong = [c["id"] for c in b.criteria() if c["verdict"] == "proven" and not _supported(c, b)]
    return _listed("`proven` without the results that support it", wrong)


def ver_07(b: Bundle) -> str | None:
    return _listed("unproven", [c["id"] for c in b.criteria() if c["verdict"] == "unproven"])


def ver_08(b: Bundle) -> str | None:
    builders = b.builders()
    verdicts: dict[str, set[str]] = {}
    for proof in b.items("criterion-proof"):
        audit = proof.get("audit")
        if audit and audit["auditor"]["identity"] not in builders:
            for result in audit["results"]:
                verdicts.setdefault(result["id"], set()).add(result["verdict"])
    wrong = [
        c["id"]
        for c in b.criteria()
        if c["verdict"] == "proven"
        and c["kind"] in ("change", "keep")
        and verdicts.get(c["id"]) != {"passed"}
    ]
    return _listed("no passed audit by an auditor who is not a builder", wrong)


def ver_10(b: Bundle) -> str | None:
    if missing := b.missing("review-verdict"):
        return missing
    head = b.change["head_revision"]
    if any(r["verdict"] == "approve" and r["revision"] == head for r in b.items("review-verdict")):
        return None
    return "no review approves the head revision"


def ver_11(b: Bundle) -> str | None:
    builders = b.builders()
    if any(r["reviewer"]["identity"] in builders for r in b.items("review-verdict")):
        return "the reviewer is a builder of the change"
    return None


# --- level 4: contained -------------------------------------------------------


def con_01(b: Bundle) -> str | None:
    if missing := b.missing("isolation-declaration"):
        return missing
    declared = {d["tier"] for d in b.items("isolation-declaration")}
    if declared == {p.get("isolation_tier") for p in b.predicates()}:
        return None
    return "the declared tier differs from the signed predicate's"


def con_02(b: Bundle) -> str | None:
    declarations = b.items("isolation-declaration")
    schema = b._validators["isolation-declaration"].schema
    entry = schema["properties"]["attempt_classes"]["items"]
    classes = sorted(entry["properties"]["class"]["enum"])
    if all(sorted(c["class"] for c in d["attempt_classes"]) == classes for d in declarations):
        return None
    return "an attempt class is missing or has more than one status"


def _expires_after_issue(credential: dict[str, Any]) -> bool:
    try:
        issued, expires = (
            datetime.fromisoformat(credential[field]) for field in ("issued_at", "expires_at")
        )
        return expires > issued
    except (ValueError, TypeError):  # not a timestamp, or only one has an offset
        return False


def con_04(b: Bundle) -> str | None:
    if missing := b.missing("credential-scope"):
        return missing
    credentials = [c for scope in b.items("credential-scope") for c in scope["credentials"]]
    if any(c["repository"] != b.change["repository"] for c in credentials):
        return "a credential names a repository other than the change's"
    if not all(_expires_after_issue(c) for c in credentials):
        return "a credential does not expire after it was issued"
    return None


def con_06(b: Bundle) -> str | None:
    return b.missing("decision-record")


def con_07(b: Bundle) -> str | None:
    waiting = [c["id"] for c in b.criteria() if c["verdict"] == "waiting_for_person"]
    decided = {d["subject"] for r in b.items("decision-record") for d in r["decisions"]}
    return _listed("no decision on", [i for i in waiting if i not in decided])


def con_08(b: Bundle) -> str | None:
    builders = b.builders()
    records = b.items("decision-record")
    if any(d["decider"]["identity"] in builders for r in records for d in r["decisions"]):
        return "a decider is a builder of the change"
    return None


CHECKS: dict[str, Callable[[Bundle], str | None]] = {
    name.upper().replace("_", "-"): function
    for name, function in list(globals().items())
    if re.fullmatch(r"(trc|att|ver|con)_\d\d", name)
}


def requirement_index(spec_dir: Path) -> list[tuple[str, str]]:
    """``(identifier, level)`` per requirement. One flow mapping a line, so no YAML parser."""
    text = (spec_dir / "requirements.yaml").read_text(encoding="utf-8")
    return re.findall(r"^\s+- \{id: ([A-Z]{3}-\d\d), level: (\w+),", text, re.M)


def _status(identifier: str, bundle: Bundle) -> tuple[str, str | None]:
    if identifier in NOT_MACHINE_CHECKABLE:
        return "not_tested", f"needs a person: {NOT_MACHINE_CHECKABLE[identifier]}"
    if identifier not in CHECKS:
        return "not_tested", "this suite has no check for this requirement"
    if bundle.manifest_error and identifier not in ("TRC-01", "TRC-02"):
        return "not_tested", "the manifest is not valid"
    try:
        reason = CHECKS[identifier](bundle)
    except NotTested as exc:
        return "not_tested", str(exc)
    return ("fail", reason) if reason else ("pass", None)


def check_bundle(
    root: Path,
    keys: list[Ed25519PublicKey],
    level: str | None = None,
    spec_root: Path = SPEC_ROOT,
) -> dict[str, Any]:
    """The report on the bundle at ``root``, judged at ``level`` (default: its own claim)."""
    if not root.is_dir():
        raise Refused(f"{root} is not a directory")
    spec_dir = spec_root / f"v{SUPPORTED_VERSIONS[-1]}"
    if not (spec_dir / "requirements.yaml").is_file():
        raise Refused(f"the published specification is not at {spec_dir}")
    bundle = Bundle(root, spec_dir, keys)
    version = bundle.manifest.get("spec_version")
    if isinstance(version, str) and version not in SUPPORTED_VERSIONS:
        raise Refused(
            f"the bundle follows specification version {version!r}; "
            f"this suite implements {', '.join(SUPPORTED_VERSIONS)}"
        )

    requirements: list[dict[str, Any]] = []
    for identifier, requirement_level in requirement_index(spec_dir):
        status, reason = _status(identifier, bundle)
        requirements.append(
            {
                "id": identifier,
                "level": requirement_level,
                "status": status,
                "reason": reason,
            }
        )

    highest = None
    for candidate in LEVELS:
        if any(
            r["status"] != "pass"
            for r in requirements
            if r["level"] == candidate and r["id"] not in NOT_MACHINE_CHECKABLE
        ):
            break
        highest = candidate

    claimed = None if bundle.manifest_error else bundle.manifest["claimed_level"]
    target = level or claimed or LEVELS[0]
    in_scope = LEVELS[: LEVELS.index(target) + 1]
    if highest in LEVELS[len(in_scope) - 1 :]:
        result = "pass"
    elif any(r["status"] == "fail" and r["level"] in in_scope for r in requirements):
        result = "fail"
    else:
        result = "cannot_verify"
    return {
        "spec_version": SUPPORTED_VERSIONS[-1],
        "claimed_level": claimed,
        "checked_level": target,
        "result": result,
        "highest_level": highest,
        "requirements": requirements,
    }


def load_key(path: Path) -> Ed25519PublicKey:
    try:
        key = load_pem_public_key(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise Refused(f"{path} is not a readable PEM public key") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise Refused(f"{path} is not an Ed25519 public key")
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("bundle", type=Path, help="the bundle directory")
    parser.add_argument("--level", choices=LEVELS, help="default: the level the bundle claims")
    parser.add_argument(
        "--key", type=Path, action="append", default=[], help="an Ed25519 public key (PEM)"
    )
    parser.add_argument(
        "--spec-root", type=Path, default=SPEC_ROOT, help="the directory that holds v0.1/"
    )
    args = parser.parse_args(argv)
    try:
        keys = [load_key(path) for path in args.key]
        report = check_bundle(args.bundle, keys, args.level, args.spec_root)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    print(json.dumps(report, indent=2))
    return EXIT[report["result"]]


if __name__ == "__main__":
    sys.exit(main())
