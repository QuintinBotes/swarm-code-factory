"""A run's sandbox reaches only that run's checkout, for every container-backed tier (#190)."""

from __future__ import annotations

import uuid

import pytest
from _containment import PROVIDERS
from _sandbox_fakes import FakeDockerClient

from scf_agent.sandbox import SandboxExecError, SandboxStartupError
from scf_agent.sandbox import microvm as microvm_module
from scf_agent.sandbox.selection import resolve_sandbox_settings
from scf_agent.sandbox.settings import SandboxSettings

TIERS = tuple(PROVIDERS)


@pytest.fixture(autouse=True)
def _kvm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microvm_module, "kvm_present", lambda device: True)


def _spec(kind, subpath: str = "runs/run-a/tree"):
    return resolve_sandbox_settings(
        SandboxSettings(kind=kind),
        None,
        language="python",
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        host_worktree_path=f"/srv/worktrees/{subpath}",
        worktree_subpath=subpath,
    )


@pytest.mark.parametrize("kind", TIERS, ids=str)
def test_the_run_spec_mounts_only_its_own_subpath(kind) -> None:
    spec = _spec(kind)
    kw = PROVIDERS[kind]()._create_kwargs(spec)
    assert [dict(m) for m in kw["mounts"]] == [
        {
            "Target": "/workspace",
            "Source": "forge_repos",
            "Type": "volume",
            "ReadOnly": False,
            "VolumeOptions": {"Subpath": "runs/run-a/tree"},
        }
    ]
    assert not kw.get("volumes") and not kw.get("volumes_from") and not kw.get("devices")


@pytest.mark.parametrize("subpath", ["", "/srv/worktrees/run-b", "../run-b", "runs/../run-b", "."])
@pytest.mark.parametrize("kind", TIERS, ids=str)
def test_a_subpath_naming_anything_else_is_refused(kind, subpath) -> None:
    with pytest.raises(SandboxStartupError):
        PROVIDERS[kind]()._create_kwargs(
            _spec(kind).model_copy(update={"worktree_subpath": subpath})
        )


@pytest.mark.parametrize("kind", TIERS, ids=str)
async def test_a_working_directory_outside_the_checkout_is_refused(kind) -> None:
    client = FakeDockerClient(registered_runtimes=("runc", "runsc", "kata-fc"))
    session = await PROVIDERS[kind](client=client).create(_spec(kind))
    client.exec_create_calls.clear()
    for cwd in ("/", "/tmp", "/workspace/../etc", "/workspace-other", "workspace"):
        with pytest.raises(SandboxExecError):
            await session.run("true", cwd=cwd, timeout_s=5)
    assert client.exec_create_calls == []
    await session.run("true", cwd="/workspace/src", timeout_s=5)
    assert client.exec_create_calls[0]["kwargs"]["workdir"] == "/workspace/src"
