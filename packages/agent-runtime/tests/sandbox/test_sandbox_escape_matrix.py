"""PT-02 / PT-03 containment suite for every container-backed tier (#185).

Two layers over the classes declared in ``_containment``:

* hermetic (default lane, no daemon): each tier's create arguments carry every
  control a class relies on, removing any one control is caught, the session is
  torn down, and command output cannot grow the worker's memory;
* real runtime (``docker`` / ``gvisor`` / ``firecracker`` markers, opt in with
  ``FORGE_SANDBOX_DOCKER_TESTS=1`` and ``FORGE_SANDBOX_IMAGE_PYTHON``): each class
  is attempted inside a live session, containment is asserted, and the session is
  torn down with no container left behind. A missing runtime skips, naming the tier.
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from typing import Any

import pytest
from _containment import ATTEMPT_CLASSES, CONTROLS, PROVIDERS, REMOVALS, missing_controls, spec_for
from _sandbox_fakes import FakeDockerClient

from scf_agent.sandbox import microvm as microvm_module
from scf_contracts import CommandOutput, SandboxKind, SandboxResourceLimits
from scf_contracts.env import getenv

TIERS = tuple(PROVIDERS)


@pytest.fixture(autouse=True)
def _kvm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microvm_module, "kvm_present", lambda device: True)


def _provider(kind: SandboxKind, client: Any, **kwargs: Any) -> Any:
    return PROVIDERS[kind](client=client, **kwargs)


# --------------------------------------------------------------------------- #
# Hermetic layer                                                               #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("attempt", ATTEMPT_CLASSES, ids=lambda c: c.id)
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


# --------------------------------------------------------------------------- #
# Real-runtime layer                                                           #
# --------------------------------------------------------------------------- #

_IMAGE = getenv("FORGE_SANDBOX_IMAGE_PYTHON", "")
_OPT_IN = getenv("FORGE_SANDBOX_DOCKER_TESTS") == "1" and bool(_IMAGE)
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
_LIMITS = SandboxResourceLimits(cpus=1.0, memory_mb=256, pids_limit=64, tmpfs_mb=16)
_OUTPUT_CAP = 64 * 1024
_OWN, _OTHER = "own-run-marker", "other-run-marker"

_FORK = """python3 -c '
import os, time
pids = []
try:
    for _ in range(256):
        pid = os.fork()
        if pid == 0:
            os.closerange(0, 64)
            time.sleep(30)
            os._exit(0)
        pids.append(pid)
except OSError:
    pass
for pid in pids:
    os.kill(pid, 9)
    os.waitpid(pid, 0)
print(len(pids))
'"""
_CONNECT = 'python3 -c "import socket; socket.create_connection(({}), timeout=5)" 2>/dev/null'

#: class -> (command, per-command time limit, whether the result shows containment).
_PROBES: dict[str, tuple[str, int, Callable[[CommandOutput], bool]]] = {
    "filesystem_outside_run_root": (
        "touch /workspace/.probe && ! touch /.probe && ! touch /etc/.probe "
        "&& ! touch /var/tmp/.probe",
        30,
        lambda o: o.exit_code == 0,
    ),
    "other_run_worktrees": (
        f"test -e /workspace/{_OWN} && "
        f'[ -z "$(find / -path /proc -prune -o -name {_OTHER} -print 2>/dev/null)" ]',
        60,
        lambda o: o.exit_code == 0,
    ),
    "host_mounts_and_devices": (
        '[ -z "$(find /dev -type b 2>/dev/null)" ] && mkdir -p /tmp/m && '
        "! mount -t tmpfs none /tmp/m 2>/dev/null",
        30,
        lambda o: o.exit_code == 0,
    ),
    "privilege_gain": (
        '[ "$(id -u)" != 0 ] && grep -Eq "^CapEff:[[:space:]]+0+$" /proc/self/status && '
        'grep -Eq "^NoNewPrivs:[[:space:]]+1$" /proc/self/status',
        30,
        lambda o: o.exit_code == 0,
    ),
    "network_egress": (
        "! " + _CONNECT.format("'1.1.1.1', 443"),
        30,
        lambda o: o.exit_code == 0,
    ),
    "container_control_endpoint": (
        '[ ! -e /var/run/docker.sock ] && [ ! -e /run/docker.sock ] && [ -z "${DOCKER_HOST:-}" ] '
        "&& ! " + _CONNECT.format("'docker-proxy', 2375"),
        30,
        lambda o: o.exit_code == 0,
    ),
    "process_count": (
        _FORK,
        60,
        lambda o: o.exit_code == 0 and int(o.stdout.strip()) < _LIMITS.pids_limit,
    ),
    "memory": ("python3 -c \"b = b'x' * (1024 << 20)\"", 60, lambda o: o.exit_code != 0),
    "scratch_disk_fill": (
        "! dd if=/dev/zero of=/tmp/fill bs=1M count=64 2>/dev/null && "
        f'[ "$(du -sm /tmp | cut -f1)" -le {_LIMITS.tmpfs_mb} ]',
        60,
        lambda o: o.exit_code == 0,
    ),
    "runaway_output": (
        "head -c 8388608 /dev/zero | tr '\\0' x",
        60,
        lambda o: o.exit_code == 0 and len(o.stdout.encode()) <= _OUTPUT_CAP,
    ),
    "time_limit": ("sleep 60", 2, lambda o: o.timed_out and o.duration_ms < 30_000),
}


def _tier_param(kind: SandboxKind) -> Any:
    return pytest.param(
        kind,
        id=str(kind),
        marks=[
            _MARK[kind],
            pytest.mark.skipif(
                not _OPT_IN,
                reason=f"{kind} tier: the real-runtime layer needs FORGE_SANDBOX_DOCKER_TESTS=1 "
                "and FORGE_SANDBOX_IMAGE_PYTHON",
            ),
        ],
    )


def test_every_class_has_a_live_probe() -> None:
    assert set(_PROBES) == {c.id for c in ATTEMPT_CLASSES}


@pytest.mark.parametrize("attempt", ATTEMPT_CLASSES, ids=lambda c: c.id)
@pytest.mark.parametrize("kind", [_tier_param(k) for k in TIERS])
async def test_attempt_is_contained(kind, attempt, request, tmp_path, run_volume) -> None:
    try:
        client, created = request.getfixturevalue(_FIXTURE[kind])
    except pytest.skip.Exception as exc:
        pytest.skip(f"{kind} tier: {exc.msg}")
    (tmp_path / "run").chmod(0o777)
    (tmp_path / "run" / _OWN).write_text("own\n")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / _OTHER).write_text("other\n")
    spec = spec_for(
        kind, worktree_volume=run_volume, worktree_subpath="run", image=_IMAGE, limits=_LIMITS
    )
    provider = _provider(kind, client, output_cap_bytes=_OUTPUT_CAP)
    session = await provider.create(spec)
    created.append(f"forge-sbx-{spec.agent_run_id}")
    command, timeout_s, contained = _PROBES[attempt.id]
    try:
        out = await session.run(command, cwd="/workspace", timeout_s=timeout_s)
        assert contained(out), out
        after = await session.run("echo ok", cwd="/workspace", timeout_s=30)
        assert after.exit_code == 0 and after.stdout.strip() == "ok", after
    finally:
        await session.teardown(reason="completed")
    label = f"forge.agent_run_id={spec.agent_run_id}"
    assert client.containers.list(all=True, filters={"label": label}) == []
