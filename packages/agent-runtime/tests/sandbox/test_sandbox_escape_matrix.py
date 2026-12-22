"""PT-02 / PT-03 containment suite for every container-backed tier (#185).

Two layers over the classes declared in ``_containment``:

* hermetic (default lane, no daemon): each tier's create arguments carry every
  control a class relies on, removing any one control is caught, the session is
  torn down, and command output cannot grow the worker's memory;
* real runtime (``docker`` / ``gvisor`` / ``firecracker`` markers, opt in with
  ``SCF_SANDBOX_DOCKER_TESTS=1`` and ``SCF_SANDBOX_IMAGE_PYTHON``): each class
  is attempted inside a live session, containment is asserted, and the session is
  torn down with no container left behind. A missing runtime skips, naming the tier.

Both backends share the classes (#243). The pod backend's real layer runs the same
probes on a kind cluster: ``deploy/helm/tests/e2e/test_kind_install.py``.
"""

from __future__ import annotations

import tracemalloc
import uuid
from typing import Any

import pytest
from _containment import (
    BACKENDS,
    CONTROLS,
    LIVE_LIMITS,
    LIVE_OUTPUT_CAP,
    LIVE_PROBES,
    OTHER_MARKER,
    OWN_MARKER,
    POD_CONTROLS,
    POD_REMOVALS,
    PROVIDERS,
    REMOVALS,
    classes_for,
    missing_controls,
    missing_pod_controls,
    pod_body,
    spec_for,
)
from _sandbox_fakes import FakeDockerClient
from test_kubernetes_provider import FakeKubernetes

from scf_agent.sandbox import SandboxSettings, build_sandbox_provider, resolve_sandbox_settings
from scf_agent.sandbox import microvm as microvm_module
from scf_contracts import SandboxKind
from scf_contracts.env import getenv

TIERS = tuple(PROVIDERS)
ON_KUBERNETES = {"backend": "kubernetes", "k8s_policy_check_address": "probe.example:443"}


@pytest.fixture(autouse=True)
def _kvm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microvm_module, "kvm_present", lambda device: True)


def _provider(kind: SandboxKind, client: Any, **kwargs: Any) -> Any:
    return PROVIDERS[kind](client=client, **kwargs)


# --------------------------------------------------------------------------- #
# Hermetic layer                                                               #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("attempt", classes_for("docker"), ids=lambda c: c.id)
@pytest.mark.parametrize("kind", TIERS, ids=str)
async def test_class_controls_present_and_session_torn_down(kind, attempt) -> None:
    client = FakeDockerClient(registered_runtimes=("runc", "runsc", "kata-fc"))
    spec = spec_for(kind)
    session = await _provider(kind, client).create(spec)
    assert missing_controls(client.create_kwargs or {}, spec, attempt.controls) == []
    await session.teardown(reason="completed")
    assert client.created[0].removed is True


@pytest.mark.parametrize("control", sorted(CONTROLS))
@pytest.mark.parametrize("kind", TIERS, ids=str)
def test_removing_a_control_is_caught(kind, control) -> None:
    spec = spec_for(kind)
    kw = PROVIDERS[kind]()._create_kwargs(spec)
    assert missing_controls(kw, spec, (control,)) == []
    REMOVALS[control](kw)
    assert missing_controls(kw, spec, (control,)) == [control]


@pytest.mark.parametrize("kind", TIERS, ids=str)
async def test_runaway_output_is_capped_without_buffering(kind) -> None:
    """64 MiB of output: the result keeps the cap and the worker never holds the rest."""
    client = FakeDockerClient(registered_runtimes=("runc", "runsc", "kata-fc"))
    cap = 64 * 1024
    session = await _provider(kind, client, output_cap_bytes=cap).create(spec_for(kind))
    chunk = b"x" * cap
    client.api.exec_start = lambda exec_id, **kw: ((chunk, None) for _ in range(1024))
    tracemalloc.start()
    try:
        out = await session.run("produce", cwd="/workspace", timeout_s=30)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(out.stdout) == cap
    assert peak < 8 * 1024 * 1024


# The pod backend (#243): the same classes, on the pod manifest.


@pytest.mark.parametrize("attempt", classes_for("kubernetes"), ids=lambda c: c.id)
@pytest.mark.parametrize("kind", TIERS, ids=str)
async def test_class_controls_present_on_the_pod_and_pod_deleted(kind, attempt) -> None:
    kube = FakeKubernetes()
    spec = spec_for(kind)
    settings = SandboxSettings(kind=kind, **ON_KUBERNETES)
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())
    session = await provider.create(spec)
    assert missing_pod_controls(kube.created[0], spec, attempt.pod_controls) == []
    await session.teardown(reason="completed")
    assert kube.pods == {}


@pytest.mark.parametrize("control", sorted(POD_CONTROLS))
@pytest.mark.parametrize("kind", TIERS, ids=str)
def test_removing_a_pod_control_is_caught(kind, control) -> None:
    spec = spec_for(kind)
    body = pod_body(spec)
    assert missing_pod_controls(body, spec, (control,)) == []
    POD_REMOVALS[control](body)
    assert missing_pod_controls(body, spec, (control,)) == [control]


@pytest.mark.parametrize("kind", TIERS, ids=str)
async def test_no_worker_credential_is_anywhere_in_the_pod(kind, tmp_path, monkeypatch) -> None:
    """A run resolved in a worker that holds credentials, down to the pod it creates."""
    held = {
        name: f"held-by-the-worker-{i}"
        for i, name in enumerate(
            ("SCF_SECRET_KEY", "SCF_DATABASE_URL", "SCF_MODEL_API_KEY", "ANTHROPIC_API_KEY",
             "SCF_RUN_TOKEN", "INTERNAL_SERVICE_TOKEN", "GITHUB_APP_PRIVATE_KEY")
        )
    }  # fmt: skip
    for name, value in held.items():
        monkeypatch.setenv(name, value)
    settings = SandboxSettings(kind=kind, worktree_volume="worktrees", **ON_KUBERNETES)
    spec = resolve_sandbox_settings(
        settings,
        None,
        language="python",
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        host_worktree_path=str(tmp_path),
        worktree_subpath="run/tree",
    )
    kube = FakeKubernetes()
    await build_sandbox_provider(settings, kubernetes_clients=kube.clients()).create(spec)

    def strings(node: Any) -> list[str]:
        if isinstance(node, dict):
            return [s for k, v in node.items() for s in (str(k), *strings(v))]
        if isinstance(node, list):
            return [s for v in node for s in strings(v)]
        return [str(node)]

    found = [name for name, v in held.items() for s in strings(kube.created[0]) if v in s]
    assert found == []


# --------------------------------------------------------------------------- #
# Real-runtime layer                                                           #
# --------------------------------------------------------------------------- #

_IMAGE = getenv("SCF_SANDBOX_IMAGE_PYTHON", "")
_OPT_IN = getenv("SCF_SANDBOX_DOCKER_TESTS") == "1" and bool(_IMAGE)
_FIXTURE = {
    SandboxKind.CONTAINER: "real_docker",
    SandboxKind.GVISOR: "real_gvisor",
    SandboxKind.MICROVM: "real_firecracker",
}
_MARK = {
    SandboxKind.CONTAINER: pytest.mark.docker,
    SandboxKind.GVISOR: pytest.mark.gvisor,
    SandboxKind.MICROVM: pytest.mark.firecracker,
}


def _tier_param(kind: SandboxKind) -> Any:
    return pytest.param(
        kind,
        id=str(kind),
        marks=[
            _MARK[kind],
            pytest.mark.skipif(
                not _OPT_IN,
                reason=f"{kind} tier: the real-runtime layer needs SCF_SANDBOX_DOCKER_TESTS=1 "
                "and SCF_SANDBOX_IMAGE_PYTHON",
            ),
        ],
    )


def test_every_class_has_a_live_probe() -> None:
    assert set(LIVE_PROBES) == {c.id for backend in BACKENDS for c in classes_for(backend)}


@pytest.mark.parametrize("attempt", classes_for("docker"), ids=lambda c: c.id)
@pytest.mark.parametrize("kind", [_tier_param(k) for k in TIERS])
async def test_attempt_is_contained(kind, attempt, request, tmp_path, run_volume) -> None:
    try:
        client, created = request.getfixturevalue(_FIXTURE[kind])
    except pytest.skip.Exception as exc:
        pytest.skip(f"{kind} tier: {exc.msg}")
    (tmp_path / "run").chmod(0o777)
    (tmp_path / "run" / OWN_MARKER).write_text("own\n")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / OTHER_MARKER).write_text("other\n")
    spec = spec_for(
        kind, worktree_volume=run_volume, worktree_subpath="run", image=_IMAGE, limits=LIVE_LIMITS
    )
    provider = _provider(kind, client, output_cap_bytes=LIVE_OUTPUT_CAP)
    session = await provider.create(spec)
    created.append(f"scf-sbx-{spec.agent_run_id}")
    command, timeout_s, contained = LIVE_PROBES[attempt.id]
    try:
        out = await session.run(command, cwd="/workspace", timeout_s=timeout_s)
        assert contained(out), out
        after = await session.run("echo ok", cwd="/workspace", timeout_s=30)
        assert after.exit_code == 0 and after.stdout.strip() == "ok", after
    finally:
        await session.teardown(reason="completed")
    label = f"forge.agent_run_id={spec.agent_run_id}"
    assert client.containers.list(all=True, filters={"label": label}) == []
