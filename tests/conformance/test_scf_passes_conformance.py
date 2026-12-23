"""SCF exports a governed run's evidence and the conformance suite judges it (#218).

The run is the one the criterion-proof tests build: SCF's real check stage proves the
criteria, has them audited and has the change reviewed (the two models are scripted),
and its attestation service signs the result with a test key. The suite is run as its
own process, as anyone else would run it.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.attestation_service import AttestationService
from scf_api.services.evidence_export import CLAIMED_LEVEL, SPEC_VERSION, export_evidence
from scf_db.models import AgentRun, WorkflowRun
from scf_db.models.enums import RunStatus
from scf_obs.attest.signing import DsseSigner, EnvSigningKeyProvider

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "conformance" / "software_factory" / "check_bundle.py"
CLAIM = yaml.safe_load((ROOT / "conformance" / "scf-claim.yaml").read_text())
DOC = ROOT / "docs" / "software-factory-spec" / "scf-conformance.md"
LEVELS = ["traceable", "attested", "verified", "contained"]
SEED = bytes(range(1, 33))

_spec = importlib.util.spec_from_file_location(
    "criterion_proof_runs", ROOT / "apps/worker/tests/test_criterion_proof.py"
)
assert _spec and _spec.loader
governed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(governed)
# The fixtures that run's check stage needs.
factory, reviews, verifier, sandbox = (
    governed.factory,
    governed.reviews,
    governed.verifier,
    governed.sandbox,
)


@pytest.fixture
async def report(
    factory: sessionmaker[Session],
    reviews: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """The suite's report on the exported bundle; it must accept it at SCF's claim."""
    mirror = governed._mirror(tmp_path, monkeypatch)
    run_id, head = governed._seed(factory, mirror, governed.PROVING)
    with factory() as session:  # what the agent stage records and this seed leaves out
        [builder] = session.query(AgentRun).all()
        artifacts = {
            **builder.output["artifacts"],
            "base_commit": governed._git(mirror, "rev-parse", "main"),
        }
        builder.output = {**builder.output, "artifacts": artifacts}
        session.commit()
    result = await governed._checks(factory, run_id)
    assert result.all_passed

    signer = DsseSigner(
        EnvSigningKeyProvider(environ={"SCF_ATTEST_SIGNING_KEY": base64.b64encode(SEED).decode()})
    )
    with factory() as session:
        AttestationService(session, signer=signer).attest_pull_request(
            run_id, repository=governed.REPO, head_commit=head
        )
        # The merge needs a repository host, so the test records the end of the run.
        run = session.get(WorkflowRun, run_id)
        assert run is not None
        run.status, run.completed_at = RunStatus.SUCCEEDED, datetime.now(UTC)
        session.commit()
        files = export_evidence(session, workspace_id=governed.WS, run_id=uuid.UUID(str(run_id)))
    assert files is not None
    for name, data in files.items():
        path = tmp_path / "bundle" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    key = tmp_path / "scf.pub.pem"
    public = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
    key.write_bytes(public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))

    done = subprocess.run(
        [sys.executable, str(SUITE), str(tmp_path / "bundle"), "--key", str(key)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return dict(json.loads(done.stdout))


async def test_scf_claims_no_more_than_the_suite_measures(report: dict[str, Any]) -> None:
    assert report["result"] == "pass"
    measured = LEVELS.index(report["highest_level"])
    assert LEVELS.index(CLAIM["level"]) <= measured
    assert LEVELS.index(report["claimed_level"]) <= measured
    assert CLAIM == {"spec_version": SPEC_VERSION, "level": CLAIMED_LEVEL}
    assert CLAIM["spec_version"] == report["spec_version"]


async def test_the_published_page_shows_the_report_the_suite_gives(report: dict[str, Any]) -> None:
    rows = re.findall(r"^\| ([A-Z]{3}-\d\d) \| (\w+) \|", DOC.read_text(), re.M)
    assert rows == [(r["id"], r["status"]) for r in report["requirements"]]
