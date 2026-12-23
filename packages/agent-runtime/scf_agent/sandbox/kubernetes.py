"""Kubernetes pod sandbox provider (#233, spec 011 FR-001, FR-004, FR-006, FR-007, FR-010).

With ``SCF_SANDBOX_BACKEND=kubernetes`` the container-backed kinds (``container``,
``gvisor``, ``microvm``) run as one pod per sandbox session in a configured namespace,
so a cluster install gets an isolation boundary without a container daemon. The kind
still names the isolation class: ``gvisor`` and ``microvm`` select a configured
``runtimeClassName``; ``container`` uses the cluster's default runtime.

The pod carries the container provider's hardening, mapped to the pod spec: no service
account token, non-root uid/gid, a read-only root filesystem with in-memory scratch,
all capabilities dropped, no privilege escalation, CPU and memory limits, and labels
that carry the run. The run's checkout reaches the pod by mounting its subpath of the
shared worktree volume (``SCF_SANDBOX_WORKTREE_VOLUME`` names the claim), as the
Docker backend mounts a volume subpath: no clone in the pod, so no credential in it.

Commands run through the pod exec API with the same wrapper, output capping and
timeout semantics as :class:`ContainerSandboxSession`. A network plugin may apply a
pod's network policy some time after its containers start, so ``create`` returns a
session only once the policy is in effect (:data:`_POLICY_CHECK`). The ``kubernetes`` client is
an optional extra (``scf-agent[kubernetes]``), imported lazily; tests inject fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import socket
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from scf_agent.sandbox.base import (
    ArtifactStore,
    SandboxExecError,
    SandboxRuntimeUnavailable,
    SandboxStartupError,
    known_status,
)
from scf_agent.sandbox.container import (
    _MAX_ARTIFACT_BYTES,
    LEGACY_SANDBOX_LABEL,
    SANDBOX_LABEL,
    ContainerSandboxSession,
    _container_name,
    _validate_subpath,
    outlived_run,
    sandbox_run_id,
)
from scf_contracts import SandboxKind, SandboxSpec
from scf_contracts.legacy_names import warn_once

logger = logging.getLogger(__name__)

#: Pod phases after which the sandbox can run nothing more.
_ENDED_PHASES = frozenset({"Succeeded", "Failed"})
#: Waiting reasons that will not resolve by waiting longer.
_FATAL_WAIT_REASONS = frozenset(
    {
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
    }
)
_CONTAINER = "sandbox"
#: How often a running command checks that its pod still exists.
_ENDED_POLL_SECONDS = 5
#: How long a failed exec waits for the pod to report its end, which can come after it.
_ENDED_REPORT_SECONDS = 5.0
#: The exit status of a command that was killed (128 + SIGKILL).
_KILLED = 137

#: Seconds a pod's network policy may take to come into effect.
_POLICY_TIMEOUT_SECONDS = 30
#: Run in the pod with an address, its port and a time limit. Prints ``blocked`` after three
#: failed connections in a row, else what the last try found. The refused loopback
#: connection shows each time that a connection can be tried at all, so a missing tool
#: or a starved pod never counts as blocked.
_POLICY_CHECK = """
connect() { LC_ALL=C timeout 1 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$1" "$2" 2>&1; }
blocked=0 last=unknown
while [ "$SECONDS" -lt "$3" ]; do
  case "$(connect 127.0.0.1 1)" in
    *refused*)
      if connect "$1" "$2" >/dev/null; then blocked=0 last=open; sleep 0.1
      else blocked=$((blocked + 1)); fi ;;
    *) blocked=0 last=unknown; sleep 0.1 ;;
  esac
  if [ "$blocked" -ge 3 ]; then echo blocked; exit; fi
done
echo "$last"
"""


def _load_kubernetes() -> tuple[Any, Any, Callable[..., Any]]:
    """CoreV1Api, NodeV1Api and a pod exec function, from in-cluster or kubeconfig credentials."""
    try:
        from kubernetes import client, config
        from kubernetes.stream import stream
    except ModuleNotFoundError as exc:
        raise SandboxStartupError(
            "SCF_SANDBOX_BACKEND=kubernetes needs the kubernetes client: "
            "install scf-agent[kubernetes]"
        ) from exc
    try:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
    except Exception as exc:
        raise SandboxStartupError(f"Kubernetes API is not configured: {exc}") from exc

    def pod_exec(name: str, namespace: str, **kwargs: Any) -> Any:
        # stream() swaps its ApiClient's transport while it connects, so each exec gets
        # a private one and concurrent calls on the shared client stay plain HTTP.
        api = client.CoreV1Api(client.ApiClient())
        return stream(api.connect_get_namespaced_pod_exec, name, namespace, **kwargs)

    return client.CoreV1Api(), client.NodeV1Api(), pod_exec


def _status(exc: Exception) -> int | None:
    """The HTTP status of a client ``ApiException``; ``None`` when the API was not reached."""
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) and status else None


def build_pod_body(spec: SandboxSpec, *, namespace: str, runtime_class: str | None) -> dict:
    """The pod manifest for one sandbox session (the hardening matrix)."""
    subpath = _validate_subpath(spec.worktree_subpath)
    if not spec.worktree_volume:
        raise SandboxStartupError(
            "the kubernetes backend mounts the run's checkout from the worktree claim: "
            "set SCF_SANDBOX_WORKTREE_VOLUME to its PersistentVolumeClaim name"
        )
    # Same quantity for request and limit: the scheduler reserves what the sandbox may use.
    resources = {"cpu": str(spec.limits.cpus), "memory": f"{spec.limits.memory_mb}Mi"}
    user = {"runAsNonRoot": True, "runAsUser": spec.run_as_uid, "runAsGroup": spec.run_as_gid}
    pod_spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,  # no injected service addresses in the environment
        "restartPolicy": "Never",
        "securityContext": {**user, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [
            {
                "name": _CONTAINER,
                "image": spec.image,
                "command": ["tini", "--", "sleep", "infinity"],
                "workingDir": "/workspace",
                "env": [{"name": k, "value": v} for k, v in spec.env.items()],
                "securityContext": {
                    **user,
                    "privileged": False,
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
                "resources": {"limits": resources, "requests": resources},
                "volumeMounts": [
                    {
                        "name": "workspace",
                        "mountPath": "/workspace",
                        "subPath": subpath,
                        "readOnly": spec.read_only_workspace,
                    },
                    {"name": "tmp", "mountPath": "/tmp"},  # nosec B108  # pod-private tmpfs
                    {"name": "home", "mountPath": "/home/scf"},
                    # The home of sandbox images built before the rename (#595 follow-up).
                    {"name": "home", "mountPath": "/home/forge"},
                ],
            }
        ],
        "volumes": [
            {"name": "workspace", "persistentVolumeClaim": {"claimName": spec.worktree_volume}},
            {
                "name": "tmp",
                "emptyDir": {"medium": "Memory", "sizeLimit": f"{spec.limits.tmpfs_mb}Mi"},
            },
            {"name": "home", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}},
        ],
    }
    if runtime_class:
        pod_spec["runtimeClassName"] = runtime_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": _container_name(spec),
            "namespace": namespace,
            "labels": _pod_labels(
                {
                    "sandbox": "true",
                    "agent_run_id": str(spec.agent_run_id),
                    "workspace_id": str(spec.workspace_id),
                    # A network policy (#234) selects on this to deny or allow egress.
                    "sandbox_network": spec.network.value,
                }
            ),
        },
        "spec": pod_spec,
    }


class KubernetesSandboxSession(ContainerSandboxSession):
    """One sandbox pod; reuses the container session's run, capping and timeout contract."""

    def __init__(
        self,
        spec: SandboxSpec,
        *,
        core_api: Any,
        pod_exec: Callable[..., Any],
        namespace: str,
        pod_name: str,
        runtime_class: str | None,
        artifact_store: ArtifactStore | None = None,
        output_cap_bytes: int = 262144,
    ) -> None:
        super().__init__(
            spec,
            client=core_api,
            container=None,
            artifact_store=artifact_store,
            output_cap_bytes=output_cap_bytes,
        )
        self._pod_exec = pod_exec
        self._namespace = namespace
        self.sandbox_id = pod_name
        self.runtime = runtime_class

    async def teardown(self, *, reason: str = "completed") -> None:
        await asyncio.to_thread(self._kill)

    def _exec_sync(
        self, exec_cmd: list[str], cwd: str, env: Mapping[str, str] | None
    ) -> dict[str, Any]:
        try:
            result = self._pod_exec_sync(exec_cmd, cwd, env)
        except Exception as exc:
            if (ended := self._await_end()) is None:
                raise
            raise SandboxExecError(ended) from exc
        if result["exit_code"] == _KILLED and (ended := self._await_end()):
            result["stderr"] += f"\n{ended}".encode()  # the command ended with its pod
        return result

    def _await_end(self) -> str | None:
        """That the pod has ended, and why; ``None`` when it does not report an end in time."""
        deadline = time.monotonic() + _ENDED_REPORT_SECONDS
        while (reason := self._end_reason()) is None:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)
        return f"the sandbox pod {self.sandbox_id} has ended: {reason}"

    def _end_reason(self) -> str | None:
        """Why the pod can run nothing more; ``None`` while it can, or when unknown."""
        try:
            pod = self._client.read_namespaced_pod(self.sandbox_id, self._namespace)
        except Exception as exc:
            return "it was deleted" if _status(exc) == 404 else None
        limit = f"its memory limit of {self._spec.limits.memory_mb} MiB"
        if self._oom_killed(pod):
            return f"it passed {limit} (OOMKilled)"
        if pod.metadata.deletion_timestamp is not None:
            return "it was deleted"
        if pod.status.reason:  # the kubelet's own, such as Evicted
            return f"{pod.status.reason}: {pod.status.message or ''}".rstrip(": ")
        for status in pod.status.container_statuses or []:
            if (terminated := status.state.terminated) is not None:
                if terminated.exit_code == _KILLED:  # a runtime can miss that memory was why
                    return f"it was killed (exit code {_KILLED}), most likely at {limit}"
                return f"{terminated.reason} (exit code {terminated.exit_code})"
        return f"phase {pod.status.phase}" if pod.status.phase in _ENDED_PHASES else None

    def _pod_exec_sync(
        self, exec_cmd: list[str], cwd: str, env: Mapping[str, str] | None
    ) -> dict[str, Any]:
        # Pod exec has no working directory or environment: set both in the shell.
        prefix = (
            "env " + " ".join(shlex.quote(f"{k}={v}") for k, v in env.items()) + " " if env else ""
        )
        command = [*exec_cmd[:-1], f"cd {shlex.quote(cwd)} && {prefix}{exec_cmd[-1]}"]
        ws = self._pod_exec(
            self.sandbox_id,
            self._namespace,
            container=_CONTAINER,
            command=command,
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            binary=True,
            _preload_content=False,
        )
        # Keep only what can be returned or offloaded, as the container session does.
        keep = _MAX_ARTIFACT_BYTES if self._artifact_store else self._output_cap_bytes + 1
        stdout_b, stderr_b = bytearray(), bytearray()
        next_check = time.monotonic() + _ENDED_POLL_SECONDS
        try:
            while ws.is_open():
                ws.update(timeout=1)
                if time.monotonic() >= next_check:
                    # A pod that ends can leave the stream open with nothing more on it.
                    if self._end_reason() is not None:
                        raise SandboxExecError("the sandbox pod has ended")
                    next_check = time.monotonic() + _ENDED_POLL_SECONDS
                if ws.peek_stdout():
                    stdout_b += ws.read_stdout()[: max(0, keep - len(stdout_b))]
                if ws.peek_stderr():
                    stderr_b += ws.read_stderr()[: max(0, keep - len(stderr_b))]
            exit_code = ws.returncode
        finally:
            ws.close()
        return {
            "exit_code": known_status(exit_code),
            "stdout": bytes(stdout_b),
            "stderr": bytes(stderr_b),
            "timed_out": False,
        }

    def _read_oom(self) -> bool:
        try:
            return self._oom_killed(
                self._client.read_namespaced_pod(self.sandbox_id, self._namespace)
            )
        except Exception:
            return False

    @staticmethod
    def _oom_killed(pod: Any) -> bool:
        for status in pod.status.container_statuses or []:
            for state in (status.state, status.last_state):
                terminated = getattr(state, "terminated", None)
                if terminated is not None and terminated.reason == "OOMKilled":
                    return True
        return False

    def _kill(self) -> None:
        # Best-effort; the reaper backstops any pod that survives.
        with contextlib.suppress(Exception):
            self._client.delete_namespaced_pod(
                self.sandbox_id, self._namespace, grace_period_seconds=0
            )


class KubernetesSandboxProvider:
    """Builds and reaps sandbox pods for one container-backed kind."""

    def __init__(
        self,
        *,
        kind: SandboxKind,
        namespace: str,
        runtime_classes: Mapping[SandboxKind, str],
        legacy_namespace: str | None = None,
        legacy_runtime_classes: Mapping[SandboxKind, str] | None = None,
        core_api: Any = None,
        node_api: Any = None,
        pod_exec: Callable[..., Any] | None = None,
        artifact_store: ArtifactStore | None = None,
        output_cap_bytes: int = 262144,
        max_ttl_seconds: int = 21600,
        pod_start_timeout_seconds: int = 120,
        poll_seconds: float = 1.0,
        policy_check_address: str = "",
        connect: Callable[..., Any] = socket.create_connection,
    ) -> None:
        if kind is SandboxKind.WORKTREE:
            raise ValueError("the worktree tier runs no pod")
        self.kind = kind
        self._namespace = namespace
        self._runtime_classes = dict(runtime_classes)
        # Names from before the rename, used while only they exist in the cluster.
        self._legacy_namespace = legacy_namespace
        self._legacy_runtime_classes = dict(legacy_runtime_classes or {})
        self._namespace_found = False
        self._core_api = core_api
        self._node_api = node_api
        self._pod_exec = pod_exec
        self._artifact_store = artifact_store
        self._output_cap_bytes = output_cap_bytes
        self._max_ttl_seconds = max_ttl_seconds
        self._pod_start_timeout_seconds = pod_start_timeout_seconds
        self._poll_seconds = poll_seconds
        self._policy_check_address = policy_check_address
        self._connect = connect

    def _apis(self) -> tuple[Any, Any, Callable[..., Any]]:
        if self._core_api is None or self._node_api is None or self._pod_exec is None:
            self._core_api, self._node_api, self._pod_exec = _load_kubernetes()
        return self._core_api, self._node_api, self._pod_exec

    def _runtime_class(self, kind: SandboxKind) -> str | None:
        if kind in (SandboxKind.GVISOR, SandboxKind.MICROVM):
            name = self._runtime_classes.get(kind)
            if not name:
                raise SandboxRuntimeUnavailable(
                    f"no RuntimeClass is configured for the {kind} tier"
                )
            return name
        return None

    def preflight_check(self, kind: SandboxKind | None = None) -> None:
        """Require a reachable API, the namespace and the kind's RuntimeClass; never downgrade."""
        core, node, _ = self._apis()
        try:
            self._find_namespace(core)
        except Exception as exc:
            status = _status(exc)
            if status is None:
                raise SandboxStartupError(f"Kubernetes API unreachable: {exc}") from exc
            if status == 404:
                raise SandboxStartupError(
                    f"sandbox namespace {self._namespace!r} does not exist "
                    "(SCF_SANDBOX_K8S_NAMESPACE)"
                ) from exc
            raise SandboxStartupError(
                f"cannot read sandbox namespace {self._namespace!r}: HTTP {status}"
            ) from exc
        runtime_class = self._runtime_class(kind or self.kind)
        if runtime_class is None:
            return
        try:
            self._find_runtime_class(node, kind or self.kind, runtime_class)
        except Exception as exc:
            status = _status(exc)
            if status == 404:
                raise SandboxRuntimeUnavailable(
                    f"the {kind or self.kind} tier needs RuntimeClass {runtime_class!r}, "
                    "which does not exist in the cluster"
                ) from exc
            if status == 403:
                # RuntimeClasses are cluster-scoped and the chart grants nothing cluster-wide.
                # Still fails closed: the API server refuses a pod that names a missing one.
                logger.warning("not allowed to read RuntimeClass %r: not verified", runtime_class)
                return
            raise SandboxRuntimeUnavailable(
                f"cannot verify RuntimeClass {runtime_class!r}: "
                f"{f'HTTP {status}' if status else exc}"
            ) from exc

    def _find_namespace(self, core: Any) -> None:
        try:
            core.read_namespace(self._namespace)
        except Exception as exc:
            old = self._legacy_namespace
            if _status(exc) not in _UNSEEN or not old or not _exists(core.read_namespace, old):
                raise
            warn_once(f"sandbox namespace {old!r}", f"{self._namespace!r}")
            self._namespace = old
        self._namespace_found = True

    def _find_runtime_class(self, node: Any, kind: SandboxKind, name: str) -> None:
        try:
            node.read_runtime_class(name)
        except Exception as exc:
            old = self._legacy_runtime_classes.get(kind)
            if _status(exc) not in _UNSEEN or not old or not _exists(node.read_runtime_class, old):
                raise
            warn_once(f"RuntimeClass {old!r}", f"{name!r}")
            self._runtime_classes[kind] = old

    async def preflight(self) -> None:
        await asyncio.to_thread(self.preflight_check)

    async def create(self, spec: SandboxSpec) -> KubernetesSandboxSession:
        if spec.image is None:
            raise SandboxStartupError("pod sandbox requires an image")
        if spec.kind is SandboxKind.WORKTREE:
            raise SandboxStartupError("the worktree tier runs no pod")
        runtime_class = self._runtime_class(spec.kind)
        core, _, pod_exec = self._apis()
        if runtime_class is not None or (self._legacy_namespace and not self._namespace_found):
            await asyncio.to_thread(self.preflight_check, spec.kind)
            runtime_class = self._runtime_class(spec.kind)
        check_at = await asyncio.to_thread(self._policy_check_target)
        body = build_pod_body(spec, namespace=self._namespace, runtime_class=runtime_class)
        name = body["metadata"]["name"]

        def _create_and_wait() -> None:
            core.create_namespaced_pod(self._namespace, body)
            try:
                self._wait_running(core, name)
            except BaseException:
                with contextlib.suppress(Exception):
                    core.delete_namespaced_pod(name, self._namespace, grace_period_seconds=0)
                raise

        try:
            await asyncio.to_thread(_create_and_wait)
        except SandboxStartupError:
            raise
        except Exception as exc:
            raise SandboxStartupError(f"failed to start sandbox pod: {exc}") from exc

        session = KubernetesSandboxSession(
            spec,
            core_api=core,
            pod_exec=pod_exec,
            namespace=self._namespace,
            pod_name=name,
            runtime_class=runtime_class,
            artifact_store=self._artifact_store,
            output_cap_bytes=self._output_cap_bytes,
        )
        try:
            await self._policy_in_effect(session, check_at)
        except BaseException:
            await session.teardown(reason="failed")
            raise
        await session.setup()
        return session

    def _policy_check_target(self) -> tuple[str, int]:
        """The address no sandbox may reach, as the worker reaches it now.

        By default the API server's, which every pod can reach without a network policy.
        """
        address = self._policy_check_address
        if not address and (host := os.environ.get("KUBERNETES_SERVICE_HOST")):
            address = f"{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        host, _, port = address.rpartition(":")
        if not host or not port.isdigit():
            raise SandboxStartupError(
                "cannot check that the sandbox's network policy is in effect: set "
                "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS to a host:port that any pod without a "
                "network policy can reach"
            )
        return self._reach(host.strip("[]"), int(port))

    def _reach(self, host: str, port: int) -> tuple[str, int]:
        """``host`` as an IP address, once this worker has connected to it."""
        try:
            with self._connect((host, port), timeout=5) as connection:
                return connection.getpeername()[0], port
        except OSError as exc:
            raise SandboxStartupError(
                "cannot check that the sandbox's network policy is in effect: this worker "
                f"cannot reach {host} port {port} either ({exc}). "
                "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS names another address"
            ) from exc

    async def _policy_in_effect(
        self, session: KubernetesSandboxSession, check_at: tuple[str, int]
    ) -> None:
        """Wait until the sandbox's network policy is in effect; refuse the pod when it is not.

        The worker reaches the same address before and after, so an address that is down
        does not pass for a blocked one.
        """
        # shortcut: one address of one IP family; check a second one if a plugin turns
        # out to apply a pod's rules per family or per address.
        host, port = check_at
        args = shlex.join(["_", host, str(port), str(_POLICY_TIMEOUT_SECONDS)])
        try:
            out = await session.run(
                f"bash -c {shlex.quote(_POLICY_CHECK)} {args}",
                cwd=session.workspace_dir,
                timeout_s=_POLICY_TIMEOUT_SECONDS + 10,
            )
        except SandboxExecError as exc:
            raise SandboxStartupError(f"cannot check the sandbox's network policy: {exc}") from exc
        found = out.stdout.strip()
        if out.exit_code != 0 or found not in ("blocked", "open"):
            raise SandboxStartupError(
                "cannot check that the sandbox's network policy is in effect: the image "
                "needs bash and timeout "
                f"(exit {out.exit_code}: {(out.stderr or found).strip()[:200]})"
            )
        if found == "open":
            raise SandboxStartupError(
                f"the sandbox's network policy is not in effect after {_POLICY_TIMEOUT_SECONDS} "
                f"seconds: the pod still reaches {host} port {port}. The sandbox namespace needs "
                "a policy that denies egress and a network plugin that applies it"
            )
        await asyncio.to_thread(self._reach, host, port)

    def _wait_running(self, core: Any, name: str) -> None:
        """Wait for the pod to run; fail with the scheduler's or kubelet's reason."""
        deadline = time.monotonic() + self._pod_start_timeout_seconds
        while True:
            pod = core.read_namespaced_pod(name, self._namespace)
            phase = pod.status.phase
            if phase == "Running":
                return
            reason, fatal = _pending_reason(pod)
            if phase in _ENDED_PHASES or fatal or time.monotonic() >= deadline:
                raise SandboxStartupError(
                    f"sandbox pod {name} did not start: {reason or f'phase {phase}'}"
                )
            time.sleep(self._poll_seconds)

    async def reap_orphans(self, *, ended_runs: Mapping[str, datetime] | None = None) -> int:
        core, _, _ = self._apis()

        def _reap() -> int:
            if self._legacy_namespace and not self._namespace_found:
                with contextlib.suppress(Exception):  # the list below reports it
                    self._find_namespace(core)
            # Pods started before the rename carry only the old label, and may run in
            # the old namespace when the new one has since been created.
            found: dict[str, Any] = {}
            namespace_of: dict[str, str] = {}
            for namespace in dict.fromkeys(filter(None, (self._namespace, self._legacy_namespace))):
                for label in (SANDBOX_LABEL, LEGACY_SANDBOX_LABEL):
                    try:
                        items = core.list_namespaced_pod(
                            namespace, label_selector=f"{label}=true"
                        ).items
                    except Exception:
                        if namespace == self._namespace:
                            raise
                        items = []  # the old namespace is gone
                    for pod in items:
                        found.setdefault(pod.metadata.name, pod)
                        namespace_of.setdefault(pod.metadata.name, namespace)
            pods = list(found.values())
            removed = 0
            for pod in select_orphan_pods(
                pods,
                now=datetime.now(UTC),
                max_ttl_seconds=self._max_ttl_seconds,
                ended_runs=ended_runs or {},
            ):
                try:
                    core.delete_namespaced_pod(
                        pod.metadata.name, namespace_of[pod.metadata.name], grace_period_seconds=0
                    )
                    removed += 1
                except Exception:  # one pod's failure must not stop the sweep
                    logger.warning(
                        "could not reap sandbox pod %s", pod.metadata.name, exc_info=True
                    )
            return removed

        return await asyncio.to_thread(_reap)


# A role that names only the old objects gets 403 for the new names, not 404.
_UNSEEN = (403, 404)


def _exists(read: Callable[[str], Any], name: str) -> bool:
    try:
        read(name)
    except Exception:
        return False
    return True


def _pod_labels(values: dict[str, str]) -> dict[str, str]:
    """Each label under ``scf.`` and, until 0.2.0, ``forge.``: network policies an
    operator wrote against the old keys keep selecting the pod (#595 follow-up)."""
    return {f"{p}.{key}": value for p in ("scf", "forge") for key, value in values.items()}


def _pending_reason(pod: Any) -> tuple[str, bool]:
    """Why a pod is not running yet, and whether waiting longer cannot help."""
    init = getattr(pod.status, "init_container_statuses", None) or []
    for status in [*init, *(pod.status.container_statuses or [])]:
        waiting = getattr(status.state, "waiting", None)
        if waiting is not None and waiting.reason:
            text = f"{waiting.reason}: {waiting.message or ''}".rstrip(": ")
            return text, waiting.reason in _FATAL_WAIT_REASONS
    for condition in pod.status.conditions or []:
        if condition.type == "PodScheduled" and condition.status == "False":
            return f"{condition.reason}: {condition.message or ''}".rstrip(": "), False
    return "", False


def select_orphan_pods(
    pods: list[Any],
    *,
    now: datetime,
    max_ttl_seconds: int,
    ended_runs: Mapping[str, datetime],
) -> list[Any]:
    """Pure selection: which labelled sandbox pods to delete.

    Only pods labelled ``scf.sandbox=true`` (or, from before the rename,
    ``forge.sandbox=true``) are candidates. One is an orphan when it
    has ended, its run ended after it was started, it names no run (its run is unknown), or it is
    older than the TTL. A pod of a live run inside the TTL is left alone.
    """
    orphans: list[Any] = []
    for pod in pods:
        labels = pod.metadata.labels or {}
        if "true" not in (labels.get(SANDBOX_LABEL), labels.get(LEGACY_SANDBOX_LABEL)):
            continue
        created = pod.metadata.creation_timestamp
        expired = created is not None and (now - created).total_seconds() > max_ttl_seconds
        leftover = created is not None and outlived_run(labels, created, ended_runs)
        ended = pod.status.phase in _ENDED_PHASES
        if ended or not sandbox_run_id(labels) or leftover or expired:
            orphans.append(pod)
    return orphans


__all__ = [
    "KubernetesSandboxProvider",
    "KubernetesSandboxSession",
    "build_pod_body",
    "select_orphan_pods",
]
