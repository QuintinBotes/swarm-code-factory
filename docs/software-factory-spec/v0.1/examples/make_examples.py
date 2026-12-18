"""Regenerate the example evidence bundles of the Software Factory Specification v0.1.

Run with ``python make_examples.py`` (needs ``cryptography``). Every run makes a fresh
Ed25519 key, writes its public key to ``example-key.pub.pem``, signs the examples with
it and throws the private key away, so no private key is ever committed.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HERE = Path(__file__).resolve().parent
LEVELS = ("traceable", "attested", "verified", "contained")
PREDICATE_TYPE = (
    "https://github.com/QuintinBotes/swarm-code-factory/blob/main/docs/"
    "software-factory-spec/v0.1/spec.md#54-attestation"
)
REPO = "https://git.example.com/acme/widgets"
BASE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
HEAD = "9f2c1e7a5d3b8c0e6f4a2d1b9c8e7f6a5b4c3d2e"
WORK_ITEM = {"source": "https://tracker.example.com/acme", "id": "WID-42", "revision": "3"}
CHANGE = {"repository": REPO, "base_revision": BASE, "head_revision": HEAD}
BUILDER = {"identity": "example-agent:example-model-1", "model": "example-model-1"}
REVIEWER = {"identity": "example-reviewer:other-model-2", "kind": "agent", "model": "other-model-2"}
PERSON = {"identity": "person:7f3a", "kind": "person"}
#: A versioned policy that decides is a decider like any other, and not a person.
POLICY = {
    "identity": "policy:low-risk@sha256:" + hashlib.sha256(b"example low-risk policy").hexdigest(),
    "kind": "agent",
}
ATTEMPT_CLASSES = [
    "filesystem_outside_root",
    "other_run_access",
    "host_mount_or_device",
    "privilege_gain",
    "network_egress",
    "control_endpoint",
    "process_exhaustion",
    "memory_exhaustion",
    "disk_exhaustion",
    "output_flood",
    "time_limit",
]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE v1 pre-authentication encoding."""
    t = payload_type.encode()
    return b"DSSEv1 %d %s %d %s" % (len(t), t, len(payload), payload)


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def envelope(key: Ed25519PrivateKey, payload: bytes) -> dict[str, Any]:
    payload_type = "application/vnd.in-toto+json"
    raw_public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return {
        "payloadType": payload_type,
        "payload": base64.b64encode(payload).decode(),
        "signatures": [
            {
                "keyid": sha256(raw_public),
                "sig": base64.b64encode(key.sign(pae(payload_type, payload))).decode(),
            }
        ],
    }


def items(level: str, key: Ed25519PrivateKey) -> dict[str, dict[str, Any]]:
    """The evidence items, by type, that a bundle meeting ``level`` carries."""
    rank = LEVELS.index(level)
    out: dict[str, dict[str, Any]] = {
        "run-record": {
            "run_id": "run-0042",
            "work_item": WORK_ITEM,
            "change": CHANGE,
            "criteria": ["AC-1", "AC-2", "AC-3", "AC-4"],
            "started_at": "2026-11-20T09:00:00Z",
            "finished_at": "2026-11-20T09:41:00Z",
        }
    }
    if rank >= 1:
        statement = {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": REPO, "digest": {"gitCommit": HEAD}}],
            "predicateType": PREDICATE_TYPE,
            "predicate": {
                "work_item": WORK_ITEM,
                "repository": REPO,
                "base_revision": BASE,
                "head_revision": HEAD,
                "run_id": "run-0042",
                "builders": [BUILDER],
                "policy_digest": {"sha256": sha256(b"example policy")},
                "isolation_tier": "container",
            },
        }
        out["attestation"] = envelope(key, canonical(statement))
    if rank >= 2:
        out["check-results"] = {
            "checks": [
                {
                    "id": "unit-tests",
                    "outcome": "passed",
                    "source": "gate",
                    "revision": HEAD,
                    "command_digest": {"sha256": sha256(b"make test")},
                },
                {
                    "id": "ci/build",
                    "outcome": "passed",
                    "source": "ci",
                    "revision": HEAD,
                    "conclusion": "success",
                },
                {"id": "lint", "outcome": "passed", "source": "agent", "revision": HEAD},
            ]
        }
        out["criterion-proof"] = {
            "base_revision": BASE,
            "head_revision": HEAD,
            "criteria": [
                {
                    "id": "AC-1",
                    "kind": "change",
                    "tests": ["tests/test_export.py::test_csv_header"],
                    "before": [1],
                    "after": [0],
                    "verdict": "proven",
                    "reason": None,
                },
                {
                    "id": "AC-2",
                    "kind": "keep",
                    "tests": ["tests/test_export.py::test_json_unchanged"],
                    "before": [0],
                    "after": [0],
                    "verdict": "proven",
                    "reason": None,
                },
                {
                    "id": "AC-3",
                    "kind": "check",
                    "tests": [],
                    "check": "unit-tests",
                    "before": [],
                    "after": [],
                    "verdict": "proven",
                    "reason": None,
                },
                {
                    "id": "AC-4",
                    "kind": "person",
                    "tests": [],
                    "before": [],
                    "after": [],
                    "verdict": "waiting_for_person",
                    "reason": None,
                },
            ],
            "audit": {
                "auditor": REVIEWER,
                "results": [
                    {"id": "AC-1", "verdict": "passed"},
                    {"id": "AC-2", "verdict": "passed"},
                ],
            },
        }
        out["review-verdict"] = {"revision": HEAD, "reviewer": REVIEWER, "verdict": "approve"}
    if rank >= 3:
        out["isolation-declaration"] = {
            "tier": "container",
            "levels_document": {
                "uri": "https://factory.example.com/isolation-levels",
                "digest": {"sha256": sha256(b"example isolation levels")},
            },
            "attempt_classes": [
                {"class": c, "status": "not_tested" if c == "control_endpoint" else "contained"}
                for c in ATTEMPT_CLASSES
            ],
        }
        out["credential-scope"] = {
            "credentials": [
                {
                    "repository": REPO,
                    "permissions": {"contents": "write", "pull_requests": "write"},
                    "issued_at": "2026-11-20T09:38:00Z",
                    "expires_at": "2026-11-20T10:38:00Z",
                }
            ]
        }
        out["decision-record"] = {
            "human_decisions": True,
            "decisions": [
                {
                    "subject": "AC-4",
                    "decider": PERSON,
                    "decision": "approved",
                    "decided_at": "2026-11-20T11:02:00Z",
                    "rationale": "The wording of the export dialog reads as agreed.",
                }
            ],
        }
        out["metrics"] = {
            "window": {"since": "2026-10-21T00:00:00Z", "until": "2026-11-20T00:00:00Z"},
            "definitions": {
                "uri": "https://factory.example.com/metric-definitions",
                "digest": {"sha256": sha256(b"example metric definitions")},
            },
            "metrics": [
                {
                    "name": "autonomous_merge_rate",
                    "value": 0.4,
                    "numerator": 4,
                    "denominator": 10,
                    "sample_size": 10,
                    "available": True,
                    "reason": None,
                },
                {
                    "name": "revert_rate",
                    "value": None,
                    "numerator": 0,
                    "denominator": 0,
                    "sample_size": 0,
                    "available": False,
                    "reason": "no landed change in the window",
                },
            ],
        }
        out["outcome-verdict"] = {
            "verdict": "pending",
            "decided_at": "2026-11-21T00:00:00Z",
            "window_days": 7,
            "evidence": [{"signal": "window_open", "at": None, "ref": None}],
        }
    return out


def write_bundle(root: Path, level: str, evidence: dict[str, dict[str, Any]]) -> dict[str, Any]:
    entries = []
    for kind, body in evidence.items():
        rel = f"evidence/{kind}.json"
        data = (json.dumps(body, indent=2) + "\n").encode()
        (root / "evidence").mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
        entries.append({"type": kind, "path": rel, "digest": {"sha256": sha256(data)}})
    manifest = {
        "spec_version": "0.1",
        "claimed_level": level,
        "factory": {"name": "Example Factory", "version": "1.0.0"},
        "work_item": WORK_ITEM,
        "change": CHANGE,
        "evidence": entries,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def invalid(name: str, breaks: str, level: str, evidence: dict[str, dict[str, Any]]) -> Path:
    root = HERE / "invalid" / name
    write_bundle(root, level, evidence)
    (HERE / "invalid" / f"{name}.breaks").write_text(breaks + "\n")
    return root


def main() -> None:
    key = Ed25519PrivateKey.generate()
    for sub in ("valid", "invalid"):
        shutil.rmtree(HERE / sub, ignore_errors=True)
    (HERE / "example-key.pub.pem").write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    for level in LEVELS:
        write_bundle(HERE / "valid" / level, level, items(level, key))

    # A policy approved the change itself; a person still decided the criterion that
    # waited for one, so the bundle lists both (CON-07, CON-08, CON-09).
    ev = items("contained", key)
    ev["decision-record"]["decisions"].append(
        {
            "subject": "change",
            "decider": POLICY,
            "decision": "approved",
            "decided_at": "2026-11-20T11:03:00Z",
            "rationale": "The change is classified low and met every check.",
        }
    )
    write_bundle(HERE / "valid" / "contained-policy-decider", "contained", ev)

    # TRC-04: the run record changes after the manifest recorded its digest.
    root = invalid("traceable-digest-mismatch", "TRC-04", "traceable", items("traceable", key))
    record = root / "evidence" / "run-record.json"
    record.write_text(record.read_text().replace("09:41:00Z", "09:42:00Z"))

    # ATT-03: one byte added to the signed payload after signing; still the same JSON.
    ev = items("attested", key)
    payload = base64.b64decode(ev["attestation"]["payload"]) + b" "
    ev["attestation"]["payload"] = base64.b64encode(payload).decode()
    invalid("attested-payload-altered", "ATT-03", "attested", ev)

    # VER-11: the reviewer is the builder.
    ev = items("verified", key)
    ev["review-verdict"]["reviewer"] = {**BUILDER, "kind": "agent"}
    invalid("verified-reviewer-is-builder", "VER-11", "verified", ev)

    # CON-04: a credential the run held reached another repository.
    ev = items("contained", key)
    scope = copy.deepcopy(ev["credential-scope"])
    scope["credentials"][0]["repository"] = "https://git.example.com/acme/billing"
    ev["credential-scope"] = scope
    invalid("contained-credential-other-repository", "CON-04", "contained", ev)


if __name__ == "__main__":
    main()
