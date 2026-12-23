# Reliability primitives (graceful shutdown, rate limiting, idempotency)

HARD-11 adds three operator-facing reliability primitives to the API and worker.
All three are **default-on** with safe defaults, degrade cleanly when their
backing store is unavailable, and are configured through `SCF_`-prefixed env
vars. None require external credentials.

## Graceful shutdown / zero-downtime restart

On `SIGTERM` (a rolling restart, `docker compose up -d --force-recreate api`),
the API runs a FastAPI `lifespan` shutdown that:

1. flips readiness — `GET /health/ready` returns **503** immediately, so a load
   balancer / the compose healthcheck stops routing new traffic to the instance;
2. drains in-flight requests for up to `SCF_SHUTDOWN_DRAIN_SECONDS` (default
   `30`);
3. disposes the SQLAlchemy engine, closes the Redis pool, and flushes the OTel /
   audit exporters so no telemetry or audit row is lost.

`GET /health` (liveness) stays **200** the whole time the process is up — only
readiness flips. The compose file sets `stop_grace_period: 45s` on `api`
(> drain + slack) and points the healthcheck at `/health/ready`.

The **worker** shuts down warm: Celery traps `SIGTERM`, stops prefetching, and
finishes in-flight tasks before exiting (`stop_grace_period: 120s`,
`stop_signal: SIGTERM`). Paired with `task_acks_late` (below), a task interrupted
by SIGKILL after the grace period is **re-queued**, not lost.

| Endpoint | Meaning | While serving | While draining |
|---|---|---|---|
| `GET /health` | liveness | 200 | 200 |
| `GET /health/ready` | readiness | 200 | **503** |

Set `SCF_READINESS_REQUIRE_DEPS=true` (compose default in production) to make
`/health/ready` also fail when the DB ping fails; in dev/test it stays ready
without live backends.

## Rate limiting

Every non-health route is rate-limited per caller (token bucket keyed by the API
credential, falling back to client IP). Over budget → **429** with `Retry-After`
and the `X-RateLimit-Limit` / `X-RateLimit-Remaining` / `X-RateLimit-Reset`
headers (also emitted on allowed responses so a client can self-throttle).
`/health`, `/health/ready`, `/healthz`, `/readyz`, and `/` are never limited.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_RATELIMIT_ENABLED` | `true` | master switch (false = clean no-op) |
| `SCF_RATELIMIT_RPM` | `120` | steady per-caller refill (requests/min) |
| `SCF_RATELIMIT_BURST` | `60` | burst capacity |
| `SCF_RATELIMIT_OVERRIDES` | `{}` | JSON `{route: "N/window"}` per-route budgets |

Tighten the expensive hot paths with overrides, e.g.:

```bash
SCF_RATELIMIT_OVERRIDES='{"/knowledge/search":"30/minute","/knowledge/retrieve":"30/minute"}'
```

> The limiter is **per-process**: in a multi-replica deployment the effective
> limit scales with replica count. A shared Redis-backed limiter is future work
> (see [security.md](security.md)).

## Request idempotency

A client (or the web app on a flaky connection) can safely retry an unsafe
request by sending an `Idempotency-Key` header. The first request runs the
handler and its response is cached under the key (tenant-scoped by credential);
a retry with the **same key + same body** returns the cached response with
`Idempotency-Replayed: true` and does **not** re-run the side effect. A retry
with the **same key + different body** is a client bug → **422**. Server errors
(5xx) are never cached, so a genuine failure can be re-driven.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_IDEMPOTENCY_ENABLED` | `true` | master switch |
| `SCF_IDEMPOTENCY_TTL_SECONDS` | `86400` | replay window (24h) |

Idempotency applies to `POST`/`PUT`/`PATCH`/`DELETE` that carry the header; every
other request is untouched. The default store is in-process; a Redis-backed store
is used in production so replays survive across workers.

### Worker task idempotency

The core tasks (`run_agent_task`, `index_source_task`, `sync_source_task`) accept
an optional `idempotency_key` and use a Redis `SETNX` dedup guard so a
re-delivered Celery message returns a `{"deduplicated": true}` marker instead of
re-running. This is what makes `task_acks_late` safe: an interrupted task can be
re-queued and re-run without a double effect.

A running task renews its claim, so the claim lapses a minute after its worker
dies and the re-delivered message is no longer a duplicate. A re-delivered agent
run that had already started is failed with `worker_lost` rather than run again.
A retry after a transient error runs.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_WORKER_PREFETCH_MULTIPLIER` | `1` | bounded in-flight work (fair dispatch) |
| `SCF_WORKER_CONCURRENCY` | `2` | prefork processes per worker (compose; the chart's `worker.concurrency`); Celery's own default is one per host CPU |
| `SCF_WORKER_MAX_TASKS_PER_CHILD` | `200` | bounds worker memory growth |
| `SCF_TASK_SOFT_TIME_LIMIT` / `SCF_TASK_TIME_LIMIT` | `300` / `360` | runaway-task limits (s); a [knowledge sync](knowledge-sync.md#time-limit) has its own |
| `SCF_AGENT_RUN_SOFT_TIME_LIMIT` / `SCF_AGENT_RUN_TIME_LIMIT` | the task limits, or `3000` with the local-CLI provider / soft + `60` | an inline agent run's own limits (s), see below |
| `SCF_TASK_MAX_RETRIES` | `3` | transient-error retry budget (exp. backoff + jitter) |

### Failed tasks

A task that fails with no retry left is kept, whatever kind of task it is, and a
workspace admin finds it under **Settings, Failed tasks** (`GET /failed-tasks`)
with its arguments and error. Secrets are removed from both before they are
stored. The same task failing again with the same arguments counts on the same
entry, and each kind of task pages a person once a day
([`task_failed`](../integrations/slack-digest.md#pages)). If the database cannot
be reached, the entry waits in the queue for up to a day.

An admin retries or discards an entry, once, and both are in the audit log. A task
may have done part of its work before it failed, and a retry does that part again,
so the admin must confirm it (`{"acknowledge_repeat": true}`). Not every task can
be retried: an agent run (start a new run), a knowledge sync or deletion (start
it again), and a task whose arguments held a secret or were larger than 64 KiB.

A task that belongs to no workspace, such as a periodic sweep, is shown only when
the deployment has a single workspace; otherwise it is in the worker's log and in
the `failed_task` table. Tasks a request waits for are not kept: the caller gets
the error.

### Agent run time limit

An inline agent run (`forge.agent.run`) makes many model calls, so it has its own
limits instead of the task limits above. Unset, its soft limit is
`SCF_TASK_SOFT_TIME_LIMIT`, or 3000 s when the worker's provider is the local
CLI (one CLI call takes about a minute, so 300 s fits only a handful). The hard
limit defaults to a minute past the soft limit, which leaves the run time to
record its escalation.

A model call in a worker task times out before the task does, so a call that hangs is
reported as a model timeout. `SCF_MODEL_TIMEOUT_S` is per attempt and a timeout is
retried, so an attempt gets at most 90% of the task's soft limit, divided by
`SCF_MODEL_MAX_RETRIES` + 1: 90 s with the defaults. A local CLI call is not retried and
gets the full 90%. The timeout counts silence, not the length of an answer that is
streaming. A model that needs longer before its first word, such as a large one on your
own hardware, needs a higher `SCF_AGENT_RUN_SOFT_TIME_LIMIT`. Runs of the Temporal
worker have no such limit and use the setting as it is.

A run stopped by the soft limit is escalated with an error that says how long it
had and which setting raises it, for example `soft_time_limit_exceeded: the run
had 3000 s; raise SCF_AGENT_RUN_SOFT_TIME_LIMIT to give it longer`. It keeps
the steps it made before the limit: they are stored on the run, and its step
events were recorded as they happened.

Tasks are acknowledged late, so Redis redelivers a task still running after the
broker's visibility timeout (3600 s by default). When it starts, the worker sets
the visibility timeout to at least five minutes past the longest hard limit of
any of its tasks, the knowledge sync and the agent run included, so a raised
limit raises it too. Keep the agent run limit below
`SCF_INLINE_RUN_STALE_SECONDS` (4 h), or the stale-run sweep fails a run that is
still going.

### Setup and check time limits

Installing a repository's dependencies and running its checks cold can take most of
an hour (#693). Each step has a limit the repository sets in its policy, inside a
limit of the deployment:

| Step | The policy's limit (default) | Inside |
|---|---|---|
| Dependency setup, before each sandbox | `setup.timeout_seconds` (1800) | the stage it runs in |
| One declared check, or one command of the agent's | `sandbox.exec_timeout_seconds` (1800) | the stage it runs in |
| The end-to-end check | `e2e.timeout_seconds` (1800), up to `sandbox.exec_timeout_seconds` | the check stage |
| The criterion proof: both setups and every test | `proof_timeout_seconds` (`SCF_CRITERION_PROOF_BUDGET_SECONDS`, 900) | the stage it runs in |

The stages:

- **The agent's run** (`forge.agent.run`): `SCF_AGENT_RUN_SOFT_TIME_LIMIT`, above. It
  holds the setup, the agent's work and, on the development path, the proof and the
  checks. Raise it to fit them all; the broker's visibility timeout follows it.
- **A governed run's agent** (`forge.run_agent`): two hours.
- **A governed run's checks** (`forge.run_checks`): `CHECKS_ACTIVITY_TIMEOUT`, 7200 s.
  It holds the checks, the proof, the review, the red-team pass and the held-out
  scenarios.

In a governed stage, a command still running a minute before the stage's limit is
stopped and recorded as timed out, so the run says what ran out of time instead of
starting the stage again.

## Run executor

`SCF_RUN_EXECUTOR` chooses where an agent run's loop runs: `inline` (inside the
worker's Celery task, under the soft time limit above), `docker` (one container
per run) or `kubernetes` (one Job per run). Unset means `inline`. A run whose unit
cannot be launched fails with an error that names the executor and the reason. The
worker never runs the loop itself in place of a failed executor.

An automation line's agent stations need `inline`: they share one worktree in the
worker, which a unit does not see. With another executor the station is refused
before its agent starts, and reads `not_configured`. A run over several repositories
needs `inline` as well, because a unit is given one repository; otherwise admission refuses it
with the gap `needs_inline_executor`, whose text names the setting.

The worker refuses to start when the value is unknown, when a non-inline executor
is combined with the `worktree` sandbox tier, when the executor and
`SCF_SANDBOX_BACKEND` name different platforms (an unset backend means
`docker`), when a non-inline executor has no `SCF_RUN_API_URL`, or when
`SCF_RUN_TIME_LIMIT` or `SCF_RUN_RECONCILE_GRACE_SECONDS` is not a usable
number of seconds.

With a non-inline executor, `scf.agent.run` prepares the run in the worker,
launches one unit for it, records the executor and unit under the run's
`output.executor`, and returns without waiting. A redelivered message launches
nothing. The unit is given only the environment a run process may hold, never
the database credential. Close-out (`agent.close_out_run`) reads the handoff the
unit recorded, delivers the change, records the terminal events and the outcome,
writes back to the tracker and removes the unit. Close-out is claimed under the
run's row lock, so it happens once however often it is triggered. For now the
reconciler below triggers it, on its first pass after the unit exits.

A close-out is done only when the run's outcome is recorded. If its worker is
killed part way, or the outcome cannot be written, the claim expires after the
hard task time limit (`SCF_TASK_TIME_LIMIT`) plus a minute and the reconciler
closes the run out again. A retry delivers to the pull request the first attempt
may already have opened. Terminal events the first attempt stored can appear
twice. A handoff or stored objective that cannot be read fails the run with
`run_record_unreadable`.

A reconciler (`agent.reconcile_launched_runs`, on beat) checks every launched run
that is not closed out. A handoff recorded by the time it takes the run's row
lock always wins over its own verdict:

- a unit that exited with a handoff is closed out from it;
- a unit that exited without a handoff, or is missing, leaves the run failed with
  the reason `executor_lost`, followed by the platform's reason when it gives one (a
  Job whose pod did not start within `SCF_SANDBOX_K8S_POD_START_TIMEOUT_SECONDS`, for
  example because its image cannot be pulled);
- a unit still running past `SCF_RUN_TIME_LIMIT` plus the grace period is
  stopped, and the run is recorded escalated (`wall_clock_limit_exceeded`);
- when the executor cannot be reached, nothing is decided until that same
  deadline. After it, the run is recorded escalated
  (`executor_unreachable: the unit may still exist`).

A unit reaches its run record through SCF's API, never the database. At launch
the worker issues a token that belongs to that run alone and puts it in the
unit's environment as `SCF_RUN_TOKEN`, next to `SCF_RUN_API_URL`, which the
worker passes on from its own environment. The run process
(`python -m scf_worker.run_main`) reads its objective, appends its events and
records its handoff with that token, and refuses to start when only one of the
two is set. A request that fails to connect, gets a server error or is
rate-limited (`429`, after waiting its `Retry-After`, at most 10 seconds) is
tried up to three times; an event keeps its idempotency key across the attempts,
so it is stored once. If the answer to a handoff is lost and the retry finds the
handoff already stored (`409`), it counts as recorded. Any other refusal is not
retried. When the handoff cannot be recorded, the process exits non-zero, naming
the HTTP status or the connection error. A handoff carries every step of the run,
so its request body may be up to `SCF_RUN_HANDOFF_MAX_BODY_BYTES` (16 MiB);
every other route keeps the 1 MiB request limit. The
token lives for the wall-clock limit plus the grace period, or
`SCF_RUN_TOKEN_TTL_SECONDS` if that is shorter. Close-out revokes it, whether
the run ends from its handoff or the reconciler ends it, and so does a failed
launch. The token is never logged, audited or stored on the run; only its hash
is kept until it is revoked.

Launch and close-out each write one audit event (`agent_run.launched`,
`agent_run.closed_out`) with the workspace, run, executor, unit and outcome, and
no environment value. Issuing the token writes `run_token.issued`. A failed audit
write does not fail the run.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_RUN_EXECUTOR` | `inline` | where the agent loop runs: `inline`, `docker` or `kubernetes` |
| `SCF_SANDBOX_BACKEND` | `docker` | the platform the executor must match |
| `SCF_RUN_TIME_LIMIT` | `3600` | a run's wall-clock limit (s), in the run process and the reconciler |
| `SCF_RUN_RECONCILE_INTERVAL_SECONDS` | `60` | how often the reconciler runs |
| `SCF_RUN_RECONCILE_GRACE_SECONDS` | `300` | how long past the wall-clock limit a unit may run before it is stopped |
| `SCF_RUN_API_URL` | unset | the address of SCF's API that a launched unit reaches its run record at; set it on the worker (required with a non-inline executor) |
| `SCF_RUN_HANDOFF_MAX_BODY_BYTES` | `16777216` | the largest handoff the API accepts (set on the API) |
| `SCF_RUN_TOKEN` | set per unit | the run's own token; the worker issues it at launch, never set it yourself |

### The kubernetes executor

The worker creates one Job per run, with no retries, a deadline of `SCF_RUN_TIME_LIMIT`
and deletion an hour after it ends. The Job's text holds no secret value: model
credentials are references to keys of the Secret `SCF_RUN_K8S_SECRET`, where a key has
the name of the environment variable, and the run's token is in a Secret that the worker
creates for that run. The Job owns that Secret, so it is deleted with the Job. The worker
needs permission to create Secrets in that one namespace and to do nothing else with
them.

The run pod mounts its run's own directory of the shared volume claim and, read-only, the
mirror of its repository. It starts its sandboxes as pods, with its own service account.
A setting without a default fails every run with an error that names it.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_RUN_IMAGE` | none | the worker image a run pod uses |
| `SCF_RUN_K8S_NAMESPACE` | none | the namespace of the Jobs and their Secrets |
| `SCF_RUN_K8S_SERVICE_ACCOUNT` | none | what a run pod runs as |
| `SCF_RUN_K8S_SECRET` | none | the Secret that holds the model credentials |
| `SCF_RUN_K8S_POLICY_CHECK_ADDRESS` | none; the chart names its web app | the `host:port` a run pod waits to lose [before the run starts](kubernetes.md#one-job-per-agent-run); empty for no wait |
| `SCF_SANDBOX_WORKTREE_VOLUME` | none on Kubernetes | the ReadWriteMany claim with checkouts and mirrors |
| `SCF_SANDBOX_WORKTREE_ROOT` | none | where the worker mounts that claim; the mirrors must be under it |
| `SCF_RUN_CPUS`, `SCF_RUN_MEMORY_MB`, `SCF_RUN_TMPFS_MB` | `2`, `2048`, `512` | a run pod's CPU, memory and `/tmp` |

## Related

- [performance.md](performance.md) — load/perf budgets and the multi-tenant soak.
- [upgrade.md](upgrade.md) — migration reversibility gates.
- [security.md](security.md) — rate limiting as a security control.
