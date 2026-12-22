"""The attestation of a change an external runner made (#262)."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.cli_verify import main
from scf_api.services.attestation_service import AttestationService, compute_policy_version_hash
from scf_contracts.attestation import DsseEnvelope, decode_statement
from scf_contracts.run_context import CHECKS_KEY
from scf_contracts.sandbox import SandboxKind
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ExternalRun,
    ExternalRunner,
    Project,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import SandboxKind as DbSandboxKind
from scf_obs.attest.signing import DsseSigner, EnvSigningKeyProvider

WS = uuid.UUID("00000000-0000-0000-0000-00000000a262")
OWNER = uuid.UUID("00000000-0000-0000-0000-00000000b262")
RUNNER = uuid.UUID("00000000-0000-0000-0000-00000000c262")
HEAD = "c" * 40
REPORT = {"model": "their-model", "tool_calls": ["shell", "edit"], "isolation": "gvisor"}


@pytest.fixture
def signer() -> DsseSigner:
    seed = base64.b64encode(bytes(range(1, 33))).decode("ascii")
    return DsseSigner(EnvSigningKeyProvider(environ={"SCF_ATTEST_SIGNING_KEY": seed}))


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sessions() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        s.add(User(id=OWNER, workspace_id=WS, email="o@a.test", role="admin"))
        s.flush()
        s.add(ExternalRunner(id=RUNNER, workspace_id=WS, owner_user_id=OWNER, name="laptop"))
        s.commit()
    yield sessions
    engine.dispose()


def _attested(
    factory: sessionmaker[Session],
    signer: DsseSigner,
    *,
    report: dict[str, Any] | None = None,
    runner: uuid.UUID | None = RUNNER,
    external: bool = True,
) -> DsseEnvelope:
    """The envelope of a workflow run whose agent run a runner executed.

    The agent run's own columns hold values that would read as SCF's, to show they are not used.
    """
    policy = {"version": 1}
    checks = [{"id": "unit", "passed": True, "outcome": "passed", "source": "gate"}]
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key="C")
        s.add(project)
        s.flush()
        task = Task(workspace_id=WS, project_id=project.id, key="TASK-1", title="t")
        s.add(task)
        s.flush()
        run = WorkflowRun(
            workspace_id=WS,
            task_id=task.id,
            context={
                "policy": policy,
                CHECKS_KEY: [{"attempt": 1, "head_commit": HEAD, "checks": checks}],
            },
        )
        s.add(run)
        s.flush()
        artifacts = {
            "head_commit": HEAD,
            "base_commit": "b" * 40,
            "model_usage": {"version": "2026-01-01"},
            **({"runner_reported": report} if report else {}),
        }
        agent = AgentRun(
            workspace_id=WS,
            workflow_run_id=run.id,
            role="implementer",
            model="server-model",
            sandbox_kind=DbSandboxKind.GVISOR,
            steps=[{"index": 0, "kind": "tool_call", "tool_call": {"tool": "edit_file"}}],
            output={"artifacts": artifacts},
        )
        s.add(agent)
        s.flush()
        if external:
            s.add(
                ExternalRun(
                    workspace_id=WS, agent_run_id=agent.id, started_by=OWNER, runner_id=runner
                )
            )
        s.flush()
        row = AttestationService(s, signer=signer).attest_changeset(
            run.id, head=("acme/app", HEAD), human_approver=OWNER
        )
        s.commit()
        assert (
            compute_policy_version_hash(policy)
            in decode_statement(row.envelope["payload"]).predicate.values()
        )
        return DsseEnvelope.model_validate(row.envelope)


def test_a_runners_values_are_only_in_the_part_it_reported(
    factory: sessionmaker[Session], signer: DsseSigner
) -> None:
    predicate = decode_statement(_attested(factory, signer, report=REPORT).payload).predicate

    external = predicate.pop("external_execution")
    assert external == {
        "runner": f"runner:{RUNNER}",
        "reported_by_runner": {**REPORT, "provided": True},
    }
    # The runner said "gvisor"; no field of SCF's own does, whatever the row holds.
    assert predicate["sandbox_tier"] is None
    assert predicate["tool_calls"] == [] and predicate["assisted_by"] == []
    assert predicate["model"] == "" and predicate["model_version"] is None
    values = {v for v in predicate.values() if isinstance(v, str)}
    assert not values & {*(k.value for k in SandboxKind), "their-model", "server-model"}

    # What SCF verified itself is there as for any change.
    assert predicate["head_commit"] == HEAD
    assert predicate["human_approver"] == str(OWNER)
    assert predicate["verification"]["checks_verdict"] == "passed"


def test_a_run_whose_runner_reported_nothing_says_so(
    factory: sessionmaker[Session], signer: DsseSigner
) -> None:
    predicate = decode_statement(_attested(factory, signer).payload).predicate
    assert predicate["external_execution"]["reported_by_runner"] == {
        "provided": False,
        "model": None,
        "tool_calls": [],
        "isolation": None,
    }


def test_a_workers_run_is_attested_as_before(
    factory: sessionmaker[Session], signer: DsseSigner
) -> None:
    """Even one whose artifacts claim a runner: the lease row decides."""
    envelope = _attested(factory, signer, report=REPORT, external=False)
    predicate = decode_statement(envelope.payload).predicate
    assert "external_execution" not in predicate
    assert predicate["sandbox_tier"] == "gvisor" and predicate["model"] == "server-model"
    assert predicate["tool_calls"] == ["edit_file"]


def test_a_run_no_runner_leased_is_not_attested(
    factory: sessionmaker[Session], signer: DsseSigner
) -> None:
    with pytest.raises(ValueError, match="never leased"):
        _attested(factory, signer, runner=None)


@pytest.mark.parametrize(
    ("report", "line"),
    [
        (REPORT, 'not verified: {"isolation":"gvisor","model":"their-model"'),
        (None, "reported by the runner: not provided"),
    ],
)
def test_scf_verify_names_the_runner(
    factory: sessionmaker[Session],
    signer: DsseSigner,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    report: dict[str, Any] | None,
    line: str,
) -> None:
    path = tmp_path / "envelope.json"
    path.write_text(_attested(factory, signer, report=report).model_dump_json())

    assert main(["--attestation", str(path), "--public-key", signer.public_key_b64]) == 0
    out = capsys.readouterr().out
    assert f"execution: external, by runner:{RUNNER}" in out
    assert line in out and "VERIFIED" in out
