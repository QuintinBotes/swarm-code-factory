"""The ``kubernetes`` run executor: one Job per agent run (#241).

The worker creates each run's unit in one namespace (``SCF_RUN_K8S_NAMESPACE``): a Job
whose pod runs ``python -m scf_worker.run_main RUN_ID WORKSPACE_ID`` from the worker image
(``SCF_RUN_IMAGE``) as the run service account, never the worker's. The Job retries
nothing, ends at the run's wall-clock limit and is deleted by the cluster after a while.

Secrets reach the pod by reference only. Model credentials are named keys of the Secret
the worker's own environment comes from (``SCF_RUN_K8S_SECRET``), so a key is the
variable's name. The run's token is in a Secret of its own, which the worker creates
right after the Job and the Job owns: the kubelet holds the container back until it
exists, and deleting the Job deletes it. The worker only ever creates Secrets, and the
database credential is refused by the run process allow-list like any other name.

The pod mounts what a docker unit mounts (:mod:`scf_worker.run_areas`), from the shared
ReadWriteMany claim ``SCF_SANDBOX_WORKTREE_VOLUME``: its run's area, and its repository's
mirror read-only. It starts its sandboxes as pods itself, so run pods, labelled
``scf.run_unit``, reach the cluster API, and sandbox pods, labelled ``scf.sandbox``, never
do. Spec 011 FR-013, FR-020, FR-024.

A run starts once its pod's network policy is in effect: an init container waits, with the
sandbox pods' own check, until ``SCF_RUN_K8S_POLICY_CHECK_ADDRESS`` (the web app, which
only that policy keeps a run pod from) no longer answers. Unset, nothing waits.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scf_agent.sandbox import SandboxSettings
from scf_agent.sandbox.container import RUN_ID_LABEL as RUN_LABEL
from scf_agent.sandbox.container import SANDBOX_LABEL
from scf_agent.sandbox.kubernetes import (
    _POLICY_CHECK,
    _POLICY_TIMEOUT_SECONDS,
    _load_kubernetes,
    _pending_reason,
    _status,
)
from scf_contracts import env as scf_env
from scf_worker.run_areas import (
    RUN_UNIT_LABEL,
    RUNS_DIR,
    RunAreas,
    positive_number,
    repository_mirror,
    run_area,
    unit_env,
)
from scf_worker.run_executor import DEADLINE_EXCEEDED, ExecutorUnavailable, UnitState
from scf_worker.run_main import DEFAULT_RUN_TIME_LIMIT, RUN_TIME_LIMIT_ENV, RUN_TOKEN_ENV

__all__ = ["SECRET_ENV", "KubernetesExecutorSettings", "KubernetesRunExecutor", "job_manifest"]

logger = logging.getLogger(__name__)

#: The allow-listed names whose values are secret: a pod gets them by reference.
SECRET_ENV = scf_env.aliases(
    {
        RUN_TOKEN_ENV,
        "SCF_MODEL_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "SCF_CLI_BRIDGE_TOKEN",
    }
)
POLICY_CHECK_ADDRESS_ENV = "SCF_RUN_K8S_POLICY_CHECK_ADDRESS"
_START_CHECK = "wait-for-network-policy"
#: Runs the check it is given ($0) and passes only when the address no longer answers.
#: What it found is the container's termination message.
_START_CHECK_COMMAND = 'found=$(bash -c "$0" _ "$@"); echo "$found"; [ "$found" = blocked ]'
#: How long a finished Job stays if its close-out never removes it.
_TTL_SECONDS = 3600
#: A stopped run has written its handoff already or never will.
_STOP_SECONDS = 10


@dataclass(frozen=True)
class KubernetesExecutorSettings:
    """``SCF_RUN_*`` and ``SCF_RUN_K8S_*``: where a unit runs, as whom, and its limits."""

    image: str
    namespace: str
    service_account: str
    secret: str
    claim: str
    time_limit_seconds: int
    cpus: float
    memory_mb: int
    tmpfs_mb: int
    sandbox: SandboxSettings
    #: ``host:port`` that only a run pod's network policy keeps it from; empty for no check.
    policy_check_address: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> KubernetesExecutorSettings:
        """``ValueError`` naming a limit that is no positive number or an address without a port."""
        e = scf_env.environ(env)
        address = e.get(POLICY_CHECK_ADDRESS_ENV, "").strip()
        host, _, port = address.rpartition(":")
        if address and not (host and port.isdigit()):
            raise ValueError(f"{POLICY_CHECK_ADDRESS_ENV} must be host:port, not {address!r}")
        return cls(
            image=e.get("SCF_RUN_IMAGE", "").strip(),
            namespace=e.get("SCF_RUN_K8S_NAMESPACE", "").strip(),
            service_account=e.get("SCF_RUN_K8S_SERVICE_ACCOUNT", "").strip(),
            secret=e.get("SCF_RUN_K8S_SECRET", "").strip(),
            # Not the sandbox settings' value: that defaults to a docker volume's name.
            claim=e.get("SCF_SANDBOX_WORKTREE_VOLUME", "").strip(),
            time_limit_seconds=max(
                1, int(positive_number(e, RUN_TIME_LIMIT_ENV, DEFAULT_RUN_TIME_LIMIT))
            ),
            cpus=positive_number(e, "SCF_RUN_CPUS", 2.0),
            memory_mb=int(positive_number(e, "SCF_RUN_MEMORY_MB", 2048)),
            tmpfs_mb=int(positive_number(e, "SCF_RUN_TMPFS_MB", 512)),
            sandbox=SandboxSettings.from_env(e),
            policy_check_address=address,
        )

    def missing(self) -> list[str]:
        """The settings without which no unit can be launched."""
        required = {
            "SCF_RUN_IMAGE": self.image,
            "SCF_RUN_K8S_NAMESPACE": self.namespace,
            "SCF_RUN_K8S_SERVICE_ACCOUNT": self.service_account,
            "SCF_RUN_K8S_SECRET": self.secret,
            "SCF_SANDBOX_WORKTREE_VOLUME": self.claim,
        }
        return [name for name, value in required.items() if not value]


def _unit_name(run_id: uuid.UUID) -> str:
    return f"scf-run-{run_id}"


def _labels(run_id: uuid.UUID, workspace_id: uuid.UUID) -> dict[str, str]:
    return {
        RUN_UNIT_LABEL: "true",
        RUN_LABEL: str(run_id),
        "scf.workspace_id": str(workspace_id),
    }


def job_manifest(
    settings: KubernetesExecutorSettings,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    env: Mapping[str, str],
    repository: str | None = None,
    check_at: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """One run's Job. ``ValueError`` naming any name not on the run process allow-list.

    With ``check_at`` its loop starts once the pod no longer reaches that address.
    """
    root = settings.sandbox.worktree_root
    own = {
        "SCF_SANDBOX_DOCKER_HOST": "",  # no daemon here
        # The unit sees only its area; the claim its sandbox pods mount is the whole volume.
        "SCF_SANDBOX_WORKTREE_SUBPATH": f"{RUNS_DIR}/{run_id}",
    }
    environment: list[dict[str, Any]] = []
    for name, value in sorted(unit_env(root, run_id, env, own).items()):
        if name not in SECRET_ENV:
            environment.append({"name": name, "value": value})
        elif value:
            secret = _unit_name(run_id) if name == RUN_TOKEN_ENV else settings.secret
            reference = {"name": secret, "key": name}
            environment.append({"name": name, "valueFrom": {"secretKeyRef": reference}})

    def mounted(path: Path, *, read_only: bool) -> dict[str, Any]:
        """``path`` at the path the worker sees it, so links between clones resolve."""
        return {
            "name": "worktrees",
            "mountPath": str(path),
            "subPath": path.relative_to(root).as_posix(),
            "readOnly": read_only,
        }

    mounts = [mounted(run_area(root, run_id), read_only=False)]
    if repository:
        mounts.append(mounted(repository_mirror(workspace_id, repository), read_only=True))
    # The worker's own user: both write the shared volume.
    user = {"runAsNonRoot": True, "runAsUser": os.getuid(), "runAsGroup": os.getgid()}
    resources = {"cpu": str(settings.cpus), "memory": f"{settings.memory_mb}Mi"}
    locked_down = {
        **user,
        "privileged": False,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    labels = _labels(run_id, workspace_id)
    pod: dict[str, Any] = {
        "serviceAccountName": settings.service_account,
        "automountServiceAccountToken": True,  # it creates its sandbox pods
        "enableServiceLinks": False,
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": _STOP_SECONDS,
        "securityContext": {**user, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [
            {
                "name": "run",
                "image": settings.image,
                "command": ["python", "-m", "scf_worker.run_main", str(run_id), str(workspace_id)],
                "env": environment,
                "securityContext": locked_down,
                "resources": {"limits": resources, "requests": resources},
                "volumeMounts": [
                    *mounts,
                    {"name": "tmp", "mountPath": "/tmp"},  # nosec B108  # pod-private tmpfs
                    {"name": "home", "mountPath": "/home/scf"},
                ],
            }
        ],
        "volumes": [
            {
                "name": "worktrees",
                "persistentVolumeClaim": {"claimName": settings.claim},
            },
            {
                "name": "tmp",
                "emptyDir": {"medium": "Memory", "sizeLimit": f"{settings.tmpfs_mb}Mi"},
            },
            {"name": "home", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}},
        ],
    }
    if check_at is not None:
        arguments = [_POLICY_CHECK, check_at[0], str(check_at[1]), str(_POLICY_TIMEOUT_SECONDS)]
        pod["initContainers"] = [
            {
                "name": _START_CHECK,
                "image": settings.image,
                "command": ["bash", "-c", _START_CHECK_COMMAND, *arguments],
                "terminationMessagePolicy": "FallbackToLogsOnError",
                "securityContext": locked_down,
                "resources": {"limits": resources, "requests": resources},
            }
        ]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": _unit_name(run_id),
            "namespace": settings.namespace,
            "labels": labels,
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": settings.time_limit_seconds,
            "ttlSecondsAfterFinished": _TTL_SECONDS,
            "template": {"metadata": {"labels": labels}, "spec": pod},
        },
    }


class KubernetesRunExecutor(RunAreas):
    """A :class:`~scf_worker.run_executor.RunExecutor` over the cluster API.

    A unit's identifier is its Job's name.
    """

    name = "kubernetes"

    def __init__(
        self,
        settings: KubernetesExecutorSettings,
        *,
        core_api: Any = None,
        batch_api: Any = None,
        auth_api: Any = None,
    ) -> None:
        self._settings = settings
        self._root = settings.sandbox.worktree_root
        self._core, self._batch, self._auth = core_api, batch_api, auth_api

    @classmethod
    def from_env(cls) -> KubernetesRunExecutor:
        return cls(KubernetesExecutorSettings.from_env())

    def _connect(self) -> None:
        if self._core is None:
            core, _, _ = _load_kubernetes()  # also configures the client library
            from kubernetes import client

            self._batch, self._auth = client.BatchV1Api(), client.AuthorizationV1Api()
            self._core = core

    def preflight(self) -> None:
        settings = self._settings
        if missing := settings.missing():
            raise ExecutorUnavailable(f"{', '.join(missing)} not set: no run Job can be launched")
        self._check_volume()
        namespace = settings.namespace
        try:
            self._connect()
            for group, resource in (("batch", "jobs"), ("", "secrets")):
                attributes = {
                    "namespace": namespace,
                    "verb": "create",
                    "group": group,
                    "resource": resource,
                }
                review = self._auth.create_self_subject_access_review(
                    {
                        "apiVersion": "authorization.k8s.io/v1",
                        "kind": "SelfSubjectAccessReview",
                        "spec": {"resourceAttributes": attributes},
                    }
                )
                if not review.status.allowed:
                    raise ExecutorUnavailable(
                        f"the worker may not create {resource} in namespace {namespace!r}"
                    )
        except ExecutorUnavailable:
            raise
        except Exception as exc:
            raise ExecutorUnavailable(f"Kubernetes API unreachable: {exc}") from exc
        try:
            self._core.read_namespace(namespace)
        except Exception as exc:
            if _status(exc) == 404:
                raise ExecutorUnavailable(
                    f"namespace {namespace!r} does not exist (SCF_RUN_K8S_NAMESPACE)"
                ) from exc
            # A worker that may not read it: creating the Job then reports a missing one.

    def launch(
        self,
        run_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        env: Mapping[str, str],
        repository: str | None = None,
    ) -> str:
        self._connect()
        check_at = self._policy_check_target()
        body = job_manifest(self._settings, run_id, workspace_id, env, repository, check_at)
        namespace, name = self._settings.namespace, _unit_name(run_id)
        try:
            self._stage(run_id, workspace_id, repository)
            job = self._batch.create_namespaced_job(namespace, body)
        except Exception:
            self.remove_area(run_id)
            raise
        owner = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "name": name,
            "uid": job.metadata.uid,
        }
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": _labels(run_id, workspace_id),
                "ownerReferences": [owner],
            },
            "immutable": True,
            "stringData": {RUN_TOKEN_ENV: env[RUN_TOKEN_ENV]},
        }
        try:
            self._core.create_namespaced_secret(namespace, secret)
        except Exception:
            self._delete_job(name)
            self.remove_area(run_id)
            raise
        return name

    def _policy_check_target(self) -> tuple[str, int] | None:
        """The check's address as an IP address and port, once this worker has reached it.

        An address that is down would pass for a blocked one. It gets as long as a pod gets
        to start, so a restart of the web app fails no run.
        """
        # shortcut: reached before the Job only, so an app that stops answering right after
        # ends the wait early; reach it again after the check when that has to be ruled out.
        address = self._settings.policy_check_address
        if not address:
            return None
        host, _, port = address.rpartition(":")
        limit = self._settings.sandbox.k8s_pod_start_timeout_seconds
        deadline = time.monotonic() + limit
        while True:
            try:
                with socket.create_connection((host.strip("[]"), int(port)), timeout=5) as found:
                    return found.getpeername()[0], int(port)
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ExecutorUnavailable(
                        f"SCF's web app did not answer the worker at {address} within {limit} s "
                        f"({exc}). A run pod checks its network policy against that address "
                        f"before it starts; {POLICY_CHECK_ADDRESS_ENV} names it"
                    ) from exc
            time.sleep(1)

    def _job(self, unit: str) -> Any | None:
        """The Job ``unit`` names, only when it is a run unit."""
        self._connect()
        try:
            job = self._batch.read_namespaced_job(unit, self._settings.namespace)
        except Exception as exc:
            if _status(exc) == 404:
                return None
            raise
        return job if (job.metadata.labels or {}).get(RUN_UNIT_LABEL) == "true" else None

    def state(self, unit: str) -> UnitState:
        job = self._job(unit)
        if job is None:
            return UnitState("missing")
        for condition in job.status.conditions or []:
            if condition.type == "Failed" and condition.status == "True":
                if condition.reason == DEADLINE_EXCEEDED:
                    return UnitState("exited", 1, DEADLINE_EXCEEDED)
                reason = self._start_refused(job) or f"{condition.reason}: {condition.message}"
                return UnitState("exited", 1, reason)
        if job.status.succeeded:
            return UnitState("exited", 0)
        if job.status.failed:
            return UnitState("exited", 1, self._start_refused(job))
        return self._not_started(job) or UnitState("running")

    def _pods(self, job: Any) -> list[Any]:
        """The pods of the run ``job`` is for."""
        listed = self._core.list_namespaced_pod(
            self._settings.namespace, label_selector=f"job-name={job.metadata.name}"
        ).items
        run = job.metadata.labels.get(RUN_LABEL)
        return [pod for pod in listed if (pod.metadata.labels or {}).get(RUN_LABEL) == run]

    def _start_refused(self, job: Any) -> str | None:
        """Why the run's pod did not get past its network policy check, if it did not."""
        for pod in self._pods(job):
            for status in pod.status.init_container_statuses or []:
                ended = status.state.terminated
                if ended is None or ended.exit_code == 0:
                    continue
                address = self._settings.policy_check_address
                if (ended.message or "").strip() == "open":
                    return (
                        f"the run's network policy is not in effect after "
                        f"{_POLICY_TIMEOUT_SECONDS} seconds: its pod still reaches {address}. "
                        "runs.egress.model must not allow that address, and the cluster's "
                        "network plugin must apply network policies"
                    )
                return (
                    "the run's pod could not check its network policy: "
                    f"{(ended.message or ended.reason or '').strip()[:200]}"
                )
        return None

    def _not_started(self, job: Any) -> UnitState | None:
        """``exited`` with the cluster's reason once the pod has had its time to start."""
        limit = self._settings.sandbox.k8s_pod_start_timeout_seconds
        waited = (datetime.now(UTC) - job.metadata.creation_timestamp).total_seconds()
        if waited <= limit:
            return None
        reason = "no pod was created for it"
        for pod in self._pods(job):
            init = pod.status.init_container_statuses or []
            if pod.status.phase != "Pending" or any(s.state.running for s in init):
                return None
            reason = _pending_reason(pod)[0] or "its pod is still pending"
        return UnitState("exited", 1, f"the run's pod did not start in {limit} s: {reason}")

    def remove(self, unit: str, run_id: uuid.UUID) -> None:
        """Remove the unit, if it is still there, and always its sandboxes and ``run_id``'s area."""
        if self._job(unit) is not None:
            self._delete_job(unit)
        self._remove_sandboxes(run_id)
        self.remove_area(run_id)

    def _delete_job(self, name: str) -> None:
        try:
            # Its pod and its Secret go with it; the client's default would leave the pod.
            self._batch.delete_namespaced_job(
                name, self._settings.namespace, propagation_policy="Background"
            )
        except Exception as exc:
            if _status(exc) != 404:  # removed meanwhile
                raise

    def _remove_sandboxes(self, run_id: uuid.UUID) -> None:
        """Remove the sandbox pods a unit that was stopped could not remove itself.

        Only those over the run's own area, as in the docker executor: the worker runs
        the same run's checks in sandboxes over checkouts elsewhere on the volume.
        """
        namespace = self._settings.sandbox.k8s_namespace
        area = f"{RUNS_DIR}/{run_id}/"
        for pod in self._core.list_namespaced_pod(
            namespace, label_selector=f"{RUN_LABEL}={run_id}"
        ).items:
            labels = pod.metadata.labels or {}
            if labels.get(SANDBOX_LABEL) != "true" or labels.get(RUN_LABEL) != str(run_id):
                continue
            mounts = [m for c in pod.spec.containers for m in c.volume_mounts or []]
            if any((m.sub_path or "").startswith(area) for m in mounts):
                with contextlib.suppress(Exception):  # the sandbox reaper backstops it
                    self._core.delete_namespaced_pod(
                        pod.metadata.name, namespace, grace_period_seconds=0
                    )

    def list_units(self) -> dict[str, uuid.UUID]:
        self._connect()
        units: dict[str, uuid.UUID] = {}
        for job in self._batch.list_namespaced_job(
            self._settings.namespace, label_selector=f"{RUN_UNIT_LABEL}=true"
        ).items:
            labels = job.metadata.labels or {}
            if labels.get(RUN_UNIT_LABEL) != "true":
                continue  # the API filtered already; a fake might not
            try:
                units[job.metadata.name] = uuid.UUID(labels.get(RUN_LABEL, ""))
            except ValueError:
                units[job.metadata.name] = uuid.UUID(int=0)  # no run: an orphan
        return units
