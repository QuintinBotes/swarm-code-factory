"""Start many sandbox pods and try the network at once, piped into the worker pod by the kind test.

Usage: python - IMAGE COUNT. It uses the worker's own settings and service account. Prints when
each sandbox last reached the network, in milliseconds after its first try, or -1. For comparison
it prints the same for pods whose provider does not wait for the network policy: once for their
first command, and once for a process that starts with the container.
"""

import asyncio
import json
import shlex
import sys
import uuid
from pathlib import Path

from scf_agent.sandbox import SandboxSettings, SandboxStartupError, build_sandbox_provider
from scf_agent.sandbox import kubernetes as backend
from scf_contracts import SandboxKind, SandboxNetwork, SandboxResourceLimits, SandboxSpec

IMAGE, COUNT = sys.argv[1], int(sys.argv[2])
#: In bash: under a pod's CPU limit Python starts too slowly to see a short gap.
TRY = """
start=${EPOCHREALTIME/[.,]/} last=-1
while now=${EPOCHREALTIME/[.,]/}; (( now - start < 1500000 )); do
  if timeout 0.3 bash -c '</dev/tcp/1.1.1.1/443' 2>/dev/null; then
    now=${EPOCHREALTIME/[.,]/}; last=$(( (now - start) / 1000 ))
  fi
done
echo $last
"""

settings = SandboxSettings.from_env()
root = Path("/srv/scf/worktrees")
build_pod_body = backend.build_pod_body


async def _no_wait(*_: object) -> None:
    return None


def _body_that_tries(*args: object, **kwargs: object) -> dict:
    body = build_pod_body(*args, **kwargs)
    [container] = body["spec"]["containers"]
    script = f"({TRY}) > /tmp/tried.part; mv /tmp/tried.part /tmp/tried; exec sleep infinity"
    container["command"] = ["tini", "--", "bash", "-c", script]
    return body


async def _sandbox(command: str, wait: bool, number: int, slots: asyncio.Semaphore) -> int | str:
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
        limits=SandboxResourceLimits(cpus=0.2, memory_mb=128, pids_limit=64, tmpfs_mb=16),
    )
    async with slots:
        try:
            session = await provider.create(spec)
        except SandboxStartupError as exc:
            return str(exc)
        try:
            out = await session.run(
                f"bash -c {shlex.quote(command)}", cwd="/workspace", timeout_s=30
            )
            return int(out.stdout)
        finally:
            await session.teardown()


async def _all(command: str, wait: bool) -> list[int | str]:
    slots = asyncio.Semaphore(2)
    return await asyncio.gather(*(_sandbox(command, wait, n, slots) for n in range(COUNT)))


found = {
    "results": asyncio.run(_all(TRY, wait=True)),
    "first command": asyncio.run(_all(TRY, wait=False)),
}
backend.build_pod_body = _body_that_tries
read = "until [ -e /tmp/tried ]; do sleep 0.1; done; cat /tmp/tried"
found["container start"] = asyncio.run(_all(read, wait=False))
print(json.dumps(found))
