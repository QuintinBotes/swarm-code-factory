# Kubernetes deployment

Swarm Code Factory ships a production Helm chart at [`../../deploy/helm/swarm-code-factory`](../../deploy/helm/swarm-code-factory)
that installs a horizontally-scalable, highly-available SCF onto any conformant
Kubernetes >= 1.28 cluster with one command. This is the recommended path for
50+ engineers who need auto-scaling, high availability and cloud-native
operations that Docker Compose cannot provide. For smaller single-node
deployments, use [docker-compose.md](docker-compose.md).

## Status

**Supported.** The chart is mechanically verified in CI (`helm lint`,
`helm template` against three value profiles, `values.schema.json` validation,
`kubeconform` schema conformance, a `helm-unittest` suite, and a `kind`-based
smoke install that reaches `/readyz` and checks that boards, API keys and specs
survive an API pod restart). The `kind` job runs on every pull request that
changes the chart, the images or the migrations.

## Before you install: storage for runs

By default the chart runs each agent run as [its own Job](#one-job-per-agent-run), and
each of the run's sandboxes as [a pod](#sandbox-pods). The worker, the run pod and the
sandbox pods all mount the same checkouts, so you must provide one ReadWriteMany volume
(EFS, Filestore, Azure Files, NFS) before you install. The chart creates no storage and
does not render without the claim's name:

1. Create both namespaces. The chart can create the sandbox namespace itself, but a claim
   has to exist in it first, and Helm does not take over a namespace made by hand:

   ```bash
   kubectl create namespace scf
   kubectl create namespace scf-sandbox
   kubectl label namespace scf-sandbox pod-security.kubernetes.io/enforce=restricted
   ```

2. Create two claims with the same name, one in each namespace, each bound to a
   PersistentVolume over the same export or access point. uid 10001 must be able to write
   to it.
3. Install with `sandbox.kubernetes.createNamespace=false` and
   `sandbox.kubernetes.worktreeClaim` set to that name. The chart checks only that a name
   is set: if a claim is missing, pods stay `Pending`.

A cluster with one node can use a claim that every pod on the node mounts, as the kind
test does. More than one node needs a ReadWriteMany class.

Without such storage, set `runs.executor=inline`: the loop then runs inside the worker
pods, and container-backed sandboxes need a Docker daemon that the workers can reach.

## What the chart deploys

Four stateless workloads, each with multiple replicas, a `HorizontalPodAutoscaler`,
a `PodDisruptionBudget`, liveness/readiness probes, a hardened `securityContext`
(non-root, read-only root filesystem, all capabilities dropped,
`seccompProfile: RuntimeDefault`) and CPU/memory requests + limits:

| Workload | Image | Probe |
|---|---|---|
| `api` | `ghcr.io/quintinbotes/swarm-code-factory/api` | readiness `GET /readyz`, liveness `GET /healthz` |
| `worker` | `ghcr.io/quintinbotes/swarm-code-factory/worker` | liveness `celery -A scf_worker inspect ping` |
| `web` | `ghcr.io/quintinbotes/swarm-code-factory/web` | liveness/readiness `GET /` |
| `mcp-gateway` | `ghcr.io/quintinbotes/swarm-code-factory/mcp-gateway` | liveness/readiness `GET /health` |

Next to them runs one `beat` Deployment: the Celery beat scheduler that
enqueues the periodic jobs (approval SLA sweep, launched-run reconciler,
scheduled automations and the rest, listed in
[docker-compose.md](docker-compose.md#periodic-jobs-celery-beat)). It uses the
worker image and environment, has exactly one replica and is replaced with the
`Recreate` strategy, because only one scheduler may run: a second one runs
every job twice. Do not scale it; scale the `worker` Deployment instead. Its
resources are `worker.beat.resources`.

Datastores run in **bundled mode** (one `pgvector` and one `redis` pod with a PVC
each, no backups and no failover: evaluation only) or **external/managed mode**
(managed Postgres with the `vector` extension, managed Redis) for production.

## Prerequisites

- Kubernetes >= 1.28 and `kubectl` configured for the cluster.
- `helm` >= 3.14.
- An edge: a Gateway API implementation (`ingress.api=gateway`, recommended;
  Kubernetes retired Ingress NGINX in March 2026) or an Ingress controller
  (`ingress.api=ingress`, nginx by default). See
  [Edge routing](#edge-routing-ingress-or-gateway-api).
- A NetworkPolicy-enforcing CNI (Calico/Cilium) for network segmentation.
- (Recommended) cert-manager for automatic TLS.
- (Optional) the KEDA operator for Redis-queue-length worker autoscaling.
- (Production) managed Postgres with `CREATE EXTENSION vector` and managed Redis.
- A ReadWriteMany volume for the runs' checkouts
  ([above](#before-you-install-storage-for-runs)).
- A storage class for the spec store (below). On more than one node it must
  offer `ReadWriteMany`.

## Quick evaluation install (bundled datastores)

```bash
# After the steps under "Before you install"
helm install scf deploy/helm/swarm-code-factory -n scf \
  --set scf.domain=scf.example.com \
  --set sandbox.kubernetes.createNamespace=false \
  --set sandbox.kubernetes.worktreeClaim=scf-worktrees \
  --set ingress.tls.certManager.enabled=true \
  --set-string secrets.data.SCF_SECRET_KEY="$(openssl rand -hex 32)" \
  --set-string secrets.data.AUTH_SECRET="$(openssl rand -hex 32)" \
  --set-string secrets.data.API_KEY_PEPPER="$(openssl rand -hex 32)" \
  --set-string secrets.data.INTERNAL_SERVICE_TOKEN="$(openssl rand -hex 32)" \
  --set-string secrets.data.SCF_MODEL_API_KEY="$MODEL_KEY"   # optional (see below)
kubectl -n scf rollout status deploy/scf-api
```

The BYOK model key is **optional**: `scf.modelProvider` (default `anthropic`)
sets the master switch `SCF_MODEL_PROVIDER`, and with
`secrets.data.SCF_MODEL_API_KEY` blank SCF starts, but every agent run fails and
says that no model provider is configured. Set the key — and `scf.modelName`
(required for `openai`) — to drive a real provider. For an evaluation without a
key, `scf.allowScriptedAgent=true` runs the offline scripted model instead (canned
output, no change to any repository); the chart refuses it with an external
database, so also with `values-production.yaml`.
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` take precedence over `SCF_MODEL_API_KEY`
if you set them instead.

The pre-install hook runs the Alembic chain (`alembic -c packages/db/alembic.ini
upgrade head`, the same command as `make migrate`) to completion before any app
pod serves traffic; readiness is gated on `/readyz`. With the bundled Postgres it
runs right after the install creates the pods instead, because the database is one of
them; until it is done the app pods may restart. Override `migrations.command`
to drop in a different entrypoint (e.g. a future `scf-cli db migrate`) without
re-templating.

## Install from the registry

Each release publishes the chart as an OCI artifact and the images for
`linux/amd64` and `linux/arm64` to GitHub Container Registry, so nothing needs to
be built or cloned. The packaged chart pulls the release's images by digest:

```bash
helm install scf oci://ghcr.io/quintinbotes/charts/swarm-code-factory \
  --version 0.1.1 -n scf --create-namespace -f values-production.yaml
```

The repository's `values-production.yaml` carries placeholder digests
(`sha256:1111…`) under `api`, `worker`, `web` and `mcpGateway`. Delete those
`image.digest` lines in your copy so the digests the release packaged apply, or
copy them from the release's `build-manifest.json`.

### Verify signatures

The images and the chart are signed with keyless cosign by the release workflow. Use
cosign 3: cosign 2.6.1 reports `no signatures found` for them.

```bash
cosign verify ghcr.io/quintinbotes/swarm-code-factory/api:0.1.1 \
  --certificate-identity-regexp '^https://github.com/QuintinBotes/swarm-code-factory/\.github/workflows/release\.yml@' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
cosign verify ghcr.io/quintinbotes/charts/swarm-code-factory:0.1.1 \
  --certificate-identity-regexp '^https://github.com/QuintinBotes/swarm-code-factory/\.github/workflows/release\.yml@' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
gh attestation verify oci://ghcr.io/quintinbotes/swarm-code-factory/api:0.1.1 \
  -R QuintinBotes/swarm-code-factory
```

### Mirror for an air-gapped cluster

Every release attaches `images.txt`, one reference per line with its digest, for
every image the chart (with its optional parts) and the compose stacks can pull.
Copy them into your registry (for example with `crane copy`), download the chart
with `helm pull oci://ghcr.io/quintinbotes/charts/swarm-code-factory --version 0.1.1`,
and install the `.tgz` with `--set global.imageRegistry=registry.internal`. With
that set, the chart pulls the first-party images as `registry.internal/api` (and
`worker`, `web`, `mcp-gateway`) and the reranker and bundled datastore images as
`registry.internal/<repository>`, so copy them to those paths. `image.registry`
moves only the four first-party images. The Temporal dev server takes its own
`temporal.dev.image.repository`; the `helm test` pod always pulls
`curlimages/curl`.

Neither setting moves the sandbox images. Name your copies in the chart's Secret as
`SCF_SANDBOX_IMAGE_PYTHON`, `_NODE`, `_GO`, `_RUST`, `_DOTNET` and `_POLYGLOT`
(`secrets.data`, or your `secrets.existingSecret`); without them SCF pulls from
`ghcr.io`.

`images.txt` also names the image of the chart's optional reranker,
`jinaai/jina-reranker-v2-base-multilingual`, which Docker Hub does not serve. Leave it out
of the copy, and keep `reranker.enabled` off or name an image of your own in
`reranker.image`.

The Compose stack installs offline too, once its images are on the machine: CI starts it every
night on networks with no way out (`deploy/scripts/offline-install.sh`).

## Production install (managed datastores)

Provision managed Postgres (with `vector`) and Redis, store every
secret in an operator-managed `Secret` (e.g. via External Secrets Operator /
sealed-secrets / Vault CSI). Follow [Before you install](#before-you-install-storage-for-runs)
and set its two values in your copy of the file, or `runs.executor: inline`; the file leaves
that choice to you and does not render without it. Then:

```bash
helm install scf deploy/helm/swarm-code-factory -n scf -f values-production.yaml
```

[`../../deploy/helm/swarm-code-factory/values-production.yaml`](../../deploy/helm/swarm-code-factory/values-production.yaml)
sets `postgresql.enabled=false` and `redis.enabled=false`,
points `externalDatabase`/`externalRedis` at the managed
endpoints, sets `secrets.existingSecret`, and pins every image by `@sha256`
digest. No bundled stateful pods are rendered; the only claim is the spec store.

## Managed datastores

SCF works with any managed or self-run Postgres 16+ and Redis 7+: RDS or Aurora,
Cloud SQL, Azure Database for PostgreSQL, ElastiCache, Memorystore, Azure Cache
for Redis. You give the chart host names and a Secret that holds the passwords.
You do not write connection URLs.

**How the chart connects.** With `postgresql.enabled=false`, the ConfigMap holds
`SCF_DATABASE_URL=postgresql+psycopg://<user>@<host>:<port>/<database>`, with
no password in it. The API, both workers, the MCP gateway and the migration and
create-admin Jobs read the password as `PGPASSWORD`, by `secretKeyRef`, from
`externalDatabase.existingSecret` under `externalDatabase.passwordKey`. libpq
(under psycopg) reads `PGPASSWORD`, `PGSSLMODE` and `PGSSLROOTCERT` from the
environment. With `redis.enabled=false`, the ConfigMap holds
`SCF_REDIS_URL=redis://<host>:<port>/0`. With `externalRedis.tls.enabled` it is
`rediss://<host>:<port>/0?ssl_cert_reqs=required`, because Celery refuses
`rediss://` without that parameter. The same pods read `SCF_REDIS_PASSWORD` from
`externalRedis.existingSecret` under `externalRedis.passwordKey`, and SCF
percent-encodes it into the URL. A generated password can therefore contain
`@ / : #` or any other character. When `existingSecret` is empty, the chart's own
Secret is used.

**Upgrading an install whose Secret still carries `SCF_DATABASE_URL` or
`SCF_REDIS_URL`.** Those URLs keep working and override the ones the chart
builds, because the Secret is the last `envFrom` source. To switch, add the
password keys to the Secret and then remove the URLs. The password references
are `optional`, so a Secret without them still starts the pods.

| Value | Default | Effect |
|---|---|---|
| `externalDatabase.host` / `port` / `user` / `database` | `""` / `5432` / `scf` / `scf` | Builds `SCF_DATABASE_URL`. |
| `externalDatabase.existingSecret` / `passwordKey` | `""` / `POSTGRES_PASSWORD` | Source of `PGPASSWORD`. |
| `externalDatabase.sslMode` | `prefer` | `PGSSLMODE`. One of `prefer`, `require`, `verify-ca`, `verify-full`; the schema rejects anything else. |
| `externalDatabase.caSecret` / `caKey` | `""` / `ca.crt` | Mounts the CA bundle at `/etc/scf/db-ca/<caKey>` and sets `PGSSLROOTCERT`. Needed for `verify-ca` and `verify-full`. |
| `externalRedis.host` / `port` | `""` / `6379` | Builds `SCF_REDIS_URL`. |
| `externalRedis.existingSecret` / `passwordKey` | `""` / `REDIS_PASSWORD` | Source of `SCF_REDIS_PASSWORD`, which is optional (Redis without AUTH). |
| `externalRedis.tls.enabled` | `false` | `rediss://` with `ssl_cert_reqs=required`. The server certificate is checked against the image's system CA bundle. |

**Postgres extension and privileges.** The migrations run
`CREATE EXTENSION IF NOT EXISTS vector`, then create tables, types and indexes in
`public`. Before the first install, create the extension once in the `scf` database
as the provider's admin role (`rds_superuser` on RDS and Aurora,
`cloudsqlsuperuser` on Cloud SQL, the server admin on Azure, where you must first
add `VECTOR` to the `azure.extensions` server parameter). After that, the
migration's statement does nothing. The `scf` user should own the database, or at
least hold `CREATE` on it and on schema `public`:

```sql
CREATE DATABASE scf OWNER scf;
\c scf
CREATE EXTENSION IF NOT EXISTS vector;
```

**TLS by provider.**

| Provider | Postgres | Redis |
|---|---|---|
| RDS / Aurora | TLS is required by default from PostgreSQL 15 (`rds.force_ssl=1`). Use `sslMode: verify-full`, with `caSecret` holding the [RDS global bundle](https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem). | ElastiCache with in-transit encryption: `tls.enabled: true`. The AUTH token is the password. |
| Cloud SQL | Turn on "Allow only SSL connections". The server certificate is issued for the instance, not the IP you connect to, so use `sslMode: verify-ca`, with `caSecret` holding the instance's server CA (`gcloud sql instances describe <instance> --format='value(serverCaCert.cert)'`). | Memorystore with in-transit encryption signs with its own CA, and the chart cannot mount a Redis CA yet, so `ssl_cert_reqs=required` fails. Run Memorystore without in-transit encryption, on a private network, until that is added. |
| Azure Database for PostgreSQL | TLS is required by default. Use `sslMode: verify-full`, with `caSecret` holding the DigiCert Global Root G2 and Microsoft RSA Root CA 2017 certificates. | Azure Cache for Redis: `port: 6380`, `tls.enabled: true`. The access key is the password. |
| Self-run | `require` encrypts. `verify-full` with your CA also checks the server name. | `tls.enabled: true` if the server certificate chains to a public CA. |

`require` encrypts the connection but does not check who the server is. Use
`verify-ca` or `verify-full` when you can provide the CA.

**Secret keys SCF reads.** The operator Secret (`secrets.existingSecret`) holds:
`SCF_SECRET_KEY`, `AUTH_SECRET`, `SCF_VAULT_KEYS`, `API_KEY_PEPPER` and
`INTERNAL_SERVICE_TOKEN` (boot-critical); `TEMPORAL_CODEC_KEY` (with
`temporal.enabled`); `POSTGRES_PASSWORD` and `REDIS_PASSWORD` (or whatever
`passwordKey` names, possibly in a separate `existingSecret`); and optionally
`SCF_MODEL_API_KEY`, `GITHUB_APP_*` and `SLACK_*`. The Postgres CA bundle is
kept in its own Secret (`externalDatabase.caSecret`), because it is not secret
and changes on the provider's schedule.

An [External Secrets Operator](https://external-secrets.io/) `ExternalSecret`
that fills the Secret from AWS Secrets Manager (any `SecretStore` works the same
way):

```yaml
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: scf-external
  namespace: scf
spec:
  refreshInterval: 1h
  secretStoreRef:
    kind: ClusterSecretStore
    name: aws-secrets-manager
  target:
    name: scf-external          # = secrets.existingSecret
  data:
    - secretKey: POSTGRES_PASSWORD   # = externalDatabase.passwordKey
      remoteRef: {key: scf/prod/postgres, property: password}
    - secretKey: REDIS_PASSWORD      # = externalRedis.passwordKey
      remoteRef: {key: scf/prod/redis, property: auth_token}
  dataFrom:
    # SCF_SECRET_KEY, AUTH_SECRET, SCF_VAULT_KEYS, API_KEY_PEPPER,
    # INTERNAL_SERVICE_TOKEN, TEMPORAL_CODEC_KEY, ...
    - extract: {key: scf/prod/app}
```

Pods read their environment only when they start. After the Secret rotates, run
`kubectl rollout restart deployment -n scf`.

## Durable engine (Temporal)

Agent runs that change a repository need the durable engine. Without it the API
refuses them with `ungoverned_run_refused` (#277). The chart does not run a
production Temporal cluster. It does one of two things.

**Evaluation: the dev engine in the release.** Set `temporal.enabled=true` and
`temporal.dev.enabled=true`. [`values.example.yaml`](../../deploy/helm/swarm-code-factory/values.example.yaml)
already sets both. The chart then runs `temporal server start-dev`, Temporal's
single-process server, with SQLite on a 1Gi PersistentVolumeClaim. It also points
`TEMPORAL_HOST` at that server's Service. The dev engine is **for evaluation only**:
one replica, no high availability and no backups. If the claim is lost, the run
history is lost too. The chart refuses it together with `temporal.host`, so it
also refuses it with `values-production.yaml`.

**Production: your own Temporal.** Use [Temporal Cloud](https://temporal.io/cloud)
or a cluster you run with [Temporal's Helm chart](https://github.com/temporalio/helm-charts).
Then set:

| Setting | Value |
|---|---|
| `temporal.enabled` | `true` |
| `temporal.host` | The frontend as `host:port`, for example `<namespace>.<account>.tmprl.cloud:7233` |
| `temporal.namespace` | A namespace that already exists on that server (default `scf`) |
| `temporal.taskQueue` | Default `scf-feature` |
| `temporal.legacyNamespace`, `temporal.legacyTaskQueue` | Drained until 0.2.0 when the namespace exists (default `forge`, `forge-feature`); empty stops it. See [the rename](rename-to-swarm-code-factory.md#queue-and-workflow-names) |
| `TEMPORAL_CODEC_KEY` in the SCF Secret | Required. It encrypts workflow payloads before they leave the pod. |
| `TEMPORAL_TLS_CERT`, `TEMPORAL_TLS_KEY`, `TEMPORAL_TLS_CA` in the SCF Secret | The mTLS client certificate, its key and the server CA, when the server requires mTLS (Temporal Cloud does) |

SCF does not create the namespace on an external server. Create it there with
the retention you want; SCF's own default is 30 days.

## Durable state and the spec store

The chart's ConfigMap selects the same durable stores as the compose stack's
`x-persistence-env` block (a test holds the two together): `SCF_APIKEY_BACKEND`,
`SCF_APPROVAL_BACKEND`, `SCF_AUDIT_BACKEND`, `SCF_BOARD_BACKEND`,
`SCF_OVERRIDE_GRANT_BACKEND`, `SCF_PM_LINK_BACKEND`, `SCF_POLICY_AUDIT_BACKEND`,
`SCF_PROJECTION_BACKEND` and `SCF_SECRET_BACKEND` are `db`,
`SCF_REALTIME_BACKEND` is `redis`, and `SCF_SPEC_ROOT` is `/srv/scf/specs`.
With `SCF_ENVIRONMENT=production` (which the chart always sets) the API refuses
to start while any of these stores is `memory` or `SCF_SPEC_ROOT` is a relative
path, and names each offending setting.

The spec engine keeps its documents on a filesystem, so the chart renders a
`PersistentVolumeClaim` (`<release>-specs`) and mounts it at `/srv/scf/specs` in
the `api`, `worker`, Temporal worker and `mcp-gateway` pods. The claim is kept on
`helm uninstall`.

| Value | Default | Purpose |
|---|---|---|
| `specs.persistence.size` | `10Gi` | Requested size. |
| `specs.persistence.storageClass` | `""` | Storage class; empty uses `global.storageClass`, then the cluster default. |
| `specs.persistence.accessMode` | `ReadWriteMany` | `ReadWriteOnce` renders only when every pod that mounts it runs one replica with autoscaling off. |
| `specs.persistence.existingClaim` | `""` | Mount an operator-created claim instead of rendering one. |

Pods spread across nodes need a `ReadWriteMany` class:

| Platform | `ReadWriteMany` storage |
|---|---|
| EKS | Amazon EFS through the EFS CSI driver |
| GKE | Filestore through the Filestore CSI driver |
| AKS | Azure Files (`azurefile-csi`) |
| Any cluster | An NFS provisioner (for example `nfs-subdir-external-provisioner`) |
| kind, single node | `ReadWriteOnce` on the default `standard` class with single replicas (`tests/e2e/values.kind.yaml`) |

## Values reference

The full, documented values surface lives in
[`../../deploy/helm/swarm-code-factory/values.yaml`](../../deploy/helm/swarm-code-factory/values.yaml) and is
validated by [`../../deploy/helm/swarm-code-factory/values.schema.json`](../../deploy/helm/swarm-code-factory/values.schema.json).
Key blocks:

| Block | Purpose |
|---|---|
| `scf.domain` / `scf.publicUrl` | Public DNS name + base URL. |
| `image.registry` / per-workload `image.{repository,tag,digest}` | Image refs (digest-pin in production). |
| `api`/`worker`/`web`/`mcpGateway` | Replicas, resources, probes, `autoscaling`, `pdb`. |
| `fileReader` | The service that opens PDF and Office files, on by default ([PDF and Office files](knowledge-sync.md#pdf-and-office-files)). `fileReader.image` names one that also reads [scans and pictures](knowledge-sync.md#scans-and-pictures), or [recordings](knowledge-sync.md#recordings). |
| `worker.keda` | Redis-list autoscaling for the Celery worker. |
| `secrets.create` / `secrets.existingSecret` / `secrets.data` | In-chart Secret (dev) vs operator-managed Secret (prod). |
| `postgresql` / `externalDatabase` | Bundled (evaluation only) XOR external Postgres. |
| `redis` / `externalRedis` | Bundled (evaluation only) XOR external Redis. |
| `ingress` | Edge: `api` (ingress or gateway), routing table, class, Gateway, TLS (cert-manager or `secretName`). |
| `networkPolicy` | Data-tier segmentation; `edgeFrom` names where edge traffic comes from. |
| `migrations` / `createAdmin` | Migration hook + opt-in first-admin hook. |
| `metrics.serviceMonitor.enabled` | Prometheus Operator scraping of the api and the MCP gateway, on port 9100. |
| `metrics.serviceMonitor.namespace` | The namespace Prometheus runs in, `monitoring` by default: the network policies let only it reach port 9100. |
| `metrics.prometheusRule`, `metrics.dashboards`, `otelCollector` | Alert rules, dashboards and a trace collector (see [Monitoring](#monitoring)). |
| `specs.persistence` | The spec-store claim (see [Durable state and the spec store](#durable-state-and-the-spec-store)). |
| `runs` | Where agent runs execute: [one Job per run](#one-job-per-agent-run) or `inline`; limits and network destinations. |
| `sandbox` | Agent sandboxes: workspace minimum `kind`, [sandbox pods](#sandbox-pods) (`kubernetes`), runtime names, `RuntimeClass` renderings (below). |

## One Job per agent run

With `runs.executor: kubernetes`, the default, the worker prepares a run, creates one Job
for it in the release namespace and closes the run out when the Job ends
([life cycle](reliability.md#run-executor)). Runs then use the cluster's capacity, not the
worker's, and a worker can be replaced while a run goes on. Close-out removes the Job, its
pod, its Secret and any sandbox it left.

Two kinds of work are the exception and need `runs.executor: inline`: an automation line's
agent stations, which read `not_configured` otherwise, and a run over
[several repositories](../trust-layer.md#one-run-over-several-repositories-381), which
admission refuses otherwise.

```yaml
runs:
  executor: kubernetes      # or inline
  timeLimitSeconds: 3600
  cpus: 2                   # request and limit of each run pod
  memoryMb: 2048
sandbox:
  kubernetes:
    worktreeClaim: scf-worktrees
```

**Two identities.** Neither has a right outside these two namespaces.

| Service account | Release namespace | Sandbox namespace |
|---|---|---|
| `<release>-worker` (Celery and Temporal workers) | create, get, list and delete Jobs; get and list pods; create Secrets, never read them | manage pods and exec into them |
| `<release>-run` (run pods) | nothing | manage pods and exec into them |

With `serviceAccount.create: false`, create an account for run pods yourself and name it in
`runs.serviceAccountName`. The chart refuses the workers' account there. Your own account for
everything else then holds the worker's rights above, but only the workers mount its token.

**What a run pod holds.** The model credentials, by reference to their keys in the chart's
Secret, and a token for its own run, in a Secret that its Job owns. It never holds the
database credential, the master key or the source-control key. It mounts its own run's
directory and, read-only, the mirror of its repository.

**What a run pod can reach.** No traffic comes in. It goes out to SCF's API, cluster DNS,
the cluster API (to start its sandboxes) and the model. A NetworkPolicy knows addresses and
not host names, so `runs.egress.model` allows HTTPS to every public address until you name
your provider's ranges or your gateway's pods. The cluster API's addresses are read from
the cluster at install. Set `runs.egress.clusterApi` when Helm renders without a cluster
(`helm template`, Argo CD), and upgrade the release when those addresses change. The policy
needs `networkPolicy.enabled` and a network plugin that enforces NetworkPolicy.

**When a run starts.** The run pod's first container waits until that policy is in effect,
which adds a few seconds to each run; the run's own container starts after it. It waits
until the chart's web app (`<release>-web`, port 3000) no longer answers: the web app lets
run pods in, and only their own policy keeps them from it. So:

- The web app has to be up. The worker tries it for as long as a pod gets to start
  (120 seconds), so a short restart fails no run. After that the run fails and says that
  the web app did not answer.
- `runs.egress.model` must not allow the web app's pods. If you allow a wide private range
  or a whole namespace, for example for an in-cluster gateway, and the web app is in it, the
  wait never ends and each run fails after 30 seconds. Narrow the rule to the gateway's
  pods, or name another address in `runs.policyCheckAddress`: a `host:port` that the worker
  and a pod without the policy reach, and `runs.egress` does not allow.
- With `web.enabled: false` run pods do not wait, unless you name such an address.
- The network plugin has to enforce NetworkPolicy, as sandbox pods need already. With
  `networkPolicy.enabled: false` nothing waits.

**What this does and does not isolate:**

- The loop no longer shares a process or a pod with the platform's own secrets. A run pod
  mounts only its own run's checkout, and another run's token and memory are in other pods.
- **This does not hold against a run process that is itself compromised.** Its account can
  exec into every other run's sandbox, and can start a pod in the sandbox namespace that
  mounts the whole worktree claim: every run's checkout and every mirror. Kubernetes cannot
  limit either right to one run's pods. The model's commands do not run in the run pod but
  in the sandbox, which holds no such account.
- The worker still holds every secret, and whoever can create Jobs in a namespace can mount
  any Secret or service account there. Give the release a namespace of its own.
- Run pods share the node's kernel with other pods. The sandbox tier decides how the
  repository's own code is isolated ([below](#stronger-sandbox-isolation-gvisor--kata-firecracker--f34)).

Run pods meet the `restricted` Pod Security Standard. The chart does not create the release
namespace, so label it yourself:

```bash
kubectl label namespace scf pod-security.kubernetes.io/enforce=restricted
```

## Sandbox pods

An agent runs a repository's commands in a sandbox. With the pod backend each sandbox is
one pod in a namespace of its own, and no container daemon is needed. It is always on with
one Job per run; `enabled: true` turns it on for inline runs:

```yaml
sandbox:
  kind: container
  kubernetes:
    enabled: true
    namespace: scf-sandbox      # created by the chart; createNamespace: false to use yours
    worktreeClaim: scf-worktrees
```

**Storage comes first.** The worker and the sandbox pod both mount the run's checkout, so
they need one ReadWriteMany volume (EFS, Filestore, Azure Files, NFS). A claim belongs to
one namespace: create two claims named `worktreeClaim`, one in the release namespace and
one in the sandbox namespace, each bound to a PersistentVolume over the same export or
access point. The workers and the sandboxes write to it as uid 10001. Without a claim name
the chart does not render. On first install, create the sandbox namespace's claim right
after `helm install`, or create the namespace yourself and set `createNamespace: false`.

What the chart adds when it is enabled:

- The sandbox namespace, labelled for the `restricted` Pod Security Standard, which the
  sandbox pods meet. An uninstall leaves it: deleting it would delete your claim.
- A service account that only the Celery and Temporal workers use, and a Role in the
  sandbox namespace: create, get, list and delete pods, exec into them, and read
  that one namespace object. Nothing cluster-wide, and nothing on secrets. With
  `serviceAccount.create: false` your own account is bound, which the other workloads
  use too, but only the workers mount its token.
- Network policies on every pod in the namespace: no traffic in and none out. A sandbox whose
  network is `egress` may also reach cluster DNS and the pods that
  `sandbox.kubernetes.egressTo` selects, for example a forward proxy. It takes pod and
  namespace selectors only, never an address range, so it cannot open the API server or
  the cloud metadata address. Your cluster's network plugin has to enforce
  NetworkPolicy: a sandbox gets its first command only once its policy is in effect, and
  a run fails when that takes over 30 seconds. SCF checks it against the API server's
  address; `sandbox.kubernetes.policyCheckAddress` names another one, which run pods
  must reach too: add it to `runs.egress.model` when it is not a public HTTPS address
  ([details](security.md#kubernetes-pod-backend-233)). Some plugins, kind's own among them,
  do not filter traffic from a pod to its own node. There a sandbox can connect to what
  listens on that node, the API server included on a single-node cluster, though it holds
  no credential for it, and the check needs another address. Calico filters it.

What it isolates, and what it does not:

- A sandbox pod runs as a non-root user with a read-only root filesystem, no
  capabilities, no service account token and only its own run's checkout
  ([details](security.md#kubernetes-pod-backend-233)).
- What the escape suite proves for each tier and backend is published in
  [Sandbox isolation levels](../security/isolation-levels.md).
- On the `container` tier it shares the node's kernel with the node's other pods. Use the
  `gvisor` or `microvm` tier for code you do not trust; each needs its RuntimeClass, below.
- A command that passes the memory limit ends the whole sandbox, not only that command, so
  the run fails. Size `SCF_SANDBOX_MEMORY_MB` for the repository's tests.
- A pod has no process limit of its own. Set the kubelet's `podPidsLimit` on the nodes that
  run sandboxes.
- The worker may create, delete and exec into any pod in the sandbox namespace, other runs'
  sandboxes included, and a pod it creates can mount any claim or secret there. Keep nothing
  else in that namespace.
- The chart gives the worker no right to read RuntimeClasses, so a missing class is
  reported when the API server refuses the pod, not before. No run falls back to a weaker
  tier.
- A policy's `setup` block needs the Docker backend; on pods such a run fails.
- A private registry for the sandbox images needs a pull secret on the sandbox
  namespace's `default` service account.

## Stronger sandbox isolation (gVisor / Kata-Firecracker) — F34

The chart can render Kubernetes `RuntimeClass` objects — the K8s analogue of a
Docker host's `daemon.json` `runtimes` block — for the two kernel-boundary
sandbox tiers:

```yaml
sandbox:
  kind: gvisor            # workspace MINIMUM: worktree | container | gvisor | microvm
  runtimeClasses:
    gvisor:
      enabled: true       # renders RuntimeClass scf-gvisor (handler: runsc)
    kataFc:
      enabled: true       # renders RuntimeClass scf-kata-fc (handler: kata-fc)
```

- The node pools referenced by the `RuntimeClass` `scheduling` block
  (`scf.dev/sandbox-runtime: gvisor|kata-fc` by default) must have the runtime
  installed on their container runtime (runsc; Kata + Firecracker with
  `/dev/kvm` exposed for `kata-fc`). Keep them tainted and separate from
  control-plane workloads.
- `sandbox.kind` (plus `gvisorRuntime`/`gvisorPlatform`/`microvmRuntime`/
  `requireKvm`/`jailerRoot`) sets the worker's `SCF_SANDBOX_*` env — the
  workspace minimum a repo policy may strengthen but never weaken. A missing
  runtime fails loudly (never a silent downgrade); see
  [security.md](security.md#kernel-boundary-sandboxing-f34).
- These classes are used by [sandbox pods](#sandbox-pods). With
  `sandbox.kubernetes.enabled: false` the workers look for a Docker daemon instead.

### A policy's `setup` does not run in a pod

With `SCF_SANDBOX_BACKEND=kubernetes`, a run on a repository whose policy declares a
[`setup`](security.md#dependencies) is refused before anything runs. A setup may reach
only the registries it names, and only the Docker backend's proxy can hold it to that.
Instead, do one of these:

- Build a sandbox image that already holds the dependencies, add it to
  `SCF_SANDBOX_ALLOWED_IMAGES`, name it under `sandbox: {image: ...}` in the policy and
  remove `setup`.
- Run the repository on a worker that uses the Docker backend.

## Secrets and the BYOK vault

No secret value is ever rendered into a `ConfigMap`. The boot-critical keys
(`SCF_SECRET_KEY`, `AUTH_SECRET`, `SCF_VAULT_KEYS`, `API_KEY_PEPPER`,
`INTERNAL_SERVICE_TOKEN`) are required — the chart fails fast at template time if
any is missing, mirroring the application's fail-closed startup. The BYOK model
key (`SCF_MODEL_API_KEY`) is **not** boot-critical: the worker/api boot without
it, and agent runs fail until it is set. `SCF_VAULT_KEYS`
is the AES-256-GCM envelope-vault master key (KEK)
and is distinct from `SCF_SECRET_KEY`; store it in a managed secret store and rotate
it with `scf-cli secrets rotate-key`. A Postgres restore of encrypted rows is
useless without the same `SCF_VAULT_KEYS` material. See
[security.md](security.md) for the full posture.

## Edge routing: Ingress or Gateway API

One routing table, `ingress.routes` in `values.yaml`, drives both renderers and
matches the compose edge (`deploy/caddy/Caddyfile`); `deploy/helm/tests/test_edge_parity.py`
fails when a path Caddy sends to the API is routed or rewritten differently.

| Path | Service | Prefix stripped | Notes |
|---|---|---|---|
| `/api` | `api` | yes | The web client calls same-origin `/api`. Every webhook is under it, body unbuffered: GitHub at `/api/integration/github/webhooks`, alerts at `/api/integrations/alerts/{provider}/webhook`, trackers at `/api/integrations/pm/webhooks/...`. |
| `/ws` | `api` | no | Realtime sockets (`/ws`, `/ws/spec/{id}`), long timeout. |
| `/public` | `api` | no | Public leaderboard (404 unless enabled). |
| `/healthz`, `/readyz` | `api` | no | Probes. |
| `/` | `web` | no | Everything else. |

The MCP gateway is not exposed: only the api and workers reach it.

**Gateway API** (`ingress.api: gateway`). The chart renders an `HTTPRoute` that
strips `/api` with a `URLRewrite` filter and gives `/api` and `/ws` a request
timeout of `ingress.sseReadTimeout` seconds. It attaches to
`ingress.gateway.parentRefs` (a Gateway you run), or to a `Gateway` the chart
renders with `ingress.gateway.create: true` and `ingress.gateway.gatewayClassName`.
That Gateway's HTTPS listener uses `ingress.tls.secretName` (default
`<release>-tls`), issued by cert-manager when `ingress.tls.certManager.enabled`.
The implementation must support `URLRewrite` and HTTPRoute `timeouts`.

**Classic Ingress** (`ingress.api: ingress`). A classic Ingress has no portable
prefix rewrite, so the `/api` route goes on its own Ingress (`<release>-strip`).
With `className: nginx` the chart strips it with a regex `rewrite-target` and adds
the nginx annotations (unbuffered body, long timeouts, SSL redirect, plus
`ingress.nginx.annotations`); those render only for the nginx class. For any other
controller, set `ingress.stripPrefixAnnotations` to that controller's prefix-strip
annotations (for example a Traefik `StripPrefix` middleware); the chart refuses to
render without them.

**Network policy.** `networkPolicy.edgeFrom` lists the NetworkPolicy peers the
edge's traffic comes from (a namespace selector for an in-cluster data plane, or
`ipBlock` ranges for a cloud load balancer); `networkPolicy.ingressControllerNamespaceSelector`
is a shorthand for one namespace. Only a classic nginx Ingress has a default (the
`ingress-nginx` namespace); any other edge must name its source.

**Upgrading from an earlier chart.** The `/integrations/github/webhook` route is
gone: the API never served it. Point the GitHub App webhook at
`https://<domain>/api/integration/github/webhooks`. The chart now strips `/api`,
which the web client always expected.

## Managed Kubernetes reference values

`deploy/helm/swarm-code-factory/examples/` holds reference values for EKS, GKE and
AKS. Layer one on the production profile and replace every placeholder:

```bash
helm install scf deploy/helm/swarm-code-factory -n scf \
  -f deploy/helm/swarm-code-factory/values-production.yaml \
  -f deploy/helm/swarm-code-factory/examples/values-<platform>.yaml
```

CI renders each file and checks it with kubeconform. Each file also installs and works on a
[local stand-in for its cloud](testing-installs.md#the-chart-on-a-local-stand-in-for-a-cloud).
**No file is tested on a live EKS, GKE or AKS cluster.**

### Amazon EKS ([`values-eks.yaml`](../../deploy/helm/swarm-code-factory/examples/values-eks.yaml))

- Edge: the Gateway API CRDs and an implementation that supports `URLRewrite`.
  The file assumes Envoy Gateway (GatewayClass `eg`, proxies in
  `envoy-gateway-system`) behind an AWS NLB. The AWS Load Balancer Controller's
  ALB Ingress cannot strip `/api`.
- Spec store: the EFS CSI driver and an `efs-sc` StorageClass (`ReadWriteMany`).
- Identity: IRSA (`eks.amazonaws.com/role-arn` on the service account) or EKS Pod
  Identity.
- Datastores: RDS for PostgreSQL with `vector`, ElastiCache for Redis.

### Google GKE ([`values-gke.yaml`](../../deploy/helm/swarm-code-factory/examples/values-gke.yaml))

- Edge: the GKE Gateway controller, GatewayClass `gke-l7-global-external-managed`,
  with a TLS Secret (or a Certificate Manager map). The network policy admits
  Google's front-end and health-check ranges (`130.211.0.0/22`, `35.191.0.0/16`).
  Also apply [`gke-policies.yaml`](../../deploy/helm/swarm-code-factory/examples/gke-policies.yaml):
  without it Google's load balancer ends every request after 30 seconds, live run streams
  too.
- Spec store: the Filestore CSI driver (`standard-rwx`, 1 TiB minimum on the basic
  tier).
- Identity: Workload Identity Federation for GKE (`iam.gke.io/gcp-service-account`).
- Datastores: Cloud SQL for PostgreSQL with `vector`, Memorystore for Redis without
  in-transit encryption ([why](#managed-datastores)).

### Azure AKS ([`values-aks.yaml`](../../deploy/helm/swarm-code-factory/examples/values-aks.yaml))

- Edge: Application Gateway for Containers and its ALB controller, GatewayClass
  `azure-alb-external`; the network policy admits its delegated subnet.
- Spec store: the built-in `azurefile-csi` StorageClass (`ReadWriteMany`).
- Identity: Microsoft Entra Workload ID (`azure.workload.identity/client-id`). Its
  webhook also needs the pod label `azure.workload.identity/use: "true"`, which the
  chart does not set yet.
- Datastores: Azure Database for PostgreSQL flexible server with `vector`
  allow-listed, Azure Cache for Redis on its TLS port, 6380.

## Monitoring

The chart does not run Prometheus, Grafana, Tempo or Loki. It connects SCF to the ones in
your cluster, with the rules, dashboards and collector configuration that
[Compose runs](observability.md). Each part is off by default:

```yaml
metrics:
  serviceMonitor:
    enabled: true
    namespace: monitoring        # where Prometheus runs
    labels: {release: prometheus}
  prometheusRule:
    enabled: true
    labels: {release: prometheus}
  dashboards:
    enabled: true
    datasources: {prometheus: prometheus, loki: loki}
otelCollector:
  enabled: true
  config:
    exporters:
      otlp/tempo: {endpoint: "tempo.monitoring:4317"}
      otlphttp/loki: {endpoint: "http://loki.monitoring:3100/otlp"}
```

- `serviceMonitor` and `prometheusRule` need the Prometheus Operator. Give them the
  `labels` your Prometheus selects by; `release: <its Helm release>` is what
  kube-prometheus-stack selects by unless you change it. The rules read what the
  ServiceMonitor scrapes, so without it no alert can fire. Your Alertmanager decides where
  alerts go. The [runbooks](observability.md#alert-runbooks) are the same as for Compose.
- `dashboards` is a ConfigMap labelled `grafana_dashboard: "1"`, which Grafana's
  dashboard sidecar loads. For the sidecar to find it, let it search the release's
  namespace. `datasources` are the uids of the data sources in your Grafana.
- `otelCollector.config` is merged over
  [Compose's configuration](../../deploy/observability/otel-collector/config.yaml). A list
  replaces the one it has. Without Loki, for example, drop the logs with
  `exporters: {nop: {}}` and `service: {pipelines: {logs: {exporters: [nop]}}}`. Put a
  back end's token in a Secret, name it in `otelCollector.existingSecret` and write
  `${env:ITS_KEY}` in `config`. A tenth of the traces are kept.

## Scaling and high availability

Each request-serving tier has a CPU `HorizontalPodAutoscaler`; the worker can use
a KEDA `ScaledObject` on Redis list length (`worker.keda.enabled=true`). KEDA reads the
Redis password from the same Secret and key as the pods. With `externalRedis.tls.enabled`,
KEDA itself must trust the Redis certificate's authority.
`PodDisruptionBudget`s plus pod anti-affinity keep the service up during node
drains and rolling upgrades (`maxUnavailable: 0`).

```bash
kubectl get hpa -n scf
```

## Upgrade and rollback

```bash
helm upgrade scf deploy/helm/swarm-code-factory -n scf -f values-production.yaml
```

`helm upgrade` runs the **pre-upgrade** Alembic migration hook first; only
after it succeeds do the workloads roll. If the hook fails, the release does not
roll — run `helm rollback scf <rev>`. Verify and bump image digests against the
release notes before upgrading; see [upgrade.md](upgrade.md).

A release installed before the rename to scf (objects named `forge-*`) keeps its names:
upgrade it with `-f values-pre-rename.yaml` before your own values file. The chart refuses
the upgrade without it; see [the rename](rename-to-swarm-code-factory.md#helm).

> **Canonical names:** the chart sets `SCF_ENVIRONMENT` (not the deprecated
> `SCF_ENV`) and writes the master key to its Secret as `SCF_SECRET_KEY`.
> `secrets.data.SECRET_KEY` is still accepted as input for one release and is
> written as `SCF_SECRET_KEY`. An operator-managed `secrets.existingSecret`
> should carry `SCF_SECRET_KEY`; the application reads `SECRET_KEY` only as a
> deprecated alias that is due to be removed.

> **Values rename (pre-1.0):** the dead `MODEL_PROVIDER` / `secrets.data.MODEL_PROVIDER_KEY`
> values were replaced by `scf.modelProvider` (→ `SCF_MODEL_PROVIDER`) and
> `secrets.data.SCF_MODEL_API_KEY`. Rename any `--set secrets.data.MODEL_PROVIDER_KEY=…`
> to `SCF_MODEL_API_KEY` before upgrading; with a blank key every
> agent run fails (see the BYOK note above).

## Verification

```bash
helm test scf -n scf        # curls scf-api:8000/readyz from in-cluster
kubectl get pods -n scf
```

## Backup and restore

`backup.enabled` schedules backups of the database, the spec store and the keys in the
chart's Secret: see [backup.md](backup.md#scheduled-backups-kubernetes), and
[restore.md](restore.md#kubernetes) for putting one back. With a managed Postgres you may
prefer the provider's own backups for the database; the spec store and the keys still need
this one.

## Troubleshooting

See [troubleshooting.md](troubleshooting.md). Common Kubernetes-specific issues:

- **Pods `CrashLoopBackOff` immediately**: a boot-critical secret is missing from
  `secrets.existingSecret`. Confirm all keys listed above are present.
- **`/readyz` never passes**: Postgres/Redis unreachable — check
  `externalDatabase`/`externalRedis` and NetworkPolicy.
- **NetworkPolicies have no effect**: the cluster CNI does not enforce them
  (install Calico/Cilium).
