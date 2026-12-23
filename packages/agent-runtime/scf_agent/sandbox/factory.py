"""Sandbox provider factory (F19, extended by F34).

``build_sandbox_provider`` returns the provider matching the workspace minimum
isolation: the host-subprocess :class:`LocalSandboxProvider` for ``worktree``
(development only),
the :class:`ContainerSandboxProvider` for ``container``, and the F34
kernel-boundary providers for ``gvisor`` (:class:`GvisorSandboxProvider`,
``runsc``) and ``microvm`` (:class:`MicroVMSandboxProvider`, ``kata-fc``). The
container-backed providers point at ``DOCKER_HOST=tcp://docker-proxy:2375``
(never the raw socket).

When the workspace minimum is a kernel-boundary kind, the provider's
``preflight`` runs **at construction** so a missing runtime / missing KVM fails
at worker boot with :class:`SandboxRuntimeUnavailable` — not mid-run, and never
via a silent downgrade.

With ``backend="kubernetes"`` (#233) the container-backed kinds are served by the
:class:`KubernetesSandboxProvider` instead: one pod per session, with ``gvisor``
and ``microvm`` mapped to configured RuntimeClasses. ``worktree`` ignores the backend.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scf_agent.sandbox.base import ArtifactStore
from scf_agent.sandbox.container import ContainerSandboxProvider
from scf_agent.sandbox.gvisor import GvisorSandboxProvider
from scf_agent.sandbox.kubernetes import KubernetesSandboxProvider
from scf_agent.sandbox.local import LocalSandboxProvider
from scf_agent.sandbox.microvm import MicroVMSandboxProvider
from scf_agent.sandbox.settings import LEGACY_K8S_NAMES, SandboxSettings, check_tier_allowed
from scf_contracts import CONTAINER_BACKED_KINDS, SandboxKind

#: Kinds whose provider preflight runs at worker boot (fail fast, never mid-run).
KERNEL_BOUNDARY_KINDS = frozenset({SandboxKind.GVISOR, SandboxKind.MICROVM})


def build_sandbox_provider(
    settings: SandboxSettings,
    *,
    artifact_store: ArtifactStore | None = None,
    docker_client: Any = None,
    run_preflight: bool = True,
    kubernetes_clients: Mapping[str, Any] | None = None,
) -> LocalSandboxProvider | ContainerSandboxProvider | KubernetesSandboxProvider:
    """Construct the provider for the workspace minimum isolation kind.

    For ``gvisor``/``microvm`` the provider preflight runs immediately (unless
    ``run_preflight=False``), raising ``SandboxRuntimeUnavailable`` when the OCI
    runtime is unregistered or (microvm) ``/dev/kvm`` is absent. ``worktree``
    raises ``SandboxTierNotAllowed`` outside a development ``SCF_ENVIRONMENT``.
    ``kubernetes_clients`` injects ``core_api``/``node_api``/``pod_exec`` (tests).
    """
    if settings.backend == "kubernetes" and settings.kind in CONTAINER_BACKED_KINDS:
        runtime_classes = {
            SandboxKind.GVISOR: settings.k8s_gvisor_runtime_class,
            SandboxKind.MICROVM: settings.k8s_microvm_runtime_class,
        }
        pods = KubernetesSandboxProvider(
            kind=settings.kind,
            namespace=settings.k8s_namespace,
            runtime_classes=runtime_classes,
            legacy_namespace=LEGACY_K8S_NAMES.get(settings.k8s_namespace),
            legacy_runtime_classes={
                kind: LEGACY_K8S_NAMES[name]
                for kind, name in runtime_classes.items()
                if name in LEGACY_K8S_NAMES
            },
            artifact_store=artifact_store,
            output_cap_bytes=settings.output_cap_bytes,
            max_ttl_seconds=settings.max_ttl_seconds,
            pod_start_timeout_seconds=settings.k8s_pod_start_timeout_seconds,
            policy_check_address=settings.k8s_policy_check_address,
            **(kubernetes_clients or {}),
        )
        if run_preflight and settings.kind in KERNEL_BOUNDARY_KINDS:
            pods.preflight_check()
        return pods
    common: dict[str, Any] = {
        "docker_host": settings.docker_host,
        "client": docker_client,
        "egress_network": settings.egress_network,
        "egress_proxy": settings.egress_proxy,
        "artifact_store": artifact_store,
        "output_cap_bytes": settings.output_cap_bytes,
        "max_ttl_seconds": settings.max_ttl_seconds,
    }
    provider: LocalSandboxProvider | ContainerSandboxProvider
    if settings.kind is SandboxKind.GVISOR:
        provider = GvisorSandboxProvider(
            gvisor_runtime=settings.gvisor_runtime,
            gvisor_platform=settings.gvisor_platform,
            **common,
        )
    elif settings.kind is SandboxKind.MICROVM:
        provider = MicroVMSandboxProvider(
            microvm_runtime=settings.microvm_runtime,
            require_kvm=settings.require_kvm,
            jailer_root=settings.jailer_root,
            default_vcpus=settings.microvm_vcpus,
            default_memory_mb=settings.microvm_memory_mb,
            **common,
        )
    elif settings.kind is SandboxKind.CONTAINER:
        provider = ContainerSandboxProvider(**common)
    else:
        check_tier_allowed(settings.kind)  # host processes: development only (#184)
        return LocalSandboxProvider(
            artifact_store=artifact_store,
            output_cap_bytes=settings.output_cap_bytes,
        )
    if run_preflight and settings.kind in KERNEL_BOUNDARY_KINDS:
        provider.preflight_check()
    return provider


__all__ = ["KERNEL_BOUNDARY_KINDS", "build_sandbox_provider"]
