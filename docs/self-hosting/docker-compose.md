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

## Hardening applied

The production file follows the spec's "Production Docker Compose Requirements":

- **Pinned images** — every image uses an explicit version tag.
- **Healthchecks** on every long-running service.
- **Autoheal sidecar** restarts any container labelled `autoheal=true` that goes
  unhealthy.
- **Resource limits** — CPU and memory limits on every container.
- **Named volumes** for all stateful data (`db-data`, `redis-data`,
  `caddy-data`, `caddy-config`) — never bind mounts.
- **Segmented networks** — eight networks: `edge`, `backend`, `data`, `mcp`,
  `sandbox_ctl`, `file_reader`, `sandbox_egress`, and `observability`. `data`,
  `sandbox_ctl`, `file_reader`, `sandbox_egress`, and `observability` are marked `internal` (no route to the
  public internet): `data` isolates the database from the edge; `sandbox_ctl`
  is `worker`'s private route to `docker-proxy`, and `file_reader` is how
  `api` and `worker` reach the service of that name; `sandbox_egress` is the only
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
subpath mounts); an older engine fails at preflight. Git metadata is not
available inside the sandbox: the checkout's `.git` points at the mirror, which
is not mounted, so a declared command that runs git fails.

The worker image creates `/srv/scf/worktrees` owned by the worker user, and
Docker copies that ownership into the volume when it is first created. A
`scf_repos` volume created by an older release can be owned by root; give it
to the worker once:

```bash
docker compose -f deploy/docker-compose.yml run --rm --user root --entrypoint chown worker 1000:1000 /srv/scf/worktrees
```

## Known follow-ups

- **Image digests:** images are pinned to version tags, not immutable
  `@sha256` digests. Resolving digests needs registry network access; pin by
  digest before a production rollout.
- **Building images:** `docker compose -f deploy/docker-compose.yml build`
  builds the four application images from the `deploy/docker/` Dockerfiles. Run
  it on a host with network access to fetch base images.
