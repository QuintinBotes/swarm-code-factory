"""Env-bound sandbox configuration (F19 ``SandboxSettings``).

A plain (dependency-free) settings model with a :meth:`from_env` constructor so
the worker can build it from ``os.environ`` without adding ``pydantic-settings``.
Defaults mirror the slice's ``SCF_SANDBOX_*`` env table. ``SCF_SANDBOX_KIND``
is the workspace **minimum** isolation; a repo policy may strengthen but never
weaken it. The default is ``container``; ``worktree`` (host processes, no
boundary) must be set explicitly, and only in a development environment (#184).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict

from scf_agent.sandbox.base import SandboxTierNotAllowed
from scf_contracts import SandboxKind, SandboxNetwork
from scf_contracts import env as scf_env

# Default per-language image pins. Production overrides these with @sha256 digest
# pins via env (digest resolution needs registry access, unavailable offline).
DEFAULT_IMAGE_PYTHON = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0"
DEFAULT_IMAGE_NODE = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-node:0.1.0"
DEFAULT_IMAGE_GO = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-go:0.1.0"
DEFAULT_IMAGE_RUST = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-rust:0.1.0"
DEFAULT_IMAGE_DOTNET = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-dotnet:0.1.0"
DEFAULT_IMAGE_POLYGLOT = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-polyglot:0.1.0"

#: The toolchain each language name a policy may give runs on (#598). A name not
#: here (``yaml``, ``markdown``) needs no toolchain of its own.
TOOLCHAINS = {
    "python": "python",
    "py": "python",
    "node": "node",
    "nodejs": "node",
    "javascript": "node",
    "typescript": "node",
    "ts": "node",
    "js": "node",
    "go": "go",
    "golang": "go",
    "rust": "rust",
    "dotnet": "dotnet",
    ".net": "dotnet",
    "csharp": "dotnet",
    "c#": "dotnet",
    "fsharp": "dotnet",
    "f#": "dotnet",
}


def sandbox_toolchain(languages: Iterable[str]) -> str:
    """The one image key for a repository's languages (#598).

    The toolchain they name, ``polyglot`` when they name more than one, and
    ``python`` when they name none. The polyglot image holds python, node, rust
    and go; with .NET in the mix, the preflight fails the dotnet commands by name.
    """
    found = {TOOLCHAINS[k] for lang in languages if (k := lang.strip().lower()) in TOOLCHAINS}
    if len(found) > 1:
        return "polyglot"
    return found.pop() if found else "python"


#: Where the container-backed tiers run (``SCF_SANDBOX_BACKEND``).
SandboxBackend = Literal["docker", "kubernetes"]

#: The default namespace and RuntimeClass names before the rename (#595 follow-up).
#: A cluster set up then keeps working until 0.2.0: when the new object is missing and
#: the old one exists, the Kubernetes backend uses the old one and logs the deprecation.
LEGACY_K8S_NAMES = {
    "scf-sandbox": "forge-sandbox",
    "scf-gvisor": "forge-gvisor",
    "scf-kata-fc": "forge-kata-fc",
}

DEFAULT_EGRESS_ALLOWLIST = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    # cargo's sparse index and crate downloads (#598).
    "index.crates.io",
    "static.crates.io",
)

#: ``SCF_ENVIRONMENT`` values that are development. The same set as the API's
#: ``scf_api.auth.service._DEV_ENVIRONMENTS``; a test keeps the two identical.
DEV_ENVIRONMENTS = frozenset({"development", "dev", "local", "test", "testing"})


def check_tier_allowed(kind: SandboxKind, env: Mapping[str, str] | None = None) -> None:
    """Refuse the ``worktree`` tier outside a development environment (#184).

    The environment resolves as the API's does: ``SCF_ENVIRONMENT``, then the
    deprecated ``SCF_ENV``; unset is development.
    """
    if kind is not SandboxKind.WORKTREE:
        return
    e = scf_env.environ(env)
    environment = (e.get("SCF_ENVIRONMENT") or e.get("SCF_ENV") or "development").strip()
    if environment.lower() not in DEV_ENVIRONMENTS:
        raise SandboxTierNotAllowed(
            f"SCF_SANDBOX_KIND=worktree is development-only, and SCF_ENVIRONMENT is "
            f"{environment!r}: the worktree tier runs commands as host processes of the "
            "worker, with no isolation boundary. Use container (the default), gvisor or microvm."
        )


def _env_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


class SandboxSettings(BaseModel):
    """Resolved ``SCF_SANDBOX_*`` configuration (workspace defaults)."""

    model_config = ConfigDict(frozen=True)

    kind: SandboxKind = SandboxKind.CONTAINER
    #: Where the container-backed tiers run: a Docker daemon or Kubernetes pods (#233).
    #: The kind still names the isolation class; ``worktree`` ignores the backend.
    backend: SandboxBackend = "docker"
    docker_host: str = "tcp://docker-proxy:2375"
    image_python: str = DEFAULT_IMAGE_PYTHON
    image_node: str = DEFAULT_IMAGE_NODE
    image_go: str = DEFAULT_IMAGE_GO
    image_rust: str = DEFAULT_IMAGE_RUST
    image_dotnet: str = DEFAULT_IMAGE_DOTNET
    image_polyglot: str = DEFAULT_IMAGE_POLYGLOT
    allowed_images: tuple[str, ...] = ()
    worktree_volume: str = "scf_repos"
    #: Where the worker mounts ``worktree_volume``; run checkouts are made under it so a
    #: container sandbox can mount one run's directory. Empty: the system temp directory.
    worktree_root: str = ""
    #: Which directory of the volume is mounted there; empty for the whole volume. A run
    #: Job sees only its own area, and its sandbox pods mount from the whole claim (#241).
    worktree_subpath: str = ""
    #: Mount the run's checkout read-only: set by a report run, never from env (#649).
    read_only_workspace: bool = False
    cpus: float = 2.0
    memory_mb: int = 4096
    pids_limit: int = 512
    tmpfs_mb: int = 1024
    network: SandboxNetwork = SandboxNetwork.NONE
    egress_network: str = "scf_sandbox_egress"
    #: The allow-listing forward proxy on ``egress_network`` (compose: ``sandbox-proxy``).
    egress_proxy: str = "http://sandbox-proxy:3128"
    egress_allowlist: tuple[str, ...] = DEFAULT_EGRESS_ALLOWLIST
    exec_timeout_seconds: int = 1800
    output_cap_bytes: int = 262144
    run_uid: int = 10001
    run_gid: int = 10001
    reap_interval_seconds: int = 300
    max_ttl_seconds: int = 21600
    # --- F34 kernel-boundary runtimes ---
    gvisor_runtime: str = "runsc"
    gvisor_platform: str = "systrap"  # systrap | kvm | ptrace
    microvm_runtime: str = "kata-fc"
    microvm_vcpus: int | None = None  # None => derive from limits.cpus
    microvm_memory_mb: int | None = None  # None => derive from limits.memory_mb
    require_kvm: bool = True
    jailer_root: str = "/var/lib/scf/jailer"
    # --- Kubernetes pod backend (#233); ``worktree_volume`` names the PVC there ---
    # A default left unset falls back to its name in LEGACY_K8S_NAMES while only that exists.
    k8s_namespace: str = "scf-sandbox"
    k8s_gvisor_runtime_class: str = "scf-gvisor"
    k8s_microvm_runtime_class: str = "scf-kata-fc"
    k8s_pod_start_timeout_seconds: int = 120
    # host:port any pod without a network policy can reach; empty: the API server's.
    k8s_policy_check_address: str = ""

    def resolved_allowed_images(self) -> tuple[str, ...]:
        """The allowlist, defaulting to the curated toolchain images."""
        if self.allowed_images:
            return self.allowed_images
        return (
            self.image_python,
            self.image_node,
            self.image_go,
            self.image_rust,
            self.image_dotnet,
            self.image_polyglot,
        )

    def image_for(self, language: str | None) -> str:
        """The default sandbox image for ``language``, a language name or ``polyglot``
        (python fallback)."""
        lang = (language or "python").strip().lower()
        toolchain = "polyglot" if lang == "polyglot" else sandbox_toolchain([lang])
        return {
            "node": self.image_node,
            "go": self.image_go,
            "rust": self.image_rust,
            "dotnet": self.image_dotnet,
            "polyglot": self.image_polyglot,
        }.get(toolchain, self.image_python)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SandboxSettings:
        """Build settings from ``SCF_SANDBOX_*`` env (defaults when unset).

        Raises :class:`SandboxTierNotAllowed` for ``worktree`` outside development.
        """
        e = scf_env.environ(env)
        defaults = cls()
        settings = cls(
            kind=SandboxKind(e.get("SCF_SANDBOX_KIND", defaults.kind.value)),
            # pydantic refuses any other value, so the worker refuses to start.
            backend=cast(SandboxBackend, e.get("SCF_SANDBOX_BACKEND") or defaults.backend),
            docker_host=e.get("SCF_SANDBOX_DOCKER_HOST", defaults.docker_host),
            image_python=e.get("SCF_SANDBOX_IMAGE_PYTHON", defaults.image_python),
            image_node=e.get("SCF_SANDBOX_IMAGE_NODE", defaults.image_node),
            image_go=e.get("SCF_SANDBOX_IMAGE_GO", defaults.image_go),
            image_rust=e.get("SCF_SANDBOX_IMAGE_RUST", defaults.image_rust),
            image_dotnet=e.get("SCF_SANDBOX_IMAGE_DOTNET", defaults.image_dotnet),
            image_polyglot=e.get("SCF_SANDBOX_IMAGE_POLYGLOT", defaults.image_polyglot),
            allowed_images=tuple(_split_csv(e.get("SCF_SANDBOX_ALLOWED_IMAGES"))),
            worktree_volume=e.get("SCF_SANDBOX_WORKTREE_VOLUME", defaults.worktree_volume),
            worktree_root=e.get("SCF_SANDBOX_WORKTREE_ROOT", defaults.worktree_root),
            worktree_subpath=e.get("SCF_SANDBOX_WORKTREE_SUBPATH", defaults.worktree_subpath),
            cpus=float(e.get("SCF_SANDBOX_CPUS", defaults.cpus)),
            memory_mb=int(e.get("SCF_SANDBOX_MEMORY_MB", defaults.memory_mb)),
            pids_limit=int(e.get("SCF_SANDBOX_PIDS_LIMIT", defaults.pids_limit)),
            tmpfs_mb=int(e.get("SCF_SANDBOX_TMPFS_MB", defaults.tmpfs_mb)),
            network=SandboxNetwork(e.get("SCF_SANDBOX_NETWORK", defaults.network.value)),
            egress_network=e.get("SCF_SANDBOX_EGRESS_NETWORK", defaults.egress_network),
            egress_proxy=e.get("SCF_SANDBOX_EGRESS_PROXY", defaults.egress_proxy),
            egress_allowlist=tuple(
                _split_csv(e.get("SCF_SANDBOX_EGRESS_ALLOWLIST")) or DEFAULT_EGRESS_ALLOWLIST
            ),
            exec_timeout_seconds=int(
                e.get("SCF_SANDBOX_EXEC_TIMEOUT_SECONDS", defaults.exec_timeout_seconds)
            ),
            output_cap_bytes=int(e.get("SCF_SANDBOX_OUTPUT_CAP_BYTES", defaults.output_cap_bytes)),
            run_uid=int(e.get("SCF_SANDBOX_RUN_UID", defaults.run_uid)),
            run_gid=int(e.get("SCF_SANDBOX_RUN_GID", defaults.run_gid)),
            reap_interval_seconds=int(
                e.get("SCF_SANDBOX_REAP_INTERVAL_SECONDS", defaults.reap_interval_seconds)
            ),
            max_ttl_seconds=int(e.get("SCF_SANDBOX_MAX_TTL_SECONDS", defaults.max_ttl_seconds)),
            gvisor_runtime=e.get("SCF_SANDBOX_GVISOR_RUNTIME", defaults.gvisor_runtime),
            gvisor_platform=e.get("SCF_SANDBOX_GVISOR_PLATFORM", defaults.gvisor_platform),
            microvm_runtime=e.get("SCF_SANDBOX_MICROVM_RUNTIME", defaults.microvm_runtime),
            microvm_vcpus=(
                int(v) if (v := e.get("SCF_SANDBOX_MICROVM_VCPUS")) else defaults.microvm_vcpus
            ),
            microvm_memory_mb=(
                int(v)
                if (v := e.get("SCF_SANDBOX_MICROVM_MEMORY_MB"))
                else defaults.microvm_memory_mb
            ),
            require_kvm=_env_bool(e.get("SCF_SANDBOX_REQUIRE_KVM"), defaults.require_kvm),
            jailer_root=e.get("SCF_SANDBOX_JAILER_ROOT", defaults.jailer_root),
            k8s_namespace=e.get("SCF_SANDBOX_K8S_NAMESPACE", defaults.k8s_namespace),
            k8s_gvisor_runtime_class=e.get(
                "SCF_SANDBOX_K8S_GVISOR_RUNTIME_CLASS", defaults.k8s_gvisor_runtime_class
            ),
            k8s_microvm_runtime_class=e.get(
                "SCF_SANDBOX_K8S_MICROVM_RUNTIME_CLASS", defaults.k8s_microvm_runtime_class
            ),
            k8s_pod_start_timeout_seconds=int(
                e.get(
                    "SCF_SANDBOX_K8S_POD_START_TIMEOUT_SECONDS",
                    defaults.k8s_pod_start_timeout_seconds,
                )
            ),
            k8s_policy_check_address=e.get(
                "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS", defaults.k8s_policy_check_address
            ),
        )
        check_tier_allowed(settings.kind, e)
        return settings

    def to_limits(self) -> dict[str, float | int]:
        """Resource-limit snapshot for ``SandboxResourceLimits``/audit."""
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "pids_limit": self.pids_limit,
            "tmpfs_mb": self.tmpfs_mb,
        }


__all__ = [
    "DEV_ENVIRONMENTS",
    "SandboxBackend",
    "SandboxSettings",
    "check_tier_allowed",
    "sandbox_toolchain",
]
