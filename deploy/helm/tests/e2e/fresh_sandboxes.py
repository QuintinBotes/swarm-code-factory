"""Start many sandbox pods and try the network at once, piped into the worker pod by the kind test.

Usage: python - IMAGE COUNT. It uses the worker's own settings and service account. Prints how
many sandboxes reached the network, and, for comparison, how many of as many pods did when the
provider did not wait for their network policy, and for how long.
"""

import asyncio
import json
import shlex
import sys
import uuid
from pathlib import Path

from scf_agent.sandbox import SandboxSettings, SandboxStartupError, build_sandbox_provider
from scf_contracts import SandboxKind, SandboxNetwork, SandboxResourceLimits, SandboxSpec

IMAGE, COUNT = sys.argv[1], int(sys.argv[2])
#: Prints the milliseconds after which the address was last reached, or -1.
TRY = """
import socket, time
start, last = time.monotonic(), -1
while time.monotonic() - start < 1.5:
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=0.5).close()
        last = int((time.monotonic() - start) * 1000)
        time.sleep(0.01)
    except OSError:
        pass
print(last)
"""

settings = SandboxSettings.from_env()
root = Path("/srv/scf/worktrees")


async def _no_wait(*_: object) -> None:
    return None


async def _first_command(wait: bool, number: int, slots: asyncio.Semaphore) -> int | str:
    provider = build_sandbox_provider(settings)
    if not wait:
        provider._policy_in_effect = _no_wait
    tree = f"fresh-{uuid.uuid4().hex}"
    (root / tree).mkdir(mode=0o777)
    spec = SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=SandboxKind.CONTAINER,
        host_worktree_path=str(root / tree),
        worktree_volume=settings.worktree_volume,
        worktree_subpath=tree,
        image=IMAGE,
        network=list(SandboxNetwork)[number % 2],
        limits=SandboxResourceLimits(cpus=0.1, memory_mb=128, pids_limit=64, tmpfs_mb=16),
    )
    async with slots:
        try:
            session = await provider.create(spec)
        except SandboxStartupError as exc:
            return str(exc)
        try:
            out = await session.run(
                f"python3 -c {shlex.quote(TRY)}", cwd="/workspace", timeout_s=30
            )
            return int(out.stdout)
        finally:
            await session.teardown()


async def _all(wait: bool) -> list[int | str]:
    slots = asyncio.Semaphore(4)
    return await asyncio.gather(*(_first_command(wait, n, slots) for n in range(COUNT)))


results = asyncio.run(_all(wait=True))
unwaited = asyncio.run(_all(wait=False))
print(json.dumps({"results": results, "without_waiting": unwaited}))
