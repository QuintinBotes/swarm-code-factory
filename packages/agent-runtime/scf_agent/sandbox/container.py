"""Per-task Docker container sandbox provider (F19 — V2 isolation).

``ContainerSandboxProvider`` runs allow-listed commands inside a disposable,
locked-down container whose filesystem is exactly the run's worktree subpath
mounted at ``/workspace``. Hardening (all applied at create): non-root uid/gid,
read-only root fs + tmpfs scratch, ``cap_drop: ALL``, ``no-new-privileges``,
CPU/memory/PID limits, ``network=none`` by default. The worker reaches the daemon
only through ``docker-socket-proxy`` (``DOCKER_HOST=tcp://docker-proxy:2375``); it
never touches the raw socket.

The Docker SDK is imported lazily so the package imports without a daemon (unit
tests inject a fake client). A real, unreachable daemon raises
:class:`SandboxStartupError` — never a silent downgrade to host execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import posixpath
import re
import shlex
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from scf_agent.sandbox.base import (
    ArtifactStore,
    SandboxExecError,
    SandboxRuntimeUnavailable,
    SandboxStartupError,
    known_status,
)
from scf_agent.sandbox.output import cap_output
from scf_contracts import CommandOutput, SandboxKind, SandboxNetwork, SandboxSpec

SANDBOX_LABEL = "scf.sandbox"
RUN_ID_LABEL = "scf.agent_run_id"
#: The labels of sandboxes started before the rename (#595 follow-up). The
#: reaper still finds and reads them, so an upgrade does not orphan any; drop in 0.2.0.
LEGACY_SANDBOX_LABEL = "forge.sandbox"
LEGACY_RUN_ID_LABEL = "forge.agent_run_id"
_KILL_GRACE_SECONDS = 10
#: Clocks differ and a pod's start time is in whole seconds, so a sandbox started this close
#: to its run's end is left to the TTL: it may be the run's checks.
_ENDED_RUN_MARGIN = timedelta(seconds=60)
#: Volume subpath mounts arrived in Docker Engine 26.1 (API 1.45).
_MIN_API_VERSION = (1, 45)
#: The most of one stream kept for the artifact store; past it the output is dropped.
_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024


def _load_docker() -> Any:
    """Import the docker SDK or raise a startup error (never a silent fallback)."""
    try:
        import docker
    except ModuleNotFoundError as exc:  # pragma: no cover - dep is declared
        raise SandboxStartupError("docker SDK is not installed") from exc
    return docker


#: Where the toolchains keep packages when the sandbox has a ``/deps``, so what a setup
#: downloads outlives its sandbox (#693). The images keep them on the ``/tmp`` tmpfs.
_DEPS_ENV = {
    "CARGO_HOME": "/deps/cargo",
    "CARGO_TARGET_DIR": "/deps/target",  # so what a setup builds is kept too
    "COREPACK_HOME": "/deps/corepack",
    "GOPATH": "/deps/go",
    "NUGET_PACKAGES": "/deps/nuget",
    "UV_CACHE_DIR": "/deps/uv",
    "XDG_CACHE_HOME": "/deps/cache",
    "npm_config_cache": "/deps/npm",
    "npm_config_store_dir": "/deps/pnpm",
}


def _container_name(spec: SandboxSpec) -> str:
    """The container's name. sandbox-proxy reads a sandbox's registries from it, through
    Docker's DNS, so nothing in the sandbox can widen them (deploy/sandbox/squid.conf)."""
    if spec.registries:
        return ".".join([f"scf-setup-{spec.agent_run_id.hex}", *spec.registries])
    return f"scf-sbx-{spec.agent_run_id}"


def _validate_subpath(subpath: str) -> str:
    """``subpath``, refused unless it names one directory inside the worktree volume."""
    if not subpath:
        # Without a subpath the sandbox would see every run's checkout on the volume.
        raise SandboxStartupError(
            "refusing to mount the whole worktree volume: the sandbox needs the run's "
            "checkout under SCF_SANDBOX_WORKTREE_ROOT"
        )
    if {"", ".", ".."} & set(subpath.split("/")):  # absolute, the volume root, or out of it
        raise SandboxStartupError(
            f"refusing worktree subpath {subpath!r}: it must name one directory inside the volume"
        )
    return subpath


def _build_create_kwargs(spec: SandboxSpec) -> dict[str, Any]:
    """The exact ``containers.create`` kwargs (hardening matrix)."""
    subpaths = {"/workspace": _validate_subpath(spec.worktree_subpath)}
    if spec.deps_subpath:
        subpaths["/deps"] = _validate_subpath(spec.deps_subpath)
    docker = _load_docker()
    # The docker SDK Mount does not yet expose ``subpath`` (Engine >= 26.1's
    # ``volume-subpath``); inject ``VolumeOptions.Subpath`` directly. Mount is a
    # plain dict subclass, so the extra key serialises through to the daemon.
    mounts = []
    for target, subpath in subpaths.items():
        mount = docker.types.Mount(
            target=target,
            source=spec.worktree_volume,
            type="volume",
            # Only the checkout: the caches beside it are scratch.
            read_only=spec.read_only_workspace and target == "/workspace",
        )
        mount["VolumeOptions"] = {"Subpath": subpath}
        mounts.append(mount)
    environment = {**(_DEPS_ENV if spec.deps_subpath else {}), **spec.env}
    return {
        "image": spec.image,
        "command": ["tini", "--", "sleep", "infinity"],
        "name": _container_name(spec),
        "labels": {
            SANDBOX_LABEL: "true",
            RUN_ID_LABEL: str(spec.agent_run_id),
            "scf.workspace_id": str(spec.workspace_id),
        },
        "user": f"{spec.run_as_uid}:{spec.run_as_gid}",
        "working_dir": "/workspace",
        "mounts": mounts,
        "network_mode": "none",
        "read_only": True,
        "tmpfs": {
            # exec: test runners run what they build there (go test, a test's own
            # scripts), as they may in the writable /workspace already (#598).
            "/tmp": f"size={spec.limits.tmpfs_mb}m,exec",
            # Owned by the run's uid: a tmpfs over the image's home is root's otherwise,
            # and tools that keep state there (the .NET CLI) fail (#598).
            "/home/scf": f"size=64m,uid={spec.run_as_uid},gid={spec.run_as_gid}",
            # The home of sandbox images built before the rename (#595 follow-up).
            "/home/forge": f"size=64m,uid={spec.run_as_uid},gid={spec.run_as_gid}",
        },
        "mem_limit": f"{spec.limits.memory_mb}m",
        "nano_cpus": int(spec.limits.cpus * 1_000_000_000),
        "pids_limit": spec.limits.pids_limit,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "environment": environment,
        "auto_remove": False,
        "detach": True,
    }


class ContainerSandboxSession:
    """A live container bound to one worktree; runs many ``exec``s then tears down."""

    def __init__(
        self,
        spec: SandboxSpec,
        *,
        client: Any,
        container: Any,
        artifact_store: ArtifactStore | None = None,
        output_cap_bytes: int = 262144,
    ) -> None:
        self._spec = spec
        self._client = client
        self._container = container
        self._artifact_store = artifact_store
        self._output_cap_bytes = output_cap_bytes
        self._killed = False
        # F34: the same session serves container/gvisor/microvm — the kind (and
        # the OCI runtime that realises it) travels with the spec.
        self.kind = spec.kind if spec.kind is not SandboxKind.WORKTREE else SandboxKind.CONTAINER
        self.sandbox_id = str(getattr(container, "id", "") or "")
        self.workspace_dir = "/workspace"
        self.host_worktree_path = spec.host_worktree_path
        #: Whether the daemon confirmed, at teardown, that the container is gone.
        self.removed = False
        # F34 runtime/VM provenance (populated by the kernel-boundary providers).
        self.runtime: str | None = spec.runtime
        self.guest_kernel_version: str | None = None
        self.boot_ms: int | None = None

    async def setup(self) -> None:
        for command in self._spec.setup_commands:
            await self.run(
                command,
                cwd=self.workspace_dir,
                timeout_s=self._spec.exec_timeout_seconds,
            )

    async def teardown(self, *, reason: str = "completed") -> None:
        def _remove() -> None:
            # Best-effort; the reaper backstops any container that survives.
            try:
                self._container.remove(force=True)
                self.removed = True
            except Exception as exc:
                self.removed = getattr(exc, "status_code", None) == 404  # gone already

        await asyncio.to_thread(_remove)

    async def run(
        self,
        command: str,
        *,
        cwd: str,
        timeout_s: int,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput:
        normalized = posixpath.normpath(cwd)
        if normalized != self.workspace_dir and not normalized.startswith(f"{self.workspace_dir}/"):
            raise SandboxExecError(f"working directory {cwd!r} is outside {self.workspace_dir}")
        # The worker, a different uid, edits, commits and removes what a command writes.
        quoted = shlex.quote(f"umask 0000; {command}")
        wrapped = f"timeout --kill-after={_KILL_GRACE_SECONDS}s {timeout_s}s sh -lc {quoted}"
        exec_cmd = ["/bin/sh", "-lc", wrapped]
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._exec_sync, exec_cmd, cwd, env),
                timeout=timeout_s + _KILL_GRACE_SECONDS + 5,
            )
        except TimeoutError:
            # The container-side `timeout` wedged; kill the container as a backstop.
            await asyncio.to_thread(self._kill)
            result = {"exit_code": 124, "stdout": b"", "stderr": b"", "timed_out": True}
        except Exception as exc:
            raise SandboxExecError(f"exec failed: {exc}") from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = int(result["exit_code"])
        timed_out = bool(result.get("timed_out")) or exit_code == 124
        oom_killed = await asyncio.to_thread(self._read_oom)

        stdout, stdout_ref = cap_output(
            _to_text(result["stdout"]),
            cap_bytes=self._output_cap_bytes,
            store=self._artifact_store,
            key=self._artifact_key("stdout"),
        )
        stderr, stderr_ref = cap_output(
            _to_text(result["stderr"]),
            cap_bytes=self._output_cap_bytes,
            store=self._artifact_store,
            key=self._artifact_key("stderr"),
        )
        return CommandOutput(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            timed_out=timed_out,
            oom_killed=oom_killed,
            stdout_artifact_ref=stdout_ref,
            stderr_artifact_ref=stderr_ref,
            sandbox_kind=self.kind,
            container_id=self.sandbox_id or None,
        )

    # -- daemon calls (run off-thread) ------------------------------------- #
    def _exec_sync(
        self, exec_cmd: list[str], cwd: str, env: Mapping[str, str] | None
    ) -> dict[str, Any]:
        api = self._client.api
        created = api.exec_create(
            self._container.id,
            exec_cmd,
            workdir=cwd,
            environment=dict(env) if env is not None else None,
            user=f"{self._spec.run_as_uid}:{self._spec.run_as_gid}",
        )
        exec_id = created["Id"] if isinstance(created, dict) else created
        # Stream and keep only what can be returned or offloaded, so a command's
        # output cannot grow the worker's memory; the rest is read and dropped.
        keep = _MAX_ARTIFACT_BYTES if self._artifact_store else self._output_cap_bytes + 1
        stdout_b, stderr_b = bytearray(), bytearray()
        for out_chunk, err_chunk in api.exec_start(exec_id, stream=True, demux=True):
            if out_chunk and len(stdout_b) < keep:
                stdout_b += out_chunk[: keep - len(stdout_b)]
            if err_chunk and len(stderr_b) < keep:
                stderr_b += err_chunk[: keep - len(stderr_b)]
        # The command has ended when the daemon says so.
        # run() kills the container at the command's own limit, which ends this wait.
        while (inspected := api.exec_inspect(exec_id)).get("Running") and not self._killed:
            time.sleep(1)
        return {
            "exit_code": known_status(inspected.get("ExitCode")),
            "stdout": bytes(stdout_b),
            "stderr": bytes(stderr_b),
            "timed_out": False,
        }

    def _read_oom(self) -> bool:
        try:
            self._container.reload()
            return bool(self._container.attrs.get("State", {}).get("OOMKilled"))
        except Exception:
            return False

    def _kill(self) -> None:
        self._killed = True
        with contextlib.suppress(Exception):
            self._container.kill()

    def _artifact_key(self, stream: str) -> str:
        return f"sandbox/{self._spec.agent_run_id}/{uuid.uuid4().hex}.{stream}.log"


class ContainerSandboxProvider:
    """Builds + reaps per-task Docker container sandboxes (``container`` isolation)."""

    kind = SandboxKind.CONTAINER

    def __init__(
        self,
        *,
        docker_host: str = "tcp://docker-proxy:2375",
        client: Any = None,
        egress_network: str = "scf_sandbox_egress",
        egress_proxy: str = "http://sandbox-proxy:3128",
        artifact_store: ArtifactStore | None = None,
        output_cap_bytes: int = 262144,
        max_ttl_seconds: int = 21600,
    ) -> None:
        self._docker_host = docker_host
        self._client = client
        self._egress_network = egress_network
        self._egress_proxy = egress_proxy
        self._artifact_store = artifact_store
        self._output_cap_bytes = output_cap_bytes
        self._max_ttl_seconds = max_ttl_seconds

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        docker = _load_docker()
        try:
            self._client = docker.DockerClient(base_url=self._docker_host)
            self._client.ping()
        except Exception as exc:
            raise SandboxStartupError(
                f"docker daemon unreachable at {self._docker_host}: {exc}"
            ) from exc
        return self._client

    def preflight_check(self) -> None:
        """Synchronous runtime-availability check (no-op for plain runc containers).

        The F34 kernel-boundary providers override this to require their OCI
        runtime (and ``/dev/kvm`` for microvm); the factory runs it at worker
        boot so misconfiguration fails before any task runs.
        """
        return None

    async def preflight(self) -> None:
        """Raise :class:`SandboxRuntimeUnavailable` if this provider is unusable."""
        self.preflight_check()
        await asyncio.to_thread(self._check_engine_version)

    def _check_engine_version(self) -> None:
        """Refuse an engine that cannot mount one run's subpath of the worktree volume."""
        reported = str(self._ensure_client().version().get("ApiVersion", ""))
        match = re.match(r"(\d+)\.(\d+)", reported)
        if match is None or (int(match[1]), int(match[2])) < _MIN_API_VERSION:
            raise SandboxRuntimeUnavailable(
                "Docker Engine 26.1 or newer (API 1.45) is required to mount one run's "
                f"checkout; the daemon reports API {reported or 'unknown'}"
            )

    def _create_kwargs(self, spec: SandboxSpec) -> dict[str, Any]:
        """The ``containers.create`` kwargs — the single hook F34 providers extend."""
        kwargs = _build_create_kwargs(spec)
        if spec.network is SandboxNetwork.EGRESS:
            # Only the internal egress network, never `bridge`: the proxy is the one way out.
            kwargs["network_mode"] = self._egress_network
            proxy = {
                "HTTP_PROXY": self._egress_proxy,
                "HTTPS_PROXY": self._egress_proxy,
                "NO_PROXY": "localhost,127.0.0.1",
            }
            # Set after the spec's env, so a spec cannot point the sandbox elsewhere.
            kwargs["environment"] = {
                **kwargs["environment"],
                **proxy,
                **{name.lower(): value for name, value in proxy.items()},
            }
        return kwargs

    async def create(self, spec: SandboxSpec) -> ContainerSandboxSession:
        if spec.image is None:
            raise SandboxStartupError("container sandbox requires an image")
        client = self._ensure_client()
        kwargs = self._create_kwargs(spec)

        def _create_and_start() -> Any:
            container = client.containers.create(**kwargs)
            container.start()
            return container

        try:
            container = await asyncio.to_thread(_create_and_start)
        except SandboxStartupError:
            raise
        except Exception as exc:
            raise SandboxStartupError(f"failed to start sandbox container: {exc}") from exc

        session = self._build_session(spec, client=client, container=container)
        await session.setup()
        return session

    def _build_session(
        self, spec: SandboxSpec, *, client: Any, container: Any
    ) -> ContainerSandboxSession:
        """Session construction hook (F34 providers substitute a subclass)."""
        return ContainerSandboxSession(
            spec,
            client=client,
            container=container,
            artifact_store=self._artifact_store,
            output_cap_bytes=self._output_cap_bytes,
        )

    async def reap_orphans(self, *, ended_runs: Mapping[str, datetime] | None = None) -> int:
        client = self._ensure_client()

        def _reap() -> int:
            containers = list_sandbox_containers(client)
            now = datetime.now(UTC)
            removed = 0
            for container in select_orphans(
                containers,
                now=now,
                max_ttl_seconds=self._max_ttl_seconds,
                ended_runs=ended_runs or {},
            ):
                try:
                    container.remove(force=True)
                    removed += 1
                except Exception:
                    continue
            return removed

        return await asyncio.to_thread(_reap)


def list_sandbox_containers(client: Any) -> list[Any]:
    """Every sandbox container, under the current label or the pre-rename one."""
    found: dict[str, Any] = {}
    for label in (SANDBOX_LABEL, LEGACY_SANDBOX_LABEL):
        for container in client.containers.list(all=True, filters={"label": f"{label}=true"}):
            found.setdefault(container.id, container)
    return list(found.values())


def sandbox_run_id(labels: dict[str, str] | None) -> str | None:
    """The run a sandbox container belongs to, from either label spelling."""
    labels = labels or {}
    return labels.get(RUN_ID_LABEL) or labels.get(LEGACY_RUN_ID_LABEL)


def outlived_run(
    labels: dict[str, str] | None, created: datetime, ended_runs: Mapping[str, datetime]
) -> bool:
    """Whether a sandbox was started for a run that has since ended.

    One started after the end is in use: a finished run's checks carry its id too.
    """
    ended = ended_runs.get(sandbox_run_id(labels) or "")
    return ended is not None and created + _ENDED_RUN_MARGIN < ended


def _to_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _container_age_seconds(container: Any, now: datetime) -> float:
    created = getattr(container, "attrs", {}).get("Created") if container else None
    if not created:
        return 0.0
    # Docker emits RFC3339 with up to nanosecond precision; clamp to microseconds.
    text = re.sub(r"(\.\d{6})\d*", r"\1", str(created)).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (now - parsed).total_seconds()


def select_orphans(
    containers: list[Any],
    *,
    now: datetime,
    max_ttl_seconds: int,
    ended_runs: Mapping[str, datetime],
) -> list[Any]:
    """Pure selection: which sandbox containers should be reaped.

    A container is an orphan when it is already exited/dead, OR its run ended after it
    was started (:func:`outlived_run`), OR it is older than the TTL.
    """
    orphans: list[Any] = []
    for container in containers:
        attrs = getattr(container, "attrs", {}) or {}
        status = str(attrs.get("State", {}).get("Status", "")).lower()
        labels = attrs.get("Config", {}).get("Labels", {}) or {}
        age = _container_age_seconds(container, now)
        is_terminal_status = status in {"exited", "dead", "removing"}
        is_leftover = outlived_run(labels, now - timedelta(seconds=age), ended_runs)
        if is_terminal_status or is_leftover or age > max_ttl_seconds:
            orphans.append(container)
    return orphans


__all__ = [
    "SANDBOX_LABEL",
    "ContainerSandboxProvider",
    "ContainerSandboxSession",
    "list_sandbox_containers",
    "outlived_run",
    "sandbox_run_id",
    "select_orphans",
]
