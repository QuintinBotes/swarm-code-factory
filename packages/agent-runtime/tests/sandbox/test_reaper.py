"""AC12 — orphan reaping selection + provider/dispatch logic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from _sandbox_fakes import FakeContainer, FakeDockerClient

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    LocalSandboxProvider,
    reap_orphans,
    select_orphans,
)


def _container(
    run_id: str, *, status: str = "running", age_seconds: int = 0, prefix: str = "scf"
) -> FakeContainer:
    created = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    return FakeContainer(
        id=f"cid-{run_id}",
        attrs={
            "State": {"Status": status, "OOMKilled": False},
            "Created": created,
            "Config": {"Labels": {f"{prefix}.sandbox": "true", f"{prefix}.agent_run_id": run_id}},
        },
    )


def test_select_orphans_matrix() -> None:
    now = datetime.now(UTC)
    exited = _container("a", status="exited")
    leftover = _container("b", status="running", age_seconds=600)
    # A finished run's checks open a sandbox under the same run id, after its end.
    its_checks = _container("b", status="running", age_seconds=100)
    healthy = _container("c", status="running", age_seconds=10)
    expired = _container("d", status="running", age_seconds=100_000)

    selected = select_orphans(
        [exited, leftover, its_checks, healthy, expired],
        now=now,
        max_ttl_seconds=21600,
        ended_runs={"b": now - timedelta(seconds=120)},
    )
    assert exited in selected
    assert leftover in selected
    assert its_checks not in selected
    assert expired in selected
    assert healthy not in selected


async def test_container_provider_reaps_and_returns_count() -> None:
    client = FakeDockerClient()
    client.existing = [
        _container("a", status="exited"),
        _container("c", status="running", age_seconds=10),
    ]
    provider = ContainerSandboxProvider(client=client)
    removed = await provider.reap_orphans(ended_runs={})
    assert removed == 1
    assert client.existing[0].removed is True
    # The reap query is label-scoped: the current label, then the pre-rename one.
    assert [call["filters"] for call in client.list_calls] == [
        {"label": "scf.sandbox=true"},
        {"label": "forge.sandbox=true"},
    ]


async def test_containers_started_before_the_rename_are_still_reaped() -> None:
    """A sandbox labelled forge.* by a worker before the upgrade is found and reaped."""
    client = FakeDockerClient()
    old_exited = _container("old-a", status="exited", prefix="forge")
    old_terminal = _container("old-b", age_seconds=600, prefix="forge")
    old_live = _container("old-c", age_seconds=10, prefix="forge")
    new_exited = _container("new-a", status="exited")
    client.existing = [old_exited, old_terminal, old_live, new_exited]
    provider = ContainerSandboxProvider(client=client)
    removed = await provider.reap_orphans(ended_runs={"old-b": datetime.now(UTC)})
    assert removed == 3
    assert old_exited.removed and old_terminal.removed and new_exited.removed
    assert not old_live.removed


async def test_reap_orphans_dispatch_local_is_zero() -> None:
    assert await reap_orphans(LocalSandboxProvider()) == 0


async def test_reap_orphans_dispatch_container() -> None:
    client = FakeDockerClient()
    client.existing = [_container("a", status="exited")]
    provider = ContainerSandboxProvider(client=client)
    assert await reap_orphans(provider, ended_runs={"a": datetime.now(UTC)}) == 1
