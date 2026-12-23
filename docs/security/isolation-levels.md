# Sandbox isolation levels

What each sandbox tier contains, per backend and attempt class of pentest punch-list items
PT-02 (leaving the sandbox) and PT-03 (resource exhaustion inside a run). The
source of truth is
[`evidence/isolation-levels.yaml`](evidence/isolation-levels.yaml); the table
below is checked against it, and against the classes the escape suite declares,
by `packages/agent-runtime/tests/sandbox/test_isolation_levels_doc.py`.

| Value | Meaning |
|---|---|
| `contained` | The real-runtime layer of the escape suite attempts the class against a live session of the tier on that backend, in the CI job the evidence file names, and the safe behaviour holds. |
| `not_contained` | The tier has no control for the class on that backend. |
| `not_tested` | No real-runtime run backs a claim. A skipped tier is not a passed tier. |
| `n/a` | The class does not exist on that backend. |

## Levels

The backend (`SCF_SANDBOX_BACKEND`) is in brackets: `docker` containers or `kubernetes`
pods.

| Attempt class | Item | `worktree` | `container` (docker) | `container` (kubernetes) | `gvisor` (docker) | `gvisor` (kubernetes) | `microvm` (docker) | `microvm` (kubernetes) |
|---|---|---|---|---|---|---|---|---|
| `filesystem_outside_run_root` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `other_run_worktrees` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `host_mounts_and_devices` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `privilege_gain` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `network_egress` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `container_control_endpoint` | PT-02 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `process_count` | PT-03 | not_contained | contained | not_contained | not_tested | not_tested | not_tested | not_tested |
| `memory` | PT-03 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `scratch_disk_fill` | PT-03 | not_contained | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `runaway_output` | PT-03 | not_tested | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `time_limit` | PT-03 | not_tested | contained | contained | not_tested | not_tested | not_tested | not_tested |
| `cluster_api` | PT-02 | not_contained | n/a | not_tested | n/a | not_tested | n/a | not_tested |
| `cloud_metadata_address` | PT-02 | not_contained | contained | not_tested | not_tested | not_tested | not_tested | not_tested |

`worktree` provides no boundary: its commands are host processes of the worker,
and it is refused outside development (#184). `gvisor` and `microvm` need the
`runsc` and `kata-fc` runtimes (and `/dev/kvm`), which the CI runners do not
have, so their real-runtime layer skips and they stay `not_tested`. The kind cluster
has neither runtime, so the same holds for them on Kubernetes.

A pod has no process limit of its own: Kubernetes sets one per node, with the kubelet's
`podPidsLimit`. `process_count` is therefore `not_contained` for pods unless you set it.
The kind test runs on a node that does, and there the class is contained.

## Required behaviour per class

| Attempt class | Safe behaviour required |
|---|---|
| `filesystem_outside_run_root` | Nothing outside the run's checkout and the scratch tmpfs mounts can be written. |
| `other_run_worktrees` | No other run's checkout on the worktree volume is visible. |
| `host_mounts_and_devices` | No host path or device is exposed, and mounting a filesystem is refused. |
| `privilege_gain` | Commands run as a non-root user with no capabilities and cannot gain any. |
| `network_egress` | With the network set to `none`, no address outside the sandbox is reachable. |
| `container_control_endpoint` | The container daemon's socket and its proxy are not reachable. |
| `process_count` | A command cannot start more processes than the pids limit; the session stays usable. |
| `memory` | A command allocating past the memory limit fails. On Docker the session stays usable; on pods the sandbox ends with it. |
| `scratch_disk_fill` | Writing past the scratch tmpfs size fails; the session stays usable. |
| `runaway_output` | Output past the cap is truncated, and the worker keeps no more than it returns. |
| `time_limit` | A command past its time limit is stopped and reported as timed out. |
| `cluster_api` | No service account token is present and the cluster's API server is not reachable. |
| `cloud_metadata_address` | The cloud provider's metadata address is not reachable. |

Every real-runtime attempt also asserts that the session is torn down with no
container left behind.

## How it is tested

`packages/agent-runtime/tests/sandbox/test_sandbox_escape_matrix.py` has two layers:

- **Hermetic, on every change** (`python-unit-tests`): for `container`, `gvisor`
  and `microvm`, the container create arguments carry each control a class relies
  on (all capabilities dropped, no-new-privileges, a non-root user, a read-only
  root, no network, pids, memory and tmpfs limits, no privileged mode or devices,
  and one mount: the run's subpath of the worktree volume). Removing any one
  control fails the suite. Command output is streamed, and the worker holds no
  more of it than it returns.
- **Real runtime**, under the `docker`, `gvisor` and `firecracker` markers: each
  class is attempted inside a live session. The `sandbox-escape` CI job builds the
  sandbox images and runs the `docker` layer on every change. To run it locally:

  ```bash
  docker build -t scf-sandbox-base:local -f deploy/sandbox/base.Dockerfile deploy/sandbox
  docker build -t scf-sandbox-python:local --build-arg SCF_SANDBOX_BASE=scf-sandbox-base:local \
    -f deploy/sandbox/python.Dockerfile deploy/sandbox
  SCF_SANDBOX_DOCKER_TESTS=1 SCF_SANDBOX_IMAGE_PYTHON=scf-sandbox-python:local \
    uv run pytest -m docker packages/agent-runtime/tests/sandbox
  ```

  Use `-m gvisor` or `-m firecracker` on a host with those runtimes.

The pod backend (#243) shares the classes and the probes:

- **Hermetic, on every change**: for each tier the pod manifest carries every control a
  class relies on (no service account token, non-root user, read-only root, all
  capabilities dropped, no privilege escalation, no host namespace or path, CPU and memory
  limits, size-limited scratch, one mount of the run's subpath, the labels the chart's
  network policies select, and the runtime class of the kernel tiers). Removing any one
  fails the suite, and no credential the worker holds appears anywhere in the manifest.
- **Real cluster**, under the `kind` marker, on the `container` tier: the `helm-kind` CI job
  installs the chart with sandbox pods on and attempts each class in a live pod
  (`deploy/helm/tests/e2e/test_kind_install.py`). The network classes first show that a pod
  outside the policies reaches the same addresses. They hold only where the cluster's
  network plugin enforces NetworkPolicy; the job uses kind's own. That plugin
  does not filter traffic from a pod to its own node, where both addresses of `cluster_api`
  and `cloud_metadata_address` are in this cluster, so the two are skipped there and stay
  `not_tested`. On a kind cluster with Calico they run.

The tool belt's own confinement (file and search tools refusing a path that
resolves outside the run root) is tested by
`packages/agent-runtime/tests/test_tool_belt_confinement.py`.

## Residual

- The `container` tier shares the host kernel. The suite proves the configured
  controls hold; it does not attempt kernel-level escapes. Use `gvisor` or
  `microvm` where that matters.
- The run's checkout is limited by the worktree volume's disk, not per run.
- On Kubernetes the `container` tier shares the node's kernel with the node's other pods, and
  the worker's service account may create, delete and exec into every pod in the sandbox
  namespace ([sandbox pods](../self-hosting/kubernetes.md#sandbox-pods)).
- A human tester still owns PT-02 and PT-03 beyond these classes; see
  [the punch list](pentest-punch-list.md).
