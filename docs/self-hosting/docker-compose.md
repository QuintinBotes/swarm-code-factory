# Docker Compose deployment

Swarm Code Factory ships three Compose files: a hardened single-node production stack, a
lighter local-development stack, and a single-user profile that runs only the API, the
worker and their data stores, and cannot change a repository
([single-user.md](single-user.md)). This guide explains the
production topology, the hardening applied, and how to operate it. To get running quickly
first, see [quickstart.md](quickstart.md).

## Files

| File | Purpose |
|---|---|
| [../../deploy/docker-compose.yml](../../deploy/docker-compose.yml) | Production single-node stack |
| [../../deploy/docker-compose.dev.yml](../../deploy/docker-compose.dev.yml) | Local development stack (`make dev`) |
| [../../deploy/docker-compose.single-user.yml](../../deploy/docker-compose.single-user.yml) | Single-user profile: API, worker, Postgres and Redis, and the web app with `--profile web`. See [single-user.md](single-user.md) |
| [../../deploy/caddy/Caddyfile](../../deploy/caddy/Caddyfile) | Edge reverse proxy + automatic HTTPS |

## Services

| Service | Image | Role |
|---|---|---|
| `db` | `pgvector/pgvector:pg16` | Postgres with the pgvector extension |
| `redis` | `redis:7.4-alpine` | Queue, cache, and session store |
| `api` | built from `deploy/docker/api.Dockerfile` | FastAPI application |
| `worker` | built from `deploy/docker/worker.Dockerfile` | Celery worker (indexer, syncer, agent runner) and the stack's one beat scheduler (`-B`, see [Periodic jobs](#periodic-jobs-celery-beat)) |
| `file-reader` | the `worker` image | Opens PDF and Office files, apart from everything else ([PDF and Office files](knowledge-sync.md#pdf-and-office-files)). With `docker-compose.scans.yml` its image has Tesseract too, for [scans and pictures](knowledge-sync.md#scans-and-pictures), and with `docker-compose.recordings.yml` what [recordings](knowledge-sync.md#recordings) need |
| `mcp-gateway` | built from `deploy/docker/mcp-gateway.Dockerfile` | MCP client manager |
| `web` | built from `deploy/docker/web.Dockerfile` | Next.js frontend |
| `caddy` | `caddy:2.8-alpine` | TLS termination and reverse proxy |
| `autoheal` | `willfarrell/autoheal` | Restarts containers that fail their healthcheck |
| `docker-proxy` | `tecnativa/docker-socket-proxy:0.3.0` | Read-only-socket, verb-restricted Docker API proxy — the only component near the raw Docker socket, used by `worker` to create/exec/inspect per-task sandbox containers |
| `sandbox-proxy` | `ubuntu/squid:6.6-24.04_edge` | Allow-listing forward proxy (squid) — the only egress route for sandboxed agent containers on the `network: egress` sandbox mode and for a policy's dependency `setup` |
| `run-docker-proxy` | the worker image (`python -m scf_worker.run_unit_proxy`) | The run containers' Docker API endpoint: forwards to `docker-proxy` only the calls a run makes for its own sandbox containers (see [Per-run execution](#per-run-execution)) |

## Hardening applied

The production file follows the spec's "Production Docker Compose Requirements":

- **Pinned images** — every image uses an explicit version tag.
- **Healthchecks** on every long-running service.
- **Autoheal sidecar** restarts any container labelled `autoheal=true` that goes
  unhealthy.
- **Resource limits** — CPU and memory limits on every container.
- **Named volumes** for all stateful data (`db-data`, `redis-data`,
  `caddy-data`, `caddy-config`) — never bind mounts.
- **Segmented networks** — nine networks: `edge`, `backend`, `data`, `mcp`,
  `sandbox_ctl`, `file_reader`, `sandbox_egress`, `run_units` and `observability`. `data`,
  `sandbox_ctl`, `file_reader`, `sandbox_egress`, and `observability` are marked `internal` (no route to the
  public internet): `data` isolates the database from the edge; `sandbox_ctl`
  is `worker`'s private route to `docker-proxy`, and `file_reader` is how
  `api` and `worker` reach the service of that name; `sandbox_egress` is the only
  route out for sandboxed agent containers, bridged by `sandbox-proxy`.
  `run_units` holds only `api`, `run-docker-proxy` and the per-run containers
  (see [Per-run execution](#per-run-execution)).
  `observability` is only populated when the `observability` Compose profile
  is enabled (`otel-collector`, `prometheus`, `grafana`, `loki`, `tempo`,
  `alertmanager`); `temporal-ui` similarly only starts under the `temporal`
  profile.
- **Durable engine by default** (#377). `temporal-schema` creates or upgrades
  Temporal's schemas in the `db` Postgres, then `temporal` (server 1.32.2,
  pinned by digest) starts. `temporal-namespace` registers the `forge`
  namespace, and `temporal-worker` starts after it. `api` and `worker` default
  to `WORKFLOW_ENGINE_BACKEND=temporal`, so agent runs that change a repository
  work out of the box. Set `WORKFLOW_ENGINE_BACKEND=postgres_fsm` to go back to
  the in-database engine, which refuses those runs (#277). The schema and
  namespace steps are idempotent and run again on every `up`.
  The dev stack (`docker-compose.dev.yml`) runs no engine unless you set
  `COMPOSE_PROFILES=temporal` and `WORKFLOW_ENGINE_BACKEND=temporal` in
  `deploy/.env.dev`; its `temporal` service is Temporal's single-process dev
  server, as in the chart's evaluation engine (#638).

  `scf-specs`, `scf_repos`, `caddy-data`, `caddy-config`) —
  never bind mounts. `scf-specs` is the spec engine's document store, mounted
  into `api`, `worker`, `temporal-worker` (read-only: a governed run reads its
  task's spec) and `mcp-gateway` so all four read the same specs;
  without it each container keeps its own copy on its writable layer and loses
  every spec on redeploy. It is a **separate store from Postgres** and must be
  in your backups — see [backup.md](backup.md).
- **Segmented networks** — `edge`, `backend`, `data`, `mcp`; the `data` network
  is marked `internal`, so the database is unreachable from the edge.
- **Non-root** app containers (`user: "1000:1000"`).
- **Log rotation** — `json-file` driver capped at `max-size: 100m`,
  `max-file: 5` per container.

## Pull the released images

The stack pulls `ghcr.io/quintinbotes/swarm-code-factory/<image>:${SCF_VERSION}`
for the API, worker, web, MCP gateway and sandbox images (`linux/amd64` and
`linux/arm64`). Set the version in `.env`, then pull instead of building:

```bash
# in .env
SCF_VERSION=0.2.0

docker compose -f deploy/docker-compose.yml pull
docker compose -f deploy/docker-compose.yml up -d --remove-orphans
```

`docker compose build` still builds from source under the same names. To use a
mirror, set `SCF_IMAGE_REGISTRY` (for example `registry.internal/swarm-code-factory`)
and copy the images listed in the release's `images.txt`; verify signatures with
`cosign verify` as shown in [kubernetes.md](kubernetes.md#verify-signatures).

## Operating the stack

```bash
# Start (detached)
docker compose -f deploy/docker-compose.yml up -d --remove-orphans

# Status and health
docker compose -f deploy/docker-compose.yml ps

# Tail logs for one service
docker compose -f deploy/docker-compose.yml logs -f api

# Stop (containers removed, named volumes preserved)
docker compose -f deploy/docker-compose.yml down

# Validate the file without starting anything
docker compose -f deploy/docker-compose.yml config
```

## Periodic jobs (Celery beat)

The periodic jobs are defined in
[`apps/worker/scf_worker/beat.py`](../../apps/worker/scf_worker/beat.py) and
need a Celery beat scheduler to run. In every compose stack (this file,
`docker-compose.single-user.yml` and `docker-compose.dev.yml`) the one `worker`
container runs it, started with `celery ... worker -B`. The Helm chart runs it as
its own one-replica `beat` Deployment instead (see [kubernetes.md](kubernetes.md)).

| Job | Default cadence | Interval variable |
|---|---|---|
| Expire pending approvals past their `expires_at` SLA | 60s | `SCF_APPROVAL_EXPIRE_INTERVAL_SECONDS` |
| Reconcile runs launched to a non-inline executor | 60s | `SCF_RUN_RECONCILE_INTERVAL_SECONDS` |
| Dispatch due scheduled (cron) automation rules | every minute | none |
| Dispatch, once, an automation trigger left unprocessed for `SCF_AUTOMATION_SWEEP_AFTER_SECONDS` (default 300); delete processed triggers after 30 days | 300s | none |
| Reap orphaned sandbox containers | 300s | `SCF_SANDBOX_REAP_INTERVAL_SECONDS` |
| Read knowledge sources again when their [refresh time](knowledge-sync.md#refresh-times) has come | 300s | `MCP_INDEX_POLL_SECONDS` |
| Fail knowledge sync runs that reported no progress for `SCF_KNOWLEDGE_SYNC_STALE_SECONDS` (default 3600) | 300s | none |
| Post due daily Slack digests ([details](../integrations/slack-digest.md)) | 300s | `SCF_SLACK_DIGEST_INTERVAL_SECONDS` |
| Send due pages to Slack ([details](../integrations/slack-digest.md#pages)) | 60s | fixed |
| Purge expired role grants | 300s | `SCF_AUTHZ_PURGE_INTERVAL_SECONDS` |
| Re-enqueue tracker deliveries left unprocessed (older than `SCF_PM_REPROCESS_AFTER_SECONDS`, default 300; at most `SCF_PM_REPROCESS_BATCH`, default 100) | 300s | `SCF_PM_REPROCESS_INTERVAL_SECONDS` |
| Poll tracker boards for items changed since the last poll | 900s | `SCF_PM_POLL_INTERVAL_SECONDS` |
| Revoke expired platform API keys | 900s | `SCF_AUTH_PURGE_KEYS_INTERVAL_SECONDS` |
| Evict expired SAML replay ids | 900s | `SCF_SSO_REPLAY_CLEANUP_SECONDS` |
| Sample the MCP freshness-lag gauge | 60s | `SCF_OBS_FRESHNESS_INTERVAL_SECONDS` |
| Sync marketplace registries, then refresh update flags | 60 min | `MARKETPLACE_SYNC_INTERVAL_MINUTES` |
| Refresh SAML IdP metadata | 6h | `SCF_SSO_METADATA_REFRESH_SECONDS` |
| Re-verify every workspace's audit hash chain | 24h | `SCF_AUDIT_VERIFY_INTERVAL_SECONDS` |
| Snapshot every active sprint's burndown | daily, 23:55 UTC | none |

**Run exactly one scheduler.** With none, these jobs never run: approvals never
expire and lost runs are never closed. With two or more, every job runs once
per scheduler. So do not scale the compose `worker` service
(`docker compose up --scale worker=N` starts N schedulers), and do not add
`-B` to a worker that has more than one replica. To run more workers, move
beat to a service of its own first, the way the Helm chart does.

## Configuration

All services read configuration from environment variables. Compose substitutes
them at `up` time from `deploy/.env`: it reads `.env` from the compose file's
directory, so a `.env` in the repository root is not used by
`docker compose -f deploy/docker-compose.yml`. See
[../../.env.example](../../.env.example) for the full list and
[security.md](security.md) for which values must be treated as secrets.

`SCF_PUBLIC_URL` is required: Compose refuses every command on this file
without it (`up`, `build`, `config`, `exec`). It is the address at which a
browser reaches the API, including the path prefix the edge proxy serves the API
under. The API builds the SSO callback, the SAML and SCIM
addresses and the CLI sign-in link from it. It also uses it for the same-origin
check on cookie writes and to decide whether the session cookie is `Secure`.

- **Behind the bundled Caddy** (or the bundled nginx alternative), the API is
  served under `/api`, so set `SCF_PUBLIC_URL=https://<DOMAIN>/api`, with the
  same host as `DOMAIN`.
- **Behind another proxy**, set it to the external `https://` origin browsers
  use plus the path prefix under which that proxy forwards to the API. The
  proxy must strip that prefix, as Caddy does. For example,
  `https://scf.example.com/api` when it forwards `/api/*` to `api:8000` as `/*`.

## Run checkouts and repository mirrors

The `worker` mounts the `scf_repos` volume at `/srv/scf/worktrees`. Each run's
checkout is a directory of its own under `SCF_SANDBOX_WORKTREE_ROOT`
(`/srv/scf/worktrees`), and repository mirrors are under `SCF_REPO_MIRRORS_DIR`
(`/srv/scf/worktrees/mirrors`). A container sandbox mounts only its run's
directory of that volume, which needs Docker Engine 26.1 or newer (volume
subpath mounts); an older engine fails at preflight. The mirror is not mounted:
the checkout has a small repository of its own, with the commit under test and the
run's base branch, so a declared command can run git
([details](security.md#container-sandboxing-f19)).

The worker image creates `/srv/scf/worktrees` owned by the worker user, and
Docker copies that ownership into the volume when it is first created. A
`scf_repos` volume created by an older release can be owned by root; give it
to the worker once:

```bash
docker compose -f deploy/docker-compose.yml run --rm --user root --entrypoint chown worker 1000:1000 /srv/scf/worktrees
```

## Per-run execution

With `SCF_RUN_EXECUTOR=docker` (the default, owner decision of 2026-11-15) an
agent run's loop runs in a container of its own, started when the run is dispatched
and removed after the run is closed out. To run the loop inside the worker's own
container instead, set it explicitly in `.env`:

```bash
SCF_RUN_EXECUTOR=inline
```

**Which runs get a container.** Every agent run: `worker` launches those without a
workflow, and `temporal-worker` the agent step of a workflow (every run that changes
a repository), which waits for the container and leaves the pull request to the
workflow. The workflow's checks, reviews and clarifier run in `temporal-worker`,
their commands in sandbox containers as before. Two things differ from `inline`: a run
container cannot store a recording (`SCF_RECORD_RUNS`), and the packages its
policy's `setup` downloads are not kept for later runs. An automation line's
agent stations do not run in a container of their own: they need `inline`, and read
`not_configured` otherwise. A run over
[several repositories](../trust-layer.md#one-run-over-several-repositories-381) needs
`inline` too: with another executor it is refused at admission, with a message that names the
setting. A task for an external runner starts no container.

The development stack (`docker-compose.dev.yml`) and the single-user profile
(`docker-compose.single-user.yml`) are unchanged and run the loop inline.

**What a run container is.** It runs `python -m scf_worker.run_main RUN_ID
WORKSPACE_ID` from the worker image (`SCF_RUN_IMAGE`) as its non-root user
(uid 1000), with a read-only root filesystem and tmpfs scratch, every capability
dropped, `no-new-privileges`, and the limits below. It carries the labels
`scf.run_unit=true` and `scf.agent_run_id=<run>`, distinct from the
`scf.sandbox=true` label of sandbox containers, so neither reaper touches the
other's containers. It joins one network, `run_units` (`SCF_RUN_NETWORK`,
default `scf_run_units`), which reaches the `api` service, `run-docker-proxy` and
the internet (for the model provider). Change `SCF_RUN_NETWORK` only while no run is
open: `worker` cleans up leftover run containers only on the network it is set to, so
that it leaves those of another stack on the same daemon alone.

**What it mounts.** Two directories of the `scf_repos` volume, at the paths
`worker` sees them: its run's own area, `runs/<run>`, read-write, and the mirror
of its run's repository, `mirrors/<workspace>/<owner>/<name>`, read-only (a run
without a repository mounts no mirror). Before the container starts, `worker`
clears any area left from an earlier launch of the run and clones that one mirror
into it (`git clone --shared`, so the objects stay in the mirror), and the run
creates its branch and checkout there. When it finishes, the run writes the commits it added to its branch to one
`git bundle` file in its area (`SCF_RUN_BUNDLE`). At close-out, before delivery,
`worker` copies that file out (a plain file only, at most 1 GiB), verifies it
against its mirror and fetches the run's own branch from the copy, fast-forward
only. It never reads the repositories in the area. A run that added no commit gets
its branch at a commit the mirror already has. Close-out removes the area, also
when the container is already gone, and each reconciliation pass deletes areas
that belong to no open run (and no launch in progress) once they are older than
the close-out lease. A run container cannot write a mirror, read another
repository's mirror, or reach another run's area or another workspace's files,
and every git call a run makes disables repository hooks.

| Variable | Default | Bounds |
|---|---|---|
| `SCF_RUN_TIME_LIMIT` | `3600` | Seconds a run may take; past it plus `SCF_RUN_RECONCILE_GRACE_SECONDS`, the reconciler stops the container and escalates the run |
| `SCF_AGENT_RUN_TOKEN_BUDGET` | `200000` | Model tokens a run may use |
| `SCF_RUN_CPUS` | `2.0` | CPUs |
| `SCF_RUN_MEMORY_MB` | `2048` | Memory |
| `SCF_RUN_PIDS_LIMIT` | `512` | Processes |
| `SCF_RUN_TMPFS_MB` | `512` | Size of `/tmp` |

**What it holds.** Only the names on the run process allow-list
(`RUN_PROCESS_ALLOWED_ENV` in `apps/worker/scf_worker/run_main.py`): model
access, the sandbox settings and its run's own short-lived token, used against
`SCF_RUN_API_URL` (`http://api:8000`) to read the run's inputs and record its
events and handoff. It never holds the database credential, the master secret
key, the source-control application key or webhook secrets, and it cannot reach
`db`, `redis` or `docker-proxy`. Delivery and tracker write-back stay in
`worker`, after the run container exits.

**Its daemon endpoint.** A run creates its sandbox containers through
`run-docker-proxy`, never `docker-proxy`, which allows exec into any container,
`worker` included. `run-docker-proxy` binds each caller to its own run: it serves
a connection only when its source address is the `run_units` address of a running
run container, which it looks up through `docker-proxy`, and takes the run from
that container's `scf.agent_run_id` label. Run containers drop every
capability, so none can send from another's address; any other caller is
refused. For that run it allows only: creating a container named
`scf-sbx-<run>` that carries the sandbox label and the run, from an allowed
sandbox image, as a non-root user, with no network (a policy's `setup`, named
`scf-setup-<run>.<registry>`, joins `sandbox_egress`), a read-only root, every
capability dropped, no new privileges, resource limits and only directories of
the run's area of `scf_repos` mounted; and inspect, start, stop, kill, wait,
remove and non-root, unprivileged exec on sandbox containers labelled with the
run (an exec without a user runs as the container's, which must not be root). A
container or exec is named only by its full 64-hex ID, or the run's sandbox by
its exact name, never by an ID prefix. It reads each request body strictly: a key
repeated, or repeated with different case, is refused, every field must be one the
sandbox providers send, and what it forwards is the checked document serialised
again, never the bytes it received. Everything else gets `403`.

**What it does not isolate.**

- Environment values in a container create request, the run token and model
  keys included, are visible to anything that can inspect containers on the
  daemon (`worker`, and through `docker-proxy` anything on `sandbox_ctl`). Agent
  commands cannot: sandbox containers have no route to either proxy, and
  `run-docker-proxy` does not let a run inspect another run container.
- It shares the host kernel, as any container does.

If the daemon is unreachable or `SCF_RUN_IMAGE` is not on the host, the run is
recorded as failed with that reason; it never falls back to running inline. On
each reconciliation pass (`SCF_RUN_RECONCILE_INTERVAL_SECONDS`) the worker also
removes run containers that no open run records, such as one left behind by a
launch whose record was never stored.

## Known follow-ups

- **Image digests:** images are pinned to version tags, not immutable
  `@sha256` digests. Resolving digests needs registry network access; pin by
  digest before a production rollout.
- **Building images:** `docker compose -f deploy/docker-compose.yml build`
  builds the four application images from the `deploy/docker/` Dockerfiles. Run
  it on a host with network access to fetch base images.
