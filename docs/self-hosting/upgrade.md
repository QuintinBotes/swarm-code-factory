# Upgrades

Swarm Code Factory upgrades are pull-build-migrate-verify, with a documented rollback at
every step. The two things that make an upgrade safe are a **fresh backup taken
immediately before** and a **pinned version you can roll back to**.

## Before you start

1. Read the release notes for breaking changes and required manual steps.
2. Take a full backup and confirm it completed — see [backup.md](backup.md):

   ```bash
   deploy/scripts/backup.sh ./backups      # must end with OK, and exit 0
   ```

3. Record the version you are on so you can roll back to it:

   ```bash
   git rev-parse HEAD > ./backups/PREVIOUS_VERSION
   docker compose -f deploy/docker-compose.yml images > ./backups/PREVIOUS_IMAGES.txt
   ```

4. Announce a short maintenance window. Migrations may briefly lock tables.

## Pin the version you deploy

Application images are tagged from `SCF_VERSION` (see
[../../deploy/docker-compose.yml](../../deploy/docker-compose.yml)). Set it
explicitly in `.env` rather than relying on a floating default, so the version
running is the version you intend and rollback is a one-line change:

```bash
# in .env
SCF_VERSION=X.Y.Z           # the release you move to
```

Releases publish signed images to GHCR. Check the signature of the version you
are moving to before you pull it (see
[kubernetes.md](kubernetes.md#verify-signatures)); an air-gapped install mirrors the
images listed in the release's `images.txt` first. A Helm install upgrades with
`helm upgrade scf oci://ghcr.io/quintinbotes/charts/swarm-code-factory --version <x>`. A
release installed before the rename to scf also takes `-f values-pre-rename.yaml`
([the rename](rename-to-swarm-code-factory.md#helm)).

## Upgrade procedure

```bash
# 1. Fetch the new code / compose definitions
git fetch --tags
git checkout vX.Y.Z          # the release you move to

# 2. Pull the released images (SCF_VERSION in .env), or build from source
docker compose -f deploy/docker-compose.yml pull

# 3. Run database migrations FIRST, while the old app is still serving
docker compose -f deploy/docker-compose.yml run --rm api \
  alembic -c packages/db/alembic.ini upgrade head

# 4. Recreate services with the new images
docker compose -f deploy/docker-compose.yml up -d --remove-orphans

# 5. Confirm health (through the Caddy edge: the production stack publishes no API port)
docker compose -f deploy/docker-compose.yml ps
curl -fsS "https://$DOMAIN/api/health"
```

SCF migrations are written to be backward compatible (additive) so the running
old containers tolerate the new schema during the brief window in step 3-4. The
upgrade test below checks this: after step 3 it reads every seeded item back
through the old API before step 4 replaces it.
Avoid destructive column drops in the same release that deploys the code which
stops using them — split them across two releases.

On the Temporal engine, upgrade the Temporal workers before the API: a worker from
before automation lines (#179) would run a line's agent station as the task's own
agent, so no API that starts lines may run beside one.

Since #181 the release bundles the first line, `implementation_loop` (spec K §4.5),
read-only: `POST /workflow/runs` with `"definition": "implementation_loop"` starts it
on the Temporal engine, and a verified `workflow_template` package of that name, once
installed, takes its place. The worker binds the line's eight service bodies; a worker
from before #181 ends every such run at its first service station (`not_configured`),
so upgrade the workers first here too. Its agent stations run since #327, each with its
role's tools and its own token cap; on an older worker, or with a `SCF_RUN_EXECUTOR`
other than `inline`, they read `not_configured`. Its service bodies need the
workspace's GitHub App credentials (#186) and a mirror on the worker.

Since #183 (migration `0077_line_claims`) version 2 of `implementation_loop` adds two
stations for runs that share a repository. After local checks, `claim` records the paths
the run branch changed, and a run whose paths overlap another live run's claim goes back
to its implementer. Before the push, `update` waits for the repository's one integration
slot, merges the base branch head into the run's own branch, and checks the result again.
It never writes to the base branch. Claims end when the run finishes or is cancelled, or
5 hours after its last station. `GET /workflow/claims?repo=owner/name` lists them. Runs
already in flight keep the version they started with. A worker from before #183 ends a
version 2 run at `claim` (`not_configured`), so upgrade the workers first.

Migration `0115_workspace_deletion` (#949) builds fourteen indexes. While it runs, it
**blocks writes to `workflow_run`, `agent_run`, `cost_event`, `approval_request`,
`pm_task_link`, `world_fact`, `world_fact_link`, `world_derivation`, `world_proposal` and
`world_check`**, so runs, board syncs and reading into the world model wait for it. That
takes seconds on most installations. With millions of cost events or facts,
[pause the factory](factory-pause.md) first and upgrade at a quiet time.

Since the same release, a request to the API that waits more than 3 seconds for a locked
row is answered `503` with a `Retry-After` header instead of waiting on.

## Upgrading Temporal from `auto-setup` 1.25.2 (#377)

Before #377 the `temporal` profile ran `temporalio/auto-setup:1.25.2`. The compose
file now runs `temporalio/server:1.32.2` and makes its schema with a separate
`temporal-schema` step. A Temporal server upgrades **one minor version at a time**,
and each minor's schema must be in place before that server starts. If you never
started the `temporal` profile, skip this section. Your first `up` creates the
schemas from scratch.

Before you start, back up Postgres. Temporal's databases are `temporal` and
`temporal_visibility` in the same `db` service. Then stop the engine's clients:

```bash
docker compose -f deploy/docker-compose.yml stop api worker temporal-worker
```

Walk each minor in turn with a compose override, starting at 1.26:

```bash
for v in 1.26 1.27 1.28 1.29 1.30 1.31; do
  cat > temporal-step.yml <<YAML
services:
  temporal-schema:
    image: temporalio/admin-tools:$v
  temporal:
    image: temporalio/server:$v
YAML
  docker compose -f deploy/docker-compose.yml -f temporal-step.yml up -d --wait temporal || break
done
rm -f temporal-step.yml
```

Each step runs `temporal-schema`, which updates both schemas to that minor, and
then starts that server and waits until it is healthy. If a step fails, stop
there and read `docker compose logs temporal-schema temporal`. Finish with the
compose file's own versions, which brings everything else back:

```bash
docker compose -f deploy/docker-compose.yml up -d --wait
```

- **`NUM_HISTORY_SHARDS` is fixed** when the cluster is created. The compose
  file keeps the old value, `4`. Never change it on an existing cluster: the
  server refuses to start.
- **Visibility on 1.30 and 1.31.** These steps rebuild indexes in the Postgres
  visibility schema. On a large `temporal_visibility` database they can take
  minutes; let the step finish.

This path was tested with a workflow started on `auto-setup` 1.25.2. It was still
there on 1.32.2.

## Background work that never ran (#796)

Before #796, some scheduled jobs went to queues no worker reads (`knowledge`, `auth` and
`marketplace`), so they never ran. New ones now run. The old
ones stay in Redis and are safe to delete: each job is sent again on its schedule.
After upgrading, clear them once (skip this if other software uses the same Redis):

```bash
docker compose -f deploy/docker-compose.yml exec redis \
  redis-cli DEL knowledge auth marketplace
```

## Compose runs each agent run in its own container (#240)

The default changed from running agents inside the workers to
[one container per run](docker-compose.md#per-run-execution). `up -d` adds the
`run-docker-proxy` service and the `scf_run_units` network. An automation line's agent
stations, runs over several repositories and run recordings (`SCF_RECORD_RUNS`) need the
old behaviour: set `SCF_RUN_EXECUTOR=inline` in `.env` to keep it. Upgrade while no run is
active.

## The chart runs each agent run as a Job (#242)

The chart's default changed from running agents inside the worker pods to one Job per run.
Choose before you upgrade:

- create the [shared storage](kubernetes.md#before-you-install-storage-for-runs) and set
  `sandbox.kubernetes.worktreeClaim`. An automation line's agent stations and runs over
  several repositories then stop working: they need `inline`; or
- set `runs.executor=inline` to keep what you have.

With neither set, `helm upgrade` stops with a message and changes nothing. **If your values
already name a claim** (you run sandbox pods with `sandbox.kubernetes.enabled`), nothing
stops: this upgrade switches your runs to Jobs. The chart cannot check that the claim
exists. If it is missing in either namespace, the migration still runs, and the new worker
pods, or the runs' sandboxes, then stay `Pending`.

`helm upgrade --reuse-values` keeps the old chart's values without the new defaults, and is
refused with a message. Use `--reset-then-reuse-values`, or pass your values file.

Upgrade while no run is active and no run's branch is waiting for its pull request: the
mirrors on the worker pods are not copied to the new volume, they are fetched again. The
installer needs the right to create
Roles in the release and sandbox namespaces.

A run now starts once its pod's network policy is in effect, which it checks against the web
app. If `runs.egress.model` allows a private range that holds the web app, or `web.enabled`
is `false`, read [when a run starts](kubernetes.md#one-job-per-agent-run) first.

## Object storage is gone (#382)

SCF never stored anything in MinIO, so the Compose files and the chart no longer run it.

**Compose.** Add `--remove-orphans` to the `up -d` of this upgrade to remove the old
container. Its volume (`<project>_minio-data`) stays on the host and is no longer
mounted. If you put files of your own in it, copy them out. Then delete the volume with
`docker volume rm <project>_minio-data`, and the `MINIO_*` lines from `.env`. Older
backups contain a `minio/` directory; `restore.sh` ignores it.

**Chart.** The `minio` and `externalObjectStore` values are ignored. For an install that
had `minio.enabled=true`, see the next section.

## The chart's Bitnami datastores (#382)

Only for a chart install with bundled datastores (`postgresql.enabled=true` or
`redis.enabled=true`, or MinIO). With `externalDatabase` and `externalRedis`, skip this.

The bundled Postgres and Redis were Bitnami subcharts. The chart now runs its own
single-replica pods on the official images, under the same Service names. `helm upgrade`
refuses until the steps that apply to your install are done, and names them. Take a
[backup](backup.md) of the database first. The commands assume release and namespace `scf`.
From a checkout, first delete the old subcharts, which Helm would still render:
`rm -rf deploy/helm/swarm-code-factory/charts`.

**MinIO.** A plain upgrade would delete its claim. Keep it, then remove it yourself once
you know nothing of yours is on it:

```bash
kubectl -n scf annotate pvc scf-minio helm.sh/resource-policy=keep
```

**Redis.** Its claim is not reused. Queued jobs and rate-limit counters start empty, so
upgrade while no run is active. The old claim, `redis-data-scf-redis-master-0`, stays
until you delete it.

```bash
kubectl -n scf delete statefulset scf-redis-master
```

**Postgres on the `pgvector/pgvector` image** (the chart's old default). No step before
the upgrade: the new pod uses the same claim and data. The image is now pinned and may have
an older C library than the one your data was created with. If the Postgres log then warns of
a `collation version mismatch`, rebuild the indexes while no run is active:

```bash
kubectl -n scf exec scf-postgresql-0 -- sh -c 'for q in "REINDEX DATABASE scf" \
  "ALTER DATABASE scf REFRESH COLLATION VERSION"; do
  PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U scf -d scf -c "$q"; done'
```

If the old pod never became ready (its root filesystem was read-only, which this image could
not start on), the StatefulSet waits for it: delete the pod `scf-postgresql-0` once.

**Postgres on a Bitnami image** (`postgresql.image` set to `bitnami/*` or
`bitnamilegacy/*`). The new image cannot start on that data, so dump it and restore it:

```bash
# 1. Stop the writers and dump. Check that the dump lists your tables.
kubectl -n scf scale deploy scf-api scf-worker scf-beat --replicas=0
kubectl -n scf exec scf-postgresql-0 -- sh -c \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" pg_dump -U scf -Fc scf' > scf.dump
pg_restore --list scf.dump | grep -c 'TABLE DATA'

# 2. Remove the old database. This deletes its claim: the dump is now the only copy.
kubectl -n scf delete statefulset scf-postgresql
kubectl -n scf delete pvc data-scf-postgresql-0

# 3. Upgrade without migrating, which starts an empty database, and restore into it.
helm upgrade scf deploy/helm/swarm-code-factory -n scf -f <your values> \
  --set migrations.enabled=false --set postgresql.image.repository=pgvector/pgvector
kubectl -n scf rollout status statefulset/scf-postgresql
kubectl -n scf exec -i scf-postgresql-0 -- \
  pg_restore -h 127.0.0.1 -U scf -d scf --clean --if-exists --no-owner < scf.dump

# 4. Upgrade again, with your `postgresql.image` override removed, to migrate.
helm upgrade scf deploy/helm/swarm-code-factory -n scf -f <your values>
```

Use your own names if you changed `postgresql.auth.username` or `postgresql.auth.database`.

## Tokens and private hosts of MCP servers

Only if you set `MCP_LIVE_TRANSPORT=true`. In production `MCP_TOKEN` is no longer read, and
a server on a private address is refused until you allow it. Follow
[sections 4 and 5 of the live MCP runbook](../runbooks/live-mcp.md#4-credentials--token-binding-production):
store each server's token in its workspace's vault and add private host names to
`SCF_OUTBOUND_ALLOWLIST` before you upgrade; after it, register each connection with its
`auth.token_ref` through the API. Registering one that authenticates needs the admin role.

## Boards on a private address

SCF now sends requests to a connected board (Jira, GitLab, GitHub and the others) only to a
public address, or to one the operator allows. If your board is on a private network, add its
host name to `SCF_OUTBOUND_ALLOWLIST` on the API and every worker before you upgrade, for
example `["jira.internal"]`; `SCF_SSRF_ALLOW_PRIVATE=true` allows every private address.
Until you do, its connection stops syncing, and **Test connection** says that the host is not
a public address and names both settings. You don't need to connect it again.

A new connection's address must begin with `https://`, unless its host is allowed in the same
way. A board that answers with a redirect is refused: connect it at the address it redirects
to. These requests no longer go through a proxy that `HTTP_PROXY` or `HTTPS_PROXY` names.

## Sandbox pods wait for their network policy

With `SCF_SANDBOX_BACKEND=kubernetes`, a run now fails when its sandbox pod can still reach
the network 30 seconds after it starts. Before you upgrade, check that the sandbox namespace
has a NetworkPolicy that denies egress and that your network plugin applies it
([security.md](security.md#kubernetes-pod-backend-233)).

## MCP connections that change

Search now follows an MCP connection's current settings at once, not after its next sync. An
indexed connection that already had a namespace taken away with `PATCH`, or by registering it
again, may still have the old list in its source: send the list once more. Registering an
indexed connection again with other settings now needs an admin. See
[knowledge sync](knowledge-sync.md#mcp-connections-that-change).

## Workspace documents in runs

Runs no longer get passages from sources that belong to the whole workspace (documents added
by hand, web pages, shared drives, Jira boards and MCP servers), unless an administrator
allows it for the repository. It is off for every repository after the upgrade. You notice it
in two places:

- `assemble_context` with an `agent_run_id` used to search all of them. It now follows the
  setting of the run's repositories.
- A source of that kind with the same name or address as a repository used to count as that
  repository's own. It no longer does.

To turn it on, see [knowledge sync](knowledge-sync.md#workspace-documents-in-runs).

## A run's context comes from its own repositories

`assemble_context` with an `agent_run_id` used to return files and issues of every repository
in the workspace. It now returns those of the run's repositories only, and `repos` cannot add
another one. To let a run read a second repository, name it in the run's `repo_targets`.

## Deployments take merged commits only

A deployment of a commit that is not on the repository's default branch is refused, in every
environment. Merge the change first. If you deployed from a release branch or a pull request's
own commit, that stops working ([deploy providers](../integrations/deploy-providers.md#what-the-gate-reads)).

## Logger names

Four loggers kept the project's old name and are renamed: a log filter or alert on `forge.agent_runner`, `forge.multi_agent`, `forge.audit` or `forge.slack_digest` now needs `scf.` in place of `forge.`.

## Verify after upgrading

- `GET /health` returns 200 on `api` and `mcp-gateway` (`https://$DOMAIN/api/health`
  for the API).
- The web UI loads and a known board renders.
- `alembic -c packages/db/alembic.ini current` matches `... heads`.
- A `/knowledge/search` query returns attributed results (proves the worker,
  vault, and vector store all came back).
- Tail logs for new errors:
  `docker compose -f deploy/docker-compose.yml logs --since 5m`.

## Tested upgrade path

The oldest version from which a direct upgrade is tested is **the previous
release**, one version back. 0.1.0 is the first release, so no upgrade from a
release is tested before it; the first tested path is from 0.1.0 to the next one. Upgrade across several releases one release at a time.

`deploy/scripts/upgrade-test.sh` runs this page on a populated stack: it starts
the previous release (the newest `v*` tag), seeds a board with tasks, a decided
and a pending approval, an API key, a vault secret and a spec through the API,
takes a backup, follows the procedure above, and checks that `alembic current`
equals `heads`, every item reads back, the old API key still signs in and the
vault secret still decrypts. It then restores the pre-upgrade backup into a
fresh stack with the same `SCF_SECRET_KEY` ([restore.md](restore.md)) and
checks the same again. It does not yet seed a completed run (#369).

CI runs it every night (`deploy-nightly`). The Helm upgrade has its own job in
`helm-chart`, which installs the previous release's published chart and images on kind
and upgrades it to the new chart. Until there is a release, both skip with a notice; the
Helm one also skips, with a warning, when the release's packages cannot be pulled without
a login.

```bash
deploy/scripts/upgrade-test.sh                       # from the previous release
UPGRADE_FROM=<git ref> deploy/scripts/upgrade-test.sh  # from any commit
```

It uses compose project `forge-upgrade` and edge ports 18080/18443, so it does
not touch a running stack. The kind equivalent, from the previous released
chart, is `test_upgrade_from_previous_release_keeps_data` in
`deploy/helm/tests/e2e/test_kind_install.py`.

## Rollback

If verification fails, roll back to the version recorded above.

```bash
# 1. Stop the application tier (leave data services running)
docker compose -f deploy/docker-compose.yml stop api worker mcp-gateway web

# 2. Return to the previous code/images
git checkout "$(cat ./backups/PREVIOUS_VERSION)"
# set SCF_VERSION in .env back to the previous tag

# 3. If migrations must be reversed, restore the pre-upgrade database
#    backup (the safe, supported path):
deploy/scripts/restore.sh ./backups/<pre-upgrade-timestamp>

# 4. Bring the previous version back up
docker compose -f deploy/docker-compose.yml up -d --remove-orphans
```

Prefer **restoring the pre-upgrade backup** over `alembic downgrade`: downgrade
scripts are best-effort and can lose data written after the upgrade. This is why
step 2 of "Before you start" is non-negotiable.

## Migration reversibility (verified on real Postgres) — HARD-11

Every revision in `packages/db/migrations/versions` is proven **individually
reversible on live pgvector** by the migration test-suite, which runs three gates
against a throwaway database on a real Postgres server (they *skip* cleanly where
no Postgres is reachable, so the hermetic suite stays green):

```bash
# Point at a pgvector-enabled Postgres and run the live migration gates.
export SCF_TEST_DATABASE_URL=postgresql+psycopg://forge:forge@localhost:5433/forge
uv run pytest packages/db -m postgres -q
```

- **Full round-trip** (`test_full_roundtrip_on_postgres`) — `upgrade head →
  downgrade base → upgrade head` runs clean, including `CREATE EXTENSION vector`,
  the `VECTOR(1536)` embedding column, and `tsvector` keyword columns that SQLite
  cannot represent.
- **Per-revision walk** (`test_stepwise_revision_walk`) — every revision is
  upgraded to, single-step-downgraded to its parent, and re-upgraded, so *each*
  down script is exercised on Postgres, not only on the SQLite substrate.
- **Data preservation** (`test_rollback_is_data_preserving`) — a single-step
  rollback of the additive head revision preserves seeded `workspace` / `app_user`
  rows.

### Reversible vs backup-first

The current chain is **additive**: every revision either creates its own tables
(dropped on downgrade) or adds columns/indexes (removed on downgrade), and none
drops or rewrites a pre-existing table's data. A single-step `alembic downgrade
-1` is therefore data-preserving for the schema. **However**, two caveats make
the pre-upgrade backup the supported rollback path:

- **Rows written after the upgrade** into a table/column that the downgrade drops
  are lost by definition (e.g. rolling back `0023_envelope_key_version` discards
  `api_key.key_version`/`rotated_at` written since the upgrade).
- **Code/schema coupling.** Rows written by the envelope cipher stay decryptable
  after a downgrade only while the code still understands the envelope blob — a
  schema downgrade must be paired with a code rollback (see
  [security.md](security.md)).

If a future release ships an **intentionally destructive** revision (a column
drop that discards data, a type rewrite), it will be called out here as
**backup-first** rather than data-preserving, and the release notes will say so.

## Related

- [backup.md](backup.md) — take one before every upgrade.
- [restore.md](restore.md) — the rollback path of last resort.
- [troubleshooting.md](troubleshooting.md) — if health checks fail post-upgrade.
