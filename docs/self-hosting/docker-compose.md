# Docker Compose deployment

Swarm Code Factory ships three Compose files: a hardened single-node production stack, a
lighter local-development stack, and a single-user profile that runs only the API, the
worker and their data stores ([single-user.md](single-user.md)). This guide explains the
production topology, the hardening applied, and how to operate it. To get running quickly
first, see [quickstart.md](quickstart.md).

## Files

| File | Purpose |
|---|---|
| [../../deploy/docker-compose.yml](../../deploy/docker-compose.yml) | Production single-node stack |
| [../../deploy/docker-compose.dev.yml](../../deploy/docker-compose.dev.yml) | Local development stack (`make dev`) |
| [../../deploy/docker-compose.single-user.yml](../../deploy/docker-compose.single-user.yml) | Single-user profile: API, worker, Postgres and Redis only. See [single-user.md](single-user.md) |
| [../../deploy/caddy/Caddyfile](../../deploy/caddy/Caddyfile) | Edge reverse proxy + automatic HTTPS |

## Services

| Service | Image | Role |
|---|---|---|
| `db` | `pgvector/pgvector:pg16` | Postgres with the pgvector extension |
| `redis` | `redis:7.4-alpine` | Queue, cache, and session store |
| `minio` | `cgr.dev/chainguard/minio` | S3-compatible object storage for artifacts. MinIO's own images on Docker Hub and quay.io are no longer anonymously pullable, so this is Chainguard's public MinIO build (the `-dev` variant, which has the `sh`, `wget` and `mc` that the healthcheck and backup script use). It runs as root, as the previous image did, so existing `minio-data` volumes keep working |
| `api` | built from `deploy/docker/api.Dockerfile` | FastAPI application |
| `worker` | built from `deploy/docker/worker.Dockerfile` | Celery worker (indexer, syncer, agent runner) and the stack's one beat scheduler (`-B`, see [Periodic jobs](#periodic-jobs-celery-beat)) |
| `mcp-gateway` | built from `deploy/docker/mcp-gateway.Dockerfile` | MCP client manager |
| `web` | built from `deploy/docker/web.Dockerfile` | Next.js frontend |
| `caddy` | `caddy:2.8-alpine` | TLS termination and reverse proxy |
| `autoheal` | `willfarrell/autoheal` | Restarts containers that fail their healthcheck |
| `docker-proxy` | `tecnativa/docker-socket-proxy:0.3.0` | Read-only-socket, verb-restricted Docker API proxy — the only component near the raw Docker socket, used by `worker` to create/exec/inspect per-task sandbox containers |
| `sandbox-proxy` | `ubuntu/squid:6.6-24.04_edge` | Allow-listing forward proxy (squid) — the only egress route for sandboxed agent containers on the `network: egress` sandbox mode |

## Hardening applied

The production file follows the spec's "Production Docker Compose Requirements":

- **Pinned images** — every image uses an explicit version tag.
- **Healthchecks** on every long-running service.
- **Autoheal sidecar** restarts any container labelled `autoheal=true` that goes
  unhealthy.
- **Resource limits** — CPU and memory limits on every container.
- **Named volumes** for all stateful data (`db-data`, `redis-data`,
  `minio-data`, `caddy-data`, `caddy-config`) — never bind mounts.
- **Segmented networks** — seven networks: `edge`, `backend`, `data`, `mcp`,
  `sandbox_ctl`, `sandbox_egress`, and `observability`. `data`, `sandbox_ctl`,
  `sandbox_egress`, and `observability` are marked `internal` (no route to the
  public internet): `data` isolates the database from the edge; `sandbox_ctl`
  is `worker`'s private route to `docker-proxy`; `sandbox_egress` is the only
  route out for sandboxed agent containers, bridged by `sandbox-proxy`.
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

  `minio-data`, `forge-specs`, `forge_repos`, `caddy-data`, `caddy-config`) —
  never bind mounts. `forge-specs` is the spec engine's document store, mounted
  into `api`, `worker` and `mcp-gateway` so all three read the same specs;
  without it each container keeps its own copy on its writable layer and loses
  every spec on redeploy. It is a **separate store from Postgres** and must be
  in your backups — see [backup.md](backup.md).
- **Segmented networks** — `edge`, `backend`, `data`, `mcp`; the `data` network
  is marked `internal`, so the database is unreachable from the edge.
- **Non-root** app containers (`user: "1000:1000"`).
- **Log rotation** — `json-file` driver capped at `max-size: 100m`,
  `max-file: 5` per container.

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
| Expire pending approvals past their `expires_at` SLA | 60s | `FORGE_APPROVAL_EXPIRE_INTERVAL_SECONDS` |
| Reconcile runs launched to a non-inline executor | 60s | `FORGE_RUN_RECONCILE_INTERVAL_SECONDS` |
| Dispatch due scheduled (cron) automation rules | every minute | none |
| Reap orphaned sandbox containers | 300s | `FORGE_SANDBOX_REAP_INTERVAL_SECONDS` |
| Refresh stale sync-and-index MCP sources | 300s | `MCP_INDEX_POLL_SECONDS` |
| Purge expired role grants | 300s | `FORGE_AUTHZ_PURGE_INTERVAL_SECONDS` |
| Revoke expired platform API keys | 900s | `FORGE_AUTH_PURGE_KEYS_INTERVAL_SECONDS` |
| Evict expired SAML replay ids | 900s | `FORGE_SSO_REPLAY_CLEANUP_SECONDS` |
| Sample the MCP freshness-lag gauge | 60s | `FORGE_OBS_FRESHNESS_INTERVAL_SECONDS` |
| Sync marketplace registries, then refresh update flags | 60 min | `MARKETPLACE_SYNC_INTERVAL_MINUTES` |
| Refresh SAML IdP metadata | 6h | `FORGE_SSO_METADATA_REFRESH_SECONDS` |
| Re-verify every workspace's audit hash chain | 24h | `FORGE_AUDIT_VERIFY_INTERVAL_SECONDS` |
| Snapshot every active sprint's burndown | daily, 23:55 UTC | none |

**Run exactly one scheduler.** With none, these jobs never run: approvals never
expire and lost runs are never closed. With two or more, every job runs once
per scheduler. So do not scale the compose `worker` service
(`docker compose up --scale worker=N` starts N schedulers), and do not add
`-B` to a worker that has more than one replica. To run more workers, move
beat to a service of its own first, the way the Helm chart does.

## Configuration

All services read configuration from environment variables, sourced from `.env`
in the repo root. Compose substitutes them at `up` time. See
[../../.env.example](../../.env.example) for the full list and
[security.md](security.md) for which values must be treated as secrets.

## Run checkouts and repository mirrors

The `worker` mounts the `forge_repos` volume at `/srv/forge/worktrees`. Each run's
checkout is a directory of its own under `FORGE_SANDBOX_WORKTREE_ROOT`
(`/srv/forge/worktrees`), and repository mirrors are under `FORGE_REPO_MIRRORS_DIR`
(`/srv/forge/worktrees/mirrors`). A container sandbox mounts only its run's
directory of that volume, which needs Docker Engine 26.1 or newer (volume
subpath mounts); an older engine fails at preflight. Git metadata is not
available inside the sandbox: the checkout's `.git` points at the mirror, which
is not mounted, so a declared command that runs git fails.

The worker image creates `/srv/forge/worktrees` owned by the worker user, and
Docker copies that ownership into the volume when it is first created. A
`forge_repos` volume created by an older release can be owned by root; give it
to the worker once:

```bash
docker compose -f deploy/docker-compose.yml run --rm --user root --entrypoint chown worker 1000:1000 /srv/forge/worktrees
```

## Known follow-ups

- **Image digests:** images are pinned to version tags, not immutable
  `@sha256` digests. Resolving digests needs registry network access; pin by
  digest before a production rollout.
- **Building images:** `docker compose -f deploy/docker-compose.yml build`
  builds the four application images from the `deploy/docker/` Dockerfiles. Run
  it on a host with network access to fetch base images.
