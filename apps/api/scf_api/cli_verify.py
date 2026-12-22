"""``scf-verify`` CLI — offline/DB-backed attestation & audit-chain verifier.

Runnable as ``python -m scf_api.cli_verify`` (wired as the ``scf-verify``
console script; conforms to the repo's ``cli_<name>.py`` sibling convention —
cli_bench / cli_cost / cli_marketplace). Four mutually-exclusive verification modes,
all of which exit **non-zero on any verification failure** so they can gate a release,
and a fifth that writes a run's evidence for someone else to check:

- ``--attestation <file|->`` — offline DSSE verification of a
  :class:`~scf_contracts.attestation.DsseEnvelope` JSON (from a file or
  stdin). Re-derives the PAE and checks the Ed25519 signature against the
  supplied ``--public-key`` (or the public half of ``SCF_ATTEST_SIGNING_KEY``,
  mirroring ``scf_obs.attest.signing``). No database or network.
- ``--run <id>`` — DB-backed: load every stored :class:`Attestation` of a
  workflow/agent run (or only ``--attestation-id``), re-derive each
  ``payload_hash`` from the envelope's PAE and confirm it matches the recorded
  column, then verify the signature. It reports a head commit attested when its
  pull request opened but not yet once CI was read (#394); that alone is no
  failure. Needs a database (``--database-url`` / ``SCF_DATABASE_URL``).
- ``--audit-export <ndjson>`` — offline re-walk of an F39 audit-chain export
  (``AuditService.export_ndjson`` output). Recomputes each row's
  ``payload_hash``/``entry_hash`` via the shared pure helpers
  (:func:`scf_contracts.audit.compute_entry_hash` /
  :func:`~scf_contracts.audit.compute_payload_hash`) and re-checks the
  per-workspace ``prev_hash`` linkage — mirroring ``scf_db.audit.chain``'s
  verifier from the exported dicts rather than live ORM rows.
- ``--observability-audit <json>`` — offline check of what ``GET
  /observability/audit`` answered, the chain that holds approval decisions (#209).
  That chain runs across workspaces and an answer holds one workspace's, so the
  entries in between are missing: the result says how much of the chain it covers.
- ``--export-evidence <id> --workspace <id> --out <dir>`` — DB-backed: write a
  completed workflow run's evidence as a Software Factory Specification bundle (#218).

The DB modes return exit ``3`` (not ``1``) when no database is configured, so a
"can't check" is distinguishable from a "checked and it's tampered" failure —
same convention as the parked-path exit in ``cli_bench`` / ``cli_cost``.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scf_auth.errors import KeyMaterialError
from scf_contracts.attestation import (
    CHANGESET_PROVENANCE_PREDICATE_TYPES,
    DsseEnvelope,
    ExternalExecution,
    decode_statement,
)
from scf_contracts.audit import (
    GENESIS_HASH,
    canonical_json,
    compute_entry_hash,
    compute_payload_hash,
)
from scf_contracts.env import getenv
from scf_obs.attest.signing import DsseVerifier, pae

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = [
    "StoredAttestationVerification",
    "build_parser",
    "main",
    "resolve_verification_key",
    "verify_stored_attestation",
]


# --------------------------------------------------------------------------- #
# Shared helpers                                                              #
# --------------------------------------------------------------------------- #


def _read_source(path: str) -> str:
    """Read ``path`` as UTF-8, or stdin when ``path`` is ``-``."""
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8")


def resolve_verification_key(explicit: str | None = None, *, session: Session | None = None) -> str:
    """The base64 Ed25519 public key to verify against.

    An explicit key (``--public-key`` on the CLI) wins. With a database session,
    it is the public half of the deployment's signing key: ``SCF_ATTEST_SIGNING_KEY``
    when set, else the stored key (#175), so an attestation verifies after a restart
    and in another process; only the public key is read, so no master key is needed.
    Without a session it is the public half of ``SCF_ATTEST_SIGNING_KEY``. Raises
    ``KeyMaterialError`` when there is no key to verify against.
    """
    if explicit:
        return explicit
    if session is not None:
        from scf_api.services.attestation_keys import verification_key

        stored = verification_key(session)
        if stored is None:
            raise KeyMaterialError("no attestation signing key is stored in this database")
        return stored
    from scf_obs.attest.signing import EnvSigningKeyProvider

    return EnvSigningKeyProvider().public_key_b64


@dataclass(frozen=True)
class StoredAttestationVerification:
    """Outcome of verifying a stored :class:`Attestation` row's envelope.

    ``payload_hash_ok`` — the sha256 over the envelope's PAE re-derivation
    matches the recorded ``payload_hash`` column; ``signature_ok`` — an Ed25519
    signature on the envelope verifies for the resolved public key. ``error``
    is set (and both flags are ``False``) when the envelope payload is not
    valid base64 — a malformed record is "not verified", never an exception.
    """

    payload_hash_ok: bool
    signature_ok: bool
    recomputed_payload_hash: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True iff the recorded hash matches AND the signature verifies."""
        return self.payload_hash_ok and self.signature_ok


def verify_stored_attestation(
    envelope: DsseEnvelope,
    recorded_payload_hash: str,
    *,
    public_key_b64: str | None = None,
) -> StoredAttestationVerification:
    """Verify a stored attestation exactly as ``scf-verify --run`` does.

    Re-derives ``payload_hash`` from the envelope's PAE encoding, confirms it
    matches the recorded column, and Ed25519-verifies the signature against
    ``public_key_b64`` (resolved via :func:`resolve_verification_key` when not
    given). This is the single DB-backed verification seam — the REST surface
    (``scf_api.routers.attestations``) and the CLI's ``--run`` mode both call
    it, so "verified" can never mean two different things.
    """
    try:
        payload_bytes = base64.b64decode(envelope.payload, validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        return StoredAttestationVerification(
            payload_hash_ok=False,
            signature_ok=False,
            error=f"envelope payload is not valid base64: {exc}",
        )
    recomputed = hashlib.sha256(pae(envelope.payloadType, payload_bytes)).hexdigest()
    signature_ok = DsseVerifier().verify(
        envelope, public_key_b64=resolve_verification_key(public_key_b64)
    )
    return StoredAttestationVerification(
        payload_hash_ok=recomputed == recorded_payload_hash,
        signature_ok=signature_ok,
        recomputed_payload_hash=recomputed,
    )


def _print_envelope_summary(envelope: DsseEnvelope) -> None:
    """Print the predicate type, the subjects and an external execution, best-effort."""
    print(f"payloadType: {envelope.payloadType}")
    print(
        f"signatures:  {len(envelope.signatures)} (keyid(s): "
        f"{', '.join(s.keyid for s in envelope.signatures) or '<none>'})"
    )
    try:
        statement = decode_statement(envelope.payload)
    except (ValueError, TypeError):
        return
    print(f"predicateType: {statement.predicateType}")
    for subject in statement.subject:
        digests = " ".join(f"{k}:{v}" for k, v in subject.digest.model_dump().items())
        print(f"subject: {subject.name} {digests}")
    external = statement.predicate.get("external_execution")
    if statement.predicateType in CHANGESET_PROVENANCE_PREDICATE_TYPES and external:
        try:
            execution = ExternalExecution.model_validate(external)
        except ValueError:
            print("execution: external, but its record is malformed")
            return
        reported = execution.reported_by_runner
        print(f"execution: external, by {execution.runner} (SCF did not contain it)")
        if reported.provided:
            print(f"reported by the runner, not verified: {canonical_json(reported.model_dump())}")
        else:
            print("reported by the runner: not provided")


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _session_factory(database_url: str | None) -> sessionmaker[Session] | None:

    from scf_db.session import create_db_engine, create_session_factory

    url = database_url or getenv("SCF_DATABASE_URL")
    if not url:
        print(
            "no database configured: pass --database-url or set SCF_DATABASE_URL",
            file=sys.stderr,
        )
        return None
    return create_session_factory(create_db_engine(url))


# --------------------------------------------------------------------------- #
# Mode: --attestation (offline DSSE verify)                                   #
# --------------------------------------------------------------------------- #


def _cmd_attestation(args: argparse.Namespace) -> int:
    try:
        raw = _read_source(args.attestation)
        envelope = DsseEnvelope.model_validate_json(raw)
    except (OSError, ValueError) as exc:
        print(f"error: invalid DSSE envelope: {exc}", file=sys.stderr)
        return 1
    try:
        public_key = resolve_verification_key(args.public_key)
    except KeyMaterialError as exc:
        print(f"error: {exc} (or pass --public-key)", file=sys.stderr)
        return 3
    ok = DsseVerifier().verify(envelope, public_key_b64=public_key)
    _print_envelope_summary(envelope)
    print("VERIFIED" if ok else "REJECTED")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# Mode: --run (DB-backed attestation verify)                                  #
# --------------------------------------------------------------------------- #


def _load_attestations(
    session: Session, run_id: uuid.UUID, workspace: str | None, attestation_id: str | None = None
) -> list[Any]:
    """The run's attestations, newest first; only the named one with ``attestation_id``."""
    from sqlalchemy import or_, select

    from scf_db.models import Attestation

    query = select(Attestation).where(
        or_(Attestation.workflow_run_id == run_id, Attestation.agent_run_id == run_id)
    )
    if workspace:
        query = query.where(Attestation.workspace_id == uuid.UUID(workspace))
    if attestation_id:  # the one a pull request names (#175)
        query = query.where(Attestation.id == uuid.UUID(attestation_id))
    query = query.order_by(Attestation.created_at.desc(), Attestation.id.desc())
    return list(session.scalars(query))


def _unread_ci(envelopes: list[DsseEnvelope]) -> list[str]:
    """Head commits attested when their pull request opened but not once CI was read (#394)."""
    phases: dict[str, set[str]] = {}
    for envelope in envelopes:
        try:
            statement = decode_statement(envelope.payload)
        except (ValueError, TypeError):
            continue
        head = statement.predicate.get("head_commit")
        if statement.predicateType in CHANGESET_PROVENANCE_PREDICATE_TYPES and head:
            verification = statement.predicate.get("verification") or {}
            phases.setdefault(str(head), set()).add(str(verification.get("phase", "pr")))
    return sorted(head for head, seen in phases.items() if "merge" not in seen)


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        run_id = uuid.UUID(args.run)
    except ValueError:
        print(f"error: --run must be a UUID: {args.run}", file=sys.stderr)
        return 1
    factory = _session_factory(args.database_url)
    if factory is None:
        return 3
    with factory() as session:
        rows = _load_attestations(session, run_id, args.workspace, args.attestation_id)
        if not rows:
            print(f"error: no attestation found for run {run_id}", file=sys.stderr)
            return 1
        records = [
            (row.id, row.keyid, row.payload_hash, DsseEnvelope.model_validate(row.envelope))
            for row in rows
        ]
        try:
            public_key = resolve_verification_key(args.public_key, session=session)
        except KeyMaterialError as exc:
            print(f"error: {exc} (or pass --public-key)", file=sys.stderr)
            return 3

    # Every attestation of the run: the pull request's and the one signed once CI was read.
    ok = True
    for attestation_id, keyid, recorded_hash, envelope in records:
        result = verify_stored_attestation(envelope, recorded_hash, public_key_b64=public_key)
        if result.error is not None:
            print(f"error: {attestation_id}: {result.error}", file=sys.stderr)
            ok = False
            continue
        print(f"attestation: {attestation_id} (keyid {keyid})")
        _print_envelope_summary(envelope)
        print(
            f"payload_hash match: {result.payload_hash_ok} "
            f"(recorded={recorded_hash}, recomputed={result.recomputed_payload_hash})"
        )
        print(f"signature verified: {result.signature_ok}")
        print("VERIFIED" if result.ok else "REJECTED")
        ok = ok and result.ok
    if not args.attestation_id:
        for head in _unread_ci([envelope for *_, envelope in records]):
            print(f"missing: no attestation of CI for head commit {head} (CI not read yet)")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# Mode: --audit-export (offline hash-chain re-walk)                           #
# --------------------------------------------------------------------------- #


def _rewalk_chain(lines: list[str]) -> tuple[bool, int, str | None]:
    """Re-verify an NDJSON audit-chain export offline.

    Recomputes each row's ``payload_hash``/``entry_hash`` from the exported
    field values and re-checks the per-workspace ``prev_hash`` linkage, mirroring
    :func:`scf_db.audit.chain.verify_chain` from parsed dicts. The first row of
    each workspace anchors on ``GENESIS_HASH`` (``seq == 1``) or trusts its own
    ``prev_hash`` (a filtered/range export that does not start at genesis); every
    row's own field integrity is still checked via its recomputed ``entry_hash``.
    Returns ``(ok, entries_checked, detail)``.
    """
    import json

    prev_by_ws: dict[uuid.UUID, str] = {}
    checked = 0
    for raw in lines:
        try:
            row = json.loads(raw)
            workspace_id = uuid.UUID(row["workspace_id"])
            seq = int(row["seq"])
            created_at = datetime.fromisoformat(row["created_at"])
        except (ValueError, KeyError, TypeError) as exc:
            return False, checked, f"malformed export row: {exc}"

        recorded_payload_hash = row.get("payload_hash") or ""
        prev = prev_by_ws.get(workspace_id)
        if prev is None:
            prev = GENESIS_HASH if seq == 1 else (row.get("prev_hash") or GENESIS_HASH)

        if row.get("prev_hash") != prev:
            return False, checked, f"prev_hash mismatch at ws={workspace_id} seq={seq}"

        recomputed_payload = compute_payload_hash(
            {"before": row.get("before"), "after": row.get("after"), "details": row.get("details")}
        )
        if recorded_payload_hash != recomputed_payload:
            return False, checked, f"payload_hash mismatch at ws={workspace_id} seq={seq}"

        recomputed_entry = compute_entry_hash(
            prev_hash=prev,
            workspace_id=workspace_id,
            seq=seq,
            occurred_at=created_at,
            actor_type=row.get("actor_type"),
            actor_id=_uuid_or_none(row.get("actor_id")),
            actor_label=row.get("actor_label"),
            action=row.get("action"),
            target_type=row.get("target_type"),
            target_id=_uuid_or_none(row.get("target_id")),
            scope_type=row.get("scope_type"),
            scope_id=_uuid_or_none(row.get("scope_id")),
            result=row.get("result"),
            payload_hash=recorded_payload_hash,
        )
        if row.get("entry_hash") != recomputed_entry:
            return False, checked, f"entry_hash mismatch at ws={workspace_id} seq={seq}"

        prev_by_ws[workspace_id] = recomputed_entry
        checked += 1

    return True, checked, None


def _cmd_audit_export(args: argparse.Namespace) -> int:
    try:
        text = _read_source(args.audit_export)
    except OSError as exc:
        print(f"error: cannot read export: {exc}", file=sys.stderr)
        return 1
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        print("error: empty audit export", file=sys.stderr)
        return 1
    ok, checked, detail = _rewalk_chain(lines)
    print(f"entries checked: {checked}")
    if ok:
        print("CHAIN INTACT")
        return 0
    print(f"reason: {detail}", file=sys.stderr)
    print("CHAIN BROKEN")
    return 1


# --------------------------------------------------------------------------- #
# Mode: --observability-audit (offline, one workspace's part of a chain)      #
# --------------------------------------------------------------------------- #


def _cmd_observability_audit(args: argparse.Namespace) -> int:
    """Recompute every entry's hash, and compare it with the next entry's link to it.

    The hash has no key, so an entry whose hash was recomputed after a change shows only
    in the entry after it. Where that one is missing the entry counts as not linked.
    """
    from pydantic import TypeAdapter, ValidationError

    from scf_api.observability.audit import AuditEntry, _hash_entry

    try:
        text = _read_source(args.observability_audit)
        entries = TypeAdapter(list[AuditEntry]).validate_json(text)
    except OSError as exc:
        print(f"error: cannot read export: {exc}", file=sys.stderr)
        return 1
    except ValidationError as exc:
        print(f"error: not an audit answer: {exc.error_count()} errors", file=sys.stderr)
        return 1
    if not entries:
        print("error: empty audit export", file=sys.stderr)
        return 1
    entries.sort(key=lambda entry: entry.seq)
    broken: str | None = None
    unlinked: list[int] = []
    for index, entry in enumerate(entries):
        after = entries[index + 1] if index + 1 < len(entries) else None
        if _hash_entry(entry) != entry.entry_hash:
            broken = f"entry_hash mismatch at seq={entry.seq}"
        elif entry.seq < 0 or (entry.seq == 0 and entry.prev_hash != GENESIS_HASH):
            broken = f"prev_hash mismatch at seq={entry.seq}"
        elif after is None or after.seq > entry.seq + 1:
            unlinked.append(entry.seq)
        elif after.seq == entry.seq:
            broken = f"two entries at seq={entry.seq}"
        elif after.prev_hash != entry.entry_hash:
            broken = f"prev_hash mismatch at seq={after.seq}"
        if broken:
            print(f"reason: {broken}", file=sys.stderr)
            print("CHAIN BROKEN")
            return 1
    print(f"entries checked: {len(entries)} (seq {entries[0].seq} to {entries[-1].seq})")
    print(f"linked to the entry after them: {len(entries) - len(unlinked)}")
    for entry in entries:
        if entry.category.value == "approval":
            linked = "not linked" if entry.seq in unlinked else "linked"
            print(
                f"approval seq={entry.seq} {entry.action} {entry.status} by {entry.actor} "
                f"surface={entry.metadata.get('surface')} ({linked})"
            )
    if len(unlinked) > 1:  # the newest entry never has one after it
        print(f"CHAIN INTACT WHERE PRESENT: {len(unlinked) - 1} gaps in this export")
    else:
        print("CHAIN INTACT")
    return 0


# --------------------------------------------------------------------------- #
# Mode: --export-evidence (DB-backed evidence bundle)                         #
# --------------------------------------------------------------------------- #


def _cmd_export_evidence(args: argparse.Namespace) -> int:
    from scf_api.services.evidence_export import EvidenceUnavailable, export_evidence

    if not args.workspace or not args.out:
        print("error: --export-evidence needs --workspace and --out", file=sys.stderr)
        return 1
    try:
        run_id, workspace_id = uuid.UUID(args.export_evidence), uuid.UUID(args.workspace)
    except ValueError:
        print("error: --export-evidence and --workspace must be UUIDs", file=sys.stderr)
        return 1
    out = Path(args.out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        print(f"error: {out} exists and is not an empty directory", file=sys.stderr)
        return 1
    factory = _session_factory(args.database_url)
    if factory is None:
        return 3
    with factory() as session:
        try:
            files = export_evidence(session, workspace_id=workspace_id, run_id=run_id)
        except EvidenceUnavailable as exc:
            print(f"error: cannot export run {run_id}: {exc}", file=sys.stderr)
            return 1
    if files is None:
        print(f"error: run {run_id} not found", file=sys.stderr)
        return 1
    for name, data in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"wrote {len(files)} files to {out}")
    return 0


# --------------------------------------------------------------------------- #
# Parser / entrypoint                                                         #
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scf-verify",
        description="Verify attestations and audit-chain exports (exit non-zero on failure).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--attestation",
        metavar="FILE",
        help="offline DSSE-verify an envelope JSON ('-' for stdin)",
    )
    mode.add_argument(
        "--run",
        metavar="ID",
        help="verify the stored Attestation for a workflow/agent run (DB-backed)",
    )
    mode.add_argument(
        "--audit-export",
        metavar="NDJSON",
        dest="audit_export",
        help="offline re-walk an NDJSON audit-chain export",
    )
    mode.add_argument(
        "--observability-audit",
        metavar="JSON",
        dest="observability_audit",
        help="offline check of a GET /observability/audit answer ('-' for stdin)",
    )
    mode.add_argument(
        "--export-evidence",
        metavar="ID",
        dest="export_evidence",
        help="write a completed workflow run's evidence bundle to --out (DB-backed)",
    )
    parser.add_argument(
        "--public-key",
        dest="public_key",
        help="base64 Ed25519 public key (default: public half of SCF_ATTEST_SIGNING_KEY)",
    )
    parser.add_argument(
        "--database-url",
        dest="database_url",
        help="database URL for --run and --export-evidence (else SCF_DATABASE_URL)",
    )
    parser.add_argument(
        "--workspace",
        dest="workspace",
        help="workspace UUID to scope --run; required by --export-evidence",
    )
    parser.add_argument(
        "--attestation-id",
        dest="attestation_id",
        help="with --run: verify only this attestation of the run (default: all of them)",
    )
    parser.add_argument("--out", metavar="DIR", help="with --export-evidence: the new directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.attestation is not None:
        return _cmd_attestation(args)
    if args.run is not None:
        return _cmd_run(args)
    if args.observability_audit is not None:
        return _cmd_observability_audit(args)
    if args.export_evidence is not None:
        return _cmd_export_evidence(args)
    return _cmd_audit_export(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
