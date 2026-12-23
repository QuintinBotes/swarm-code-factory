"""Attested Changesets: build, sign, persist, and audit-chain an attestation.

:class:`AttestationService` reads the *truthful runtime* provenance of a
workflow run (what actually ran, never a planned value — see the slice's
grounded seams) and turns it into a signed, tamper-evident record:

1. read the strongly-linked rows — :class:`AgentRun` (``model`` / ``role`` /
   ``steps`` / ``sandbox_kind`` / ``output["artifacts"]["model_usage"]``) plus
   the run's :class:`TraceabilityCriterionLink` (``pr_numbers`` / ``spec_key`` /
   ``current_spec_version``) and :class:`SpecVersion` (``version_number``);
2. assemble a :class:`~scf_contracts.attestation.ChangesetProvenance`
   predicate inside an in-toto :class:`~scf_contracts.attestation.Statement`;
3. sign it with the DSSE signer (``scf_obs.attest.signing.DsseSigner``) over
   the PAE encoding, yielding a :class:`DsseEnvelope`;
4. INSERT one append-only :class:`Attestation` row;
5. emit ``changeset.attested`` through :class:`SqlAuditWriter` (atomic + per-
   workspace hash-chained), whose ``detail_ref`` points back at the attestation
   row; the returned :attr:`AuditLog.seq` is recorded on the attestation;
6. sign the Software Factory Specification's own change-provenance statement for the
   same change and store it as a second row, once per change (#1068), so a tool that
   knows only the specification can check it.

Because the ``attestation`` table is append-only (a BEFORE UPDATE trigger on
Postgres), ``audit_seq`` cannot be written by a post-insert UPDATE. The service
therefore pre-generates the attestation id, emits the audit event *first* (so
its ``detail_ref`` can reference that id), and then performs the single INSERT
with ``audit_seq`` already populated — one atomic transaction owned by the
caller.

:class:`PrAttestationResolutionHook` wires this into the F36 approval system:
approving a ``pr`` gate that carries a ``workflow_run_id`` attests the changeset
as a side effect (registered by ``scf_api.services.approval_service``).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping
from typing import Any, ClassVar, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.services.attestation_keys import signing_key
from scf_api.services.external_runs import RUNNER_REPORT_KEY, observer_of
from scf_api.services.repairs import original_change_id
from scf_approval.models import (
    ApprovalAction,
    ApprovalDecisionRequest,
    ApprovalRequest,
    GateType,
    Principal,
    ResolutionOutcome,
)
from scf_contracts import AgentObjective
from scf_contracts.attestation import (
    CHANGE_PROVENANCE_PREDICATE_TYPE,
    CHANGESET_PROVENANCE_PREDICATE_TYPE,
    DSSE_PAYLOAD_TYPE_INTOTO,
    AssistanceIdentity,
    ChangesetProvenance,
    CheckOutcome,
    CriteriaAuditSummary,
    CriteriaSummary,
    DigestSet,
    ExternalExecution,
    HeldOutSummary,
    MutationSummary,
    RunnerReport,
    ScopeSummary,
    StageVerdict,
    Statement,
    Subject,
    Verification,
    WeakenedTestsSummary,
    decode_statement,
    encode_statement,
)
from scf_contracts.audit import AuditEvent, canonical_json
from scf_contracts.run_context import (
    CHECKS_KEY,
    CRITERIA_KEY,
    HELD_OUT_KEY,
    INDEPENDENT_REVIEW_CHECK,
    INSTRUCTION_FILES_KEY,
    MERGE_GUARD_KEY,
    MODEL_FALLBACK_KEY,
    MUTATION_KEY,
    POLICY_SHA256_KEY,
    RED_TEAM_CHECK,
    REPOSITORIES_KEY,
    REVIEWS_KEY,
    REVISION_BRANCH_KEY,
    REVISION_BRANCHES_KEY,
    SCOPE_KEY,
    TEST_INTEGRITY_KEY,
)
from scf_contracts.sandbox import SandboxKind
from scf_db.attest.repository import AttestationRepository
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import (
    AgentRun,
    Attestation,
    ExternalRun,
    RedTeamRecord,
    SpecVersion,
    Task,
    TraceabilityCriterionLink,
    WorkflowRun,
)
from scf_obs.attest.signing import DsseSigner, pae


def _names_commit(row: Attestation, repository: str, head_commit: str) -> bool:
    """Whether ``row``'s statement names ``head_commit`` of ``repository`` as a subject."""
    try:
        statement = decode_statement(dict(row.envelope or {}).get("payload", ""))
    except (ValueError, TypeError):
        return False
    return any(
        # ``<repository>@<ref>`` since #214, ``<repository>`` before it.
        subject.name.partition("@")[0] == repository
        and (subject.digest.model_extra or {}).get("gitCommit") == head_commit
        for subject in statement.subject
    )


def _signed_predicate(row: Attestation) -> Mapping[str, Any]:
    """The predicate signed in ``row``, or ``{}`` when unreadable."""
    try:
        statement = decode_statement(dict(row.envelope or {}).get("payload", ""))
    except (ValueError, TypeError):
        return {}
    return statement.predicate


def attestation_for(
    session: Session,
    workspace_id: uuid.UUID,
    workflow_run_id: uuid.UUID,
    *,
    repository: str,
    head_commit: str,
) -> Attestation | None:
    """The run's stored attestation naming ``head_commit`` of ``repository``, if any (#195).

    SCF's own; never the specification's statement signed beside it (#1068).
    """
    rows = AttestationRepository(session).list(
        workspace_id,
        workflow_run_id=workflow_run_id,
        exclude_predicate_type=CHANGE_PROVENANCE_PREDICATE_TYPE,
    )
    return next((r for r in rows if _names_commit(r, repository, head_commit)), None)


def _artifacts(run: AgentRun, head_commit: str | None = None) -> Mapping[str, Any]:
    """The run's artifacts, or those of its repository whose head is ``head_commit`` (#381)."""
    artifacts = (run.output or {}).get("artifacts") or {}
    entries = artifacts.get(REPOSITORIES_KEY) or [] if head_commit is not None else []
    return next((e for e in entries if e.get("head_commit") == head_commit), artifacts)


def _made_commits(run: AgentRun) -> bool:
    """Whether ``run`` left a change: a head other than the commit it starts from (#214)."""
    artifacts = _artifacts(run)
    head, base = artifacts.get("head_commit"), artifacts.get("base_commit")
    return bool(head and base and head != base)


#: The recorded inputs that make up the work item as the builder read it.
_WORK_ITEM_FIELDS = ("key", "objective", "description", "acceptance_criteria")


def work_item_of(workspace_id: uuid.UUID, task: Task, builder: AgentRun) -> dict[str, str] | None:
    """The specification's name for the work item ``builder`` read; ``None`` if unrecorded.

    The signed statement and the exported manifest both take it from here (ATT-05).
    """
    read = {k: builder.inputs[k] for k in _WORK_ITEM_FIELDS if builder.inputs.get(k)}
    if not read:
        return None
    return {
        "source": f"urn:uuid:{workspace_id}",  # the workspace whose board holds the item
        "id": task.key,
        "revision": "sha256:" + hashlib.sha256(canonical_json(read).encode()).hexdigest(),
    }


def _in_repository(run: AgentRun, repository: str) -> Mapping[str, Any]:
    """The run's artifacts, or its entry for ``repository`` when it has several (#381)."""
    artifacts = _artifacts(run)
    entries = artifacts.get(REPOSITORIES_KEY)
    if not entries:
        return artifacts
    return next((e for e in entries if e.get("repo") == repository), {})


def _started_from(run: AgentRun, repository: str) -> str | None:
    """The head of an earlier run that ``run`` continued in ``repository`` (#387, #1071)."""
    context = (run.inputs or {}).get("context") or {}
    several = context.get(REVISION_BRANCHES_KEY) or {}
    return (several.get(repository) or context.get(REVISION_BRANCH_KEY) or {}).get("head")


def _writers(runs: list[AgentRun], builder: AgentRun, repository: str) -> list[AgentRun]:
    """Every run whose commits are in the change ``builder`` left, the latest first (ATT-07).

    Follows the heads each run continued from, so an attempt whose commits were dropped
    is not named, nor is one that left the head as it found it.
    """
    wrote, seen, chain = [], {builder.id}, [builder]
    for run in chain:  # grows with the runs each one continued
        left, start = _in_repository(run, repository), _started_from(run, repository)
        if left.get("head_commit") != (start or left.get("base_commit")):
            wrote.append(run)
        for other in runs:
            if (
                start
                and other.id not in seen
                and _in_repository(other, repository).get("head_commit") == start
            ):
                seen.add(other.id)
                chain.append(other)
    return wrote


__all__ = [
    "ATTESTED_ACTION",
    "AttestationService",
    "PrAttestationResolutionHook",
    "attestation_for",
    "compute_policy_version_hash",
    "spec_and_prs",
    "work_item_of",
]

#: Agent runs on a workflow run that judge or draft checks, never build the change.
_NOT_BUILDERS = frozenset({"verifier", "reviewer"})

#: Audit action emitted when a changeset is attested.
ATTESTED_ACTION = "changeset.attested"


def compute_policy_version_hash(policy: Mapping[str, Any] | None) -> str:
    """``sha256`` hex over the canonical form of the resolved ``.scf/policy.yaml``.

    There is no first-class policy-version primitive, so a content hash of the
    resolved policy mapping is the version identity. ``None``/empty hashes the
    empty mapping deterministically (an honest "no policy resolved").
    """
    return hashlib.sha256(canonical_json(dict(policy or {})).encode("utf-8")).hexdigest()


def _tool_calls(steps: list[Any]) -> list[str]:
    """Tool names invoked in order, distilled from ``AgentRun.steps``.

    Names only (no arguments): an attestation may be exported outside the trust
    boundary the raw step log lives in. Tolerant of the persisted JSON shape —
    each step is a ``Step``-like mapping whose ``tool_call.tool`` names the tool.
    """
    names: list[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        call = step.get("tool_call")
        if isinstance(call, Mapping):
            tool = call.get("tool")
            if isinstance(tool, str) and tool:
                names.append(tool)
    return names


def _mutation_summary(recorded: dict[str, Any]) -> MutationSummary:
    """The attempt's mutation result, each survivor by place and mutator, not its code (#401)."""
    survivors = [f"{s['file']}:{s['line']} {s['mutator']}" for s in recorded.get("survivors") or []]
    return MutationSummary.model_validate({**recorded, "survivors": survivors})


def _criteria_summary(criteria: list[Mapping[str, Any]]) -> CriteriaSummary:
    """The proven, unproven and person-waiting criteria a check attempt recorded (#384),
    and the audits of them (#399)."""
    audited = [c for c in criteria if isinstance(c.get("audit"), Mapping)]
    failed = [str(c.get("id")) for c in audited if c["audit"].get("would_still_pass") != "no"]
    ids = {
        verdict: [str(c.get("id")) for c in criteria if c.get("verdict") == verdict]
        for verdict in ("proven", "unproven", "waiting_for_person")
    }
    return CriteriaSummary(
        proven=len(ids["proven"]),
        unproven=len(ids["unproven"]),
        waiting_for_person=len(ids["waiting_for_person"]),
        proven_ids=ids["proven"],
        unproven_ids=ids["unproven"],
        waiting_for_person_ids=ids["waiting_for_person"],
        audit=CriteriaAuditSummary(
            passed=len(audited) - len(failed), failed=len(failed), failed_ids=failed
        ),
    )


def _model_version(output: Mapping[str, Any] | None) -> str | None:
    """The provider-reported model version from ``artifacts["model_usage"]``.

    Truthful and defensive: only returns a value the run actually recorded (a
    ``version`` field on the ``model_usage`` artifact), else ``None``.
    """
    if not isinstance(output, Mapping):
        return None
    artifacts = output.get("artifacts")
    if not isinstance(artifacts, Mapping):
        return None
    usage = artifacts.get("model_usage")
    if isinstance(usage, Mapping):
        version = usage.get("version")
        if isinstance(version, str) and version:
            return version
    return None


class AttestationService:
    """Builds, signs, persists, and audit-chains a changeset attestation.

    Operates on the caller's :class:`Session` and participates in its
    transaction (fail-closed: the attestation row and its audit entry commit
    together). The caller commits.
    """

    def __init__(
        self,
        session: Session,
        *,
        signer: DsseSigner | None = None,
        redactor: object | None = None,
    ) -> None:
        self._session = session
        # The deployment's key: configured, or stored once for every process (#175).
        self._signer = signer or DsseSigner(signing_key(session))
        self._repo = AttestationRepository(session)
        self._audit = SqlAuditWriter(session, redactor=redactor)

    @property
    def signer(self) -> DsseSigner:
        """The DSSE signer (exposes ``keyid`` / ``public_key_b64`` for verify)."""
        return self._signer

    def attest_changeset(
        self,
        workflow_run_id: uuid.UUID,
        *,
        human_approver: uuid.UUID | None = None,
        policy_approver: str | None = None,
        pr_numbers: list[int] | None = None,
        policy: Mapping[str, Any] | None = None,
        actor_id: uuid.UUID | None = None,
        head: tuple[str, str] | None = None,
        phase: Literal["pr", "merge"] = "pr",
    ) -> Attestation:
        """Attest the changeset produced by ``workflow_run_id``.

        Reads the truthful provenance, signs an in-toto Statement, inserts the
        append-only :class:`Attestation`, and chains a ``changeset.attested``
        audit event whose ``seq`` is recorded on the row. Returns the row. The
        specification's statement for the same change is stored beside it (#1068).

        ``policy_approver`` is the decider of a policy approval (``policy_decider``).

        ``head`` is ``(repository, head commit)``: the statement then names the
        commit as a subject, and the run that built it is the one attested (#175).
        ``phase`` is ``merge`` when the merge guard has just read CI (#394). Without
        ``head``, the change is the one the run record holds: the latest builder run
        that made commits, in the task's repository. A run that made none names no
        commit (#214).
        """
        run = self._session.get(WorkflowRun, workflow_run_id)
        if run is None:
            raise ValueError(f"workflow_run {workflow_run_id} not found")
        workspace_id = run.workspace_id
        repository, head_commit = head if head is not None else (None, None)

        agent = self._representative_agent_run(workflow_run_id, head_commit=head_commit)
        if agent is None:
            raise ValueError(f"workflow_run {workflow_run_id} has no agent_run to attest")
        artifacts = _artifacts(agent, head_commit)
        if head is None and _made_commits(agent):
            repository, head_commit = self._repository(run), str(artifacts["head_commit"])
        # The base and ref are read only off the run that recorded this head commit.
        recorded = head_commit is not None and artifacts.get("head_commit") == head_commit
        base_commit = artifacts.get("base_commit") if recorded else None
        branch = artifacts.get("branch") if recorded else None

        spec_key, spec_version, link_prs = spec_and_prs(self._session, workspace_id, run.task_id)
        resolved_prs = pr_numbers if pr_numbers is not None else link_prs
        prompt_spec_revision = self._prompt_spec_revision(workspace_id, spec_key, spec_version)
        # The digest of the policy file, when the run recorded one with this commit (#1068).
        policy_digest = artifacts.get(POLICY_SHA256_KEY) if recorded and policy is None else None
        policy_source = policy if policy is not None else _run_policy(run)

        external = self._external_execution(agent)

        provenance = ChangesetProvenance(
            agent_role=agent.role,
            model="" if external else agent.model or "",
            model_version=None if external else _model_version(agent.output),
            prompt_spec_revision=prompt_spec_revision,
            sandbox_tier=None if external else SandboxKind(agent.sandbox_kind.value),
            policy_version_hash=policy_digest or compute_policy_version_hash(policy_source),
            tool_calls=[] if external else _tool_calls(agent.steps),
            human_approver=human_approver,
            policy_approver=policy_approver,
            workflow_run_id=workflow_run_id,
            agent_run_id=agent.id,
            original_change_id=original_change_id(self._session, run),
            pr_numbers=list(resolved_prs),
            spec_key=spec_key,
            spec_version=spec_version,
            repository=repository,
            head_commit=head_commit,
            verification=self._verification(run, head_commit, phase),
            base_commit=base_commit,
            assisted_by=[AssistanceIdentity(model=agent.model or None)]
            if head_commit and not external
            else [],
            external_execution=external,
        )

        predicate = provenance.model_dump(mode="json")
        subject_hex = hashlib.sha256(canonical_json(predicate).encode("utf-8")).hexdigest()
        subjects = [
            Subject(name=f"workflow-run/{workflow_run_id}", digest=DigestSet(sha256=subject_hex))
        ]
        if repository is not None and head_commit is not None:
            subjects.append(
                Subject(
                    name=f"{repository}@refs/heads/{branch}" if branch else repository,
                    digest=DigestSet.model_validate({"gitCommit": head_commit}),
                )
            )
        statement = Statement(
            subject=subjects,
            predicateType=CHANGESET_PROVENANCE_PREDICATE_TYPE,
            predicate=predicate,
        )

        row = self._store(
            statement,
            subject_digest=f"sha256:{subject_hex}",
            workspace_id=workspace_id,
            workflow_run_id=workflow_run_id,
            agent_run_id=agent.id,
            pr_numbers=list(resolved_prs),
            spec_key=spec_key,
            spec_version=spec_version,
            actor_id=actor_id,
        )
        if repository is not None and head_commit is not None:
            self._attest_for_specification(row, run, repository, head_commit, actor_id)
        return row

    def _attest_for_specification(
        self,
        beside: Attestation,
        run: WorkflowRun,
        repository: str,
        head_commit: str,
        actor_id: uuid.UUID | None,
    ) -> None:
        """Sign the specification's change-provenance statement (section 5.4), once per change.

        It says only what the run recorded: a run with no base commit, work item or policy
        digest on record (one made before #1068 has no digest) gets none. The builder is the
        latest run that recorded the head, whichever caller attests it, so every attestation
        of a change yields the same statement and only the first stores it.
        """
        task = self._session.get(Task, run.task_id)
        builder = self._representative_agent_run(run.id, head_commit=head_commit)
        assert task is not None and builder is not None  # a run has both once it is attested
        left = _in_repository(builder, repository)
        base, policy = left.get("base_commit"), left.get(POLICY_SHA256_KEY)
        work_item = work_item_of(run.workspace_id, task, builder)
        if left.get("head_commit") != head_commit or not (base and policy and work_item):
            return
        runs = list(
            self._session.scalars(
                select(AgentRun)
                .where(AgentRun.workflow_run_id == run.id, AgentRun.role.not_in(_NOT_BUILDERS))
                .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
            )
        )
        wrote = _writers(runs, builder, repository)
        builders = [one for writer in wrote for one in self._builders(writer)]
        if not builders:
            return
        predicate: dict[str, Any] = {
            "work_item": work_item,
            "repository": repository,
            "base_revision": base,
            "head_revision": head_commit,
            "run_id": str(run.id),
            "builders": [b for n, b in enumerate(builders) if b not in builders[:n]],
            "policy_digest": {"sha256": policy},
        }
        tiers = {
            None if self._external_execution(writer) else writer.sandbox_kind.value
            for writer in wrote
        }
        if len(tiers) == 1 and (tier := tiers.pop()):  # the format has room for one
            predicate["isolation_tier"] = tier
        statement = Statement(
            subject=[
                Subject(
                    name=repository, digest=DigestSet.model_validate({"gitCommit": head_commit})
                )
            ],
            predicateType=CHANGE_PROVENANCE_PREDICATE_TYPE,
            predicate=predicate,
        )
        stored = self._repo.list(
            run.workspace_id,
            workflow_run_id=run.id,
            predicate_type=CHANGE_PROVENANCE_PREDICATE_TYPE,
        )
        if encode_statement(statement) in [row.envelope["payload"] for row in stored]:
            return
        self._store(
            statement,
            subject_digest=f"gitCommit:{head_commit}",
            workspace_id=run.workspace_id,
            workflow_run_id=run.id,
            agent_run_id=builder.id,
            pr_numbers=beside.pr_numbers,
            spec_key=beside.spec_key,
            spec_version=beside.spec_version,
            actor_id=actor_id,
        )

    def _builders(self, run: AgentRun) -> list[dict[str, str | None]]:
        """Who wrote ``run``'s commits: its models, or the external runner that made them.

        A runner's model is only its own claim, so it reads as not known (#262).
        """
        if external := self._external_execution(run):
            return [{"identity": external.runner, "model": None}]
        fell_back = (_artifacts(run).get(MODEL_FALLBACK_KEY) or {}).get("to")
        ran = run.model or None
        models = [fell_back, ran] if fell_back else [ran]
        return [{"identity": AssistanceIdentity(model=m).trailer, "model": m} for m in models]

    def _store(
        self,
        statement: Statement,
        *,
        subject_digest: str,
        workspace_id: uuid.UUID,
        workflow_run_id: uuid.UUID,
        agent_run_id: uuid.UUID,
        pr_numbers: list[Any],
        spec_key: str | None,
        spec_version: int | None,
        actor_id: uuid.UUID | None,
    ) -> Attestation:
        """Sign ``statement`` and append it, chained to its own audit event."""
        payload_bytes = canonical_json(statement.model_dump(mode="json", by_alias=True)).encode(
            "utf-8"
        )
        envelope = self._signer.sign(payload_type=DSSE_PAYLOAD_TYPE_INTOTO, payload=payload_bytes)
        payload_hash = hashlib.sha256(pae(DSSE_PAYLOAD_TYPE_INTOTO, payload_bytes)).hexdigest()

        # Pre-generate the id so the audit event's detail_ref can point at this
        # row before it is inserted; the append-only table forbids writing
        # audit_seq via a later UPDATE, so it must land in this single INSERT.
        attestation_id = uuid.uuid4()
        audit_log = self._audit.emit(
            AuditEvent(
                workspace_id=workspace_id,
                action=ATTESTED_ACTION,
                actor_id=actor_id,
                actor_type="system" if actor_id is None else "user",
                target_type="pull_request",
                scope_type="workflow_run",
                scope_id=workflow_run_id,
                severity="notice",
                detail_ref={"table": "attestation", "id": str(attestation_id)},
                details={
                    "keyid": self._signer.keyid,
                    "predicate_type": statement.predicateType,
                    "subject_digest": subject_digest,
                    "payload_hash": payload_hash,
                    "agent_run_id": str(agent_run_id),
                    "workflow_run_id": str(workflow_run_id),
                    "pr_numbers": pr_numbers,
                    "spec_key": spec_key,
                    "spec_version": spec_version,
                },
            )
        )

        return self._repo.insert(
            workspace_id,
            id=attestation_id,
            subject_digest=subject_digest,
            predicate_type=statement.predicateType,
            envelope=envelope.model_dump(mode="json"),
            payload_hash=payload_hash,
            keyid=self._signer.keyid,
            workflow_run_id=workflow_run_id,
            agent_run_id=agent_run_id,
            pr_numbers=pr_numbers,
            spec_key=spec_key,
            spec_version=spec_version,
            audit_seq=audit_log.seq,
        )

    def attest_pull_request(
        self,
        workflow_run_id: uuid.UUID,
        *,
        repository: str,
        head_commit: str,
        phase: Literal["pr", "merge"] = "pr",
        policy_approver: str | None = None,
    ) -> Attestation:
        """The attestation for a governed run's pull request, minted once (#175).

        ``pr`` is signed when the pull request opens, ``merge`` once the merge guard
        has read CI (#394). A retry finds the attestation already stored for this
        run, head commit and phase; a merge-phase one is signed again when CI reads
        differently.
        """
        run = self._session.get(WorkflowRun, workflow_run_id)
        if run is None:
            raise ValueError(f"workflow_run {workflow_run_id} not found")
        ci = self._verification(run, head_commit, phase).ci
        for row in self._repo.list(
            run.workspace_id,
            workflow_run_id=workflow_run_id,
            exclude_predicate_type=CHANGE_PROVENANCE_PREDICATE_TYPE,
        ):
            predicate = _signed_predicate(row)
            signed = predicate.get("verification") or {}
            if (
                _names_commit(row, repository, head_commit)
                and signed.get("phase", "pr") == phase
                and (phase == "pr" or signed.get("ci") == ci)
                and (policy_approver is None or predicate.get("policy_approver") == policy_approver)
            ):
                return row
        return self.attest_changeset(
            workflow_run_id,
            head=(repository, head_commit),
            phase=phase,
            policy_approver=policy_approver,
        )

    # ---------------------------------------------------------------- reads #

    def _external_execution(self, agent: AgentRun) -> ExternalExecution | None:
        """The runner that leased ``agent`` and its report; ``None`` for a worker's run (#262).

        Read off SCF's own lease row, never off what the runner sent.
        """
        lease = self._session.execute(
            select(ExternalRun.runner_id).where(ExternalRun.agent_run_id == agent.id)
        ).one_or_none()
        if lease is None:
            return None
        if lease.runner_id is None:
            raise ValueError(f"agent_run {agent.id} was parked for a runner that never leased it")
        report = _artifacts(agent).get(RUNNER_REPORT_KEY)
        return ExternalExecution(
            runner=observer_of(lease.runner_id),
            reported_by_runner=RunnerReport.model_validate({**report, "provided": True})
            if report
            else RunnerReport(),
        )

    def _repository(self, run: WorkflowRun) -> str | None:
        """The task's primary repository, as the pull request is opened against it."""
        task = self._session.get(Task, run.task_id) if run.task_id is not None else None
        if task is None:
            return None
        target = AgentObjective(objective="attest", repo_targets=task.repo_targets)
        return target.primary_repo_target.repo if target.primary_repo_target else None

    def _verification(
        self, run: WorkflowRun, head_commit: str | None, phase: Literal["pr", "merge"] = "pr"
    ) -> Verification:
        """The checks, CI, reviewer, red-team, held-out and criterion verdicts on ``run``.

        A stage with nothing recorded is ``not_run``: never omitted, never a pass.
        Each check names its source (#394): only the checks SCF ran or a model
        judged count toward ``checks_verdict``, never what the builder reported.
        CI is ``pending`` until the merge guard reads it for ``head_commit``.
        """
        context = run.context or {}
        attempts = list(context.get(CHECKS_KEY) or [])
        for_head = [a for a in attempts if head_commit and a.get("head_commit") == head_commit]
        chosen = for_head or attempts
        last = max(chosen, key=lambda a: a.get("attempt", 0)) if chosen else None
        recorded = [
            c
            for c in (last or {}).get("checks", [])
            if c.get("id") != INDEPENDENT_REVIEW_CHECK  # the reviewer has its own verdict
        ]
        checks = [
            CheckOutcome(
                id=c["id"],
                # A record from before #402 has no outcome and ran once.
                outcome=c.get("outcome") or ("passed" if c.get("passed") else "failed"),
                attempts=len(c.get("attempts") or [c]),
                # Recorded since #394; SCF ran or judged every check recorded before it.
                source=c.get("source") or ("model" if c["id"] == RED_TEAM_CHECK else "gate"),
                command_sha256=c.get("command_sha256"),
                commit=(last or {}).get("head_commit"),
                sandbox_tier=c.get("sandbox_tier"),
                image_digest=c.get("image_digest"),
            )
            for c in recorded
        ]
        counted = [
            r for r, c in zip(recorded, checks, strict=True) if c.source in ("gate", "model")
        ]
        if last is None:
            checks_verdict = "not_run"
        elif last.get("no_checks_declared") or not counted:
            checks_verdict = "failed"
        else:
            # ``passed`` already says whether a flaky check counted (allow_flaky_pass).
            checks_verdict = "passed" if all(c.get("passed") for c in counted) else "failed"

        guard = context.get(MERGE_GUARD_KEY) or {}
        reads = guard.get("repositories") or [guard]  # one per repository of a group (#381)
        read = next((g for g in reads if head_commit and g.get("head_commit") == head_commit), None)
        if read is None:
            ci = "pending" if head_commit else "not_run"
        elif read.get("ci_status_green"):
            ci = "passed"
        else:  # ci_failed, ci_pending, ci_no_check_runs or ci_unreadable, with detail
            ci = str(read.get("ci_reason") or "").partition(":")[0].removeprefix("ci_")
        checks += [
            CheckOutcome(
                id=str(c.get("name")),
                outcome=c["outcome"],
                source="ci",
                commit=head_commit,
                conclusion=c.get("conclusion"),
            )
            for c in (read or {}).get("ci_checks") or []
        ]

        repository = (last or {}).get("repository")  # set when the run has several (#381)
        reviews = [
            r
            for r in context.get(REVIEWS_KEY) or []
            if r.get("verdict") and r.get("repository") == repository
        ]
        review = max(reviews, key=lambda r: r.get("attempt", 0)) if reviews else None
        scans = [
            record
            for record in self._session.scalars(
                select(RedTeamRecord)
                .where(RedTeamRecord.workflow_run_id == run.id)
                .order_by(RedTeamRecord.created_at.desc(), RedTeamRecord.id.desc())
            )
            if (record.evidence or {}).get("phase") == "pr"  # the spec scan saw no code
            and (repository is None or record.evidence.get("head_commit") == head_commit)
        ]
        return Verification(
            checks_verdict=checks_verdict,
            checks=checks,
            ci=ci,
            reviewer=StageVerdict(verdict=review["verdict"], model=review.get("reviewer_model"))
            if review is not None
            else StageVerdict(verdict="not_run"),
            red_team=StageVerdict(verdict=scans[0].verdict, model=scans[0].adversary_model)
            if scans
            else StageVerdict(verdict="not_run"),
            # Counts only (#286): the per-scenario results are not on the run.
            held_out=HeldOutSummary.model_validate((last or {}).get(HELD_OUT_KEY) or {}),
            criteria=_criteria_summary((last or {}).get(CRITERIA_KEY) or []),
            phase=phase,
            spec_validated=read.get("spec_validated") if read is not None else None,
            test_integrity=WeakenedTestsSummary.model_validate(
                (last or {}).get(TEST_INTEGRITY_KEY) or {}
            ),
            scope=ScopeSummary(
                verdict=(last or {}).get(SCOPE_KEY) or "not_run",
                instruction_files=len((last or {}).get(INSTRUCTION_FILES_KEY) or []),
            ),
            mutation=_mutation_summary((last or {}).get(MUTATION_KEY) or {}),
        )

    def _representative_agent_run(
        self, workflow_run_id: uuid.UUID, *, head_commit: str | None = None
    ) -> AgentRun | None:
        """The agent run whose runtime facts the attestation records.

        With a head commit, the latest run that recorded it (the run that built the
        pull request). Otherwise the latest builder run that made commits (#214), else
        the earliest non-supervisor run that actually recorded a model (what ran),
        else the earliest run of the workflow.
        """
        runs = list(
            self._session.scalars(
                select(AgentRun)
                .where(AgentRun.workflow_run_id == workflow_run_id)
                .order_by(AgentRun.created_at, AgentRun.id)
            ).all()
        )
        # The verifier and the reviewer (#258, #173) ran on the run but built nothing.
        builders = [run for run in runs if run.role not in _NOT_BUILDERS]
        built = (
            [run for run in runs if _artifacts(run, head_commit).get("head_commit") == head_commit]
            if head_commit is not None
            else [run for run in builders if _made_commits(run)]
        )
        if built and head_commit is None:
            # A revision or a retry that committed nothing kept an earlier run's head.
            head = _artifacts(built[-1])["head_commit"]
            return next(run for run in built if _artifacts(run)["head_commit"] == head)
        if built:
            return built[-1]
        for run in builders:
            if not run.is_supervisor and run.model:
                return run
        return builders[0] if builders else (runs[0] if runs else None)

    def _prompt_spec_revision(self, workspace_id: uuid.UUID, spec_key: str, fallback: int) -> int:
        """Latest recorded :attr:`SpecVersion.version_number` for ``spec_key``."""
        if not spec_key:
            return fallback
        latest = self._session.scalars(
            select(SpecVersion.version_number)
            .where(
                SpecVersion.workspace_id == workspace_id,
                SpecVersion.spec_key == spec_key,
            )
            .order_by(SpecVersion.version_number.desc())
            .limit(1)
        ).first()
        return latest if latest is not None else fallback


def spec_and_prs(
    session: Session, workspace_id: uuid.UUID, task_id: uuid.UUID | None
) -> tuple[str, int, list[int]]:
    """Derive ``(spec_key, spec_version, pr_numbers)`` from traceability.

    Links the run to its acceptance-criterion rows by ``task_id`` (a
    ``TraceabilityCriterionLink`` carries the ``task_ids`` a criterion is
    served by, plus the ``pr_numbers`` that satisfied it and the spec it
    belongs to). Degrades to ``("", 0, [])`` when no traceability exists.
    The risk classification of a run's change reads its identity the same way.
    """
    if task_id is None:
        return "", 0, []
    links = session.scalars(
        select(TraceabilityCriterionLink).where(
            TraceabilityCriterionLink.workspace_id == workspace_id
        )
    ).all()
    spec_key = ""
    spec_version = 0
    prs: list[int] = []
    for link in links:
        if task_id not in {_as_uuid(t) for t in link.task_ids}:
            continue
        if not spec_key:
            spec_key = link.spec_key
            spec_version = link.current_spec_version
        for number in link.pr_numbers:
            if isinstance(number, int) and number not in prs:
                prs.append(number)
    return spec_key, spec_version, sorted(prs)


def _as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _run_policy(run: WorkflowRun) -> Mapping[str, Any] | None:
    """The resolved policy recorded on the run's context, if any."""
    policy = run.context.get("policy") if isinstance(run.context, Mapping) else None
    return policy if isinstance(policy, Mapping) else None


class PrAttestationResolutionHook:
    """Attests the changeset when a ``pr`` gate is approved (F36 resolution hook).

    Only a gate that carries a ``workflow_run_id`` is attestable; gates without
    one (or non-approve decisions) resolve without attesting. The hook uses the
    session threaded through :meth:`ApprovalService.resolve` when present, else
    opens one from its injected factory and commits it (the HTTP approval path
    does not thread a session).
    """

    gate_type: ClassVar[GateType] = GateType.PR

    def __init__(
        self,
        session_factory: Callable[[], Session] | None = None,
        *,
        signer: DsseSigner | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._signer = signer

    async def on_resolved(
        self,
        request: ApprovalRequest,
        decision: ApprovalDecisionRequest,
        actor: Principal,
        *,
        session: Any = None,
    ) -> ResolutionOutcome:
        if decision.decision is not ApprovalAction.APPROVE:
            return ResolutionOutcome(
                completed=True,
                follow_up_state=f"pr_{request.status.value}",
            )
        if request.workflow_run_id is None:
            return ResolutionOutcome(
                completed=True,
                follow_up_state="pr_approved",
                details={"attested": False, "reason": "no_workflow_run"},
            )

        pr_numbers = _pr_numbers_from_payload(request.gate_payload)
        if session is not None:
            attestation = self._attest(session, request, actor, pr_numbers)
            return _attested_outcome(attestation)
        if self._session_factory is not None:
            with self._session_factory() as owned:
                attestation = self._attest(owned, request, actor, pr_numbers)
                owned.commit()
                return _attested_outcome(attestation)
        return ResolutionOutcome(
            completed=False,
            blocking_reasons=["no database session available to record attestation"],
            follow_up_state="pr_approved",
            details={"attested": False, "reason": "no_session"},
        )

    def _attest(
        self,
        session: Session,
        request: ApprovalRequest,
        actor: Principal,
        pr_numbers: list[int] | None,
    ) -> Attestation:
        assert request.workflow_run_id is not None
        service = AttestationService(session, signer=self._signer)
        return service.attest_changeset(
            request.workflow_run_id,
            human_approver=actor.id,
            actor_id=actor.id,
            pr_numbers=pr_numbers,
        )


def _pr_numbers_from_payload(payload: Mapping[str, Any]) -> list[int] | None:
    raw = payload.get("pr_numbers")
    if isinstance(raw, list):
        numbers = [n for n in raw if isinstance(n, int)]
        return numbers or None
    return None


def _attested_outcome(attestation: Attestation) -> ResolutionOutcome:
    return ResolutionOutcome(
        completed=True,
        follow_up_state="pr_attested",
        details={
            "attested": True,
            "attestation_id": str(attestation.id),
            "keyid": attestation.keyid,
            "audit_seq": attestation.audit_seq,
            "subject_digest": attestation.subject_digest,
        },
    )
