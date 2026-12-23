# swarm-code-factory

A Helm chart that installs a horizontally-scalable, highly-available Swarm Code Factory
(api / worker / web / mcp-gateway) onto Kubernetes >= 1.28, with optional bundled
evaluation datastores (pgvector / redis) or external/managed Postgres and Redis.

Each agent run is its own Job by default, which needs a ReadWriteMany claim that you create
first ([storage for runs](../../../docs/self-hosting/kubernetes.md#before-you-install-storage-for-runs)).
`runs.executor=inline` does without it.

See the full operator guide: [`docs/self-hosting/kubernetes.md`](../../../docs/self-hosting/kubernetes.md).

## TL;DR

```bash
helm install scf deploy/helm/swarm-code-factory -n scf --create-namespace \
  --set scf.domain=scf.example.com \
  --set sandbox.kubernetes.worktreeClaim=scf-worktrees \
  --set-string secrets.data.SCF_SECRET_KEY="$(openssl rand -hex 32)" \
  --set-string secrets.data.AUTH_SECRET="$(openssl rand -hex 32)" \
  --set-string secrets.data.API_KEY_PEPPER="$(openssl rand -hex 32)" \
  --set-string secrets.data.INTERNAL_SERVICE_TOKEN="$(openssl rand -hex 32)" \
  --set-string secrets.data.SCF_MODEL_API_KEY="$MODEL_KEY"   # agent runs need it
```

`scf.modelProvider` (default `anthropic`) sets the master switch
`SCF_MODEL_PROVIDER`; set `secrets.data.SCF_MODEL_API_KEY` (plus `scf.modelName`
for openai) to drive a real provider. With the key blank SCF starts, but every agent
run fails. For an evaluation without a key, `scf.allowScriptedAgent=true` runs the
offline scripted model instead: canned output, no change to any repository.

## Retrieval embedder (spec J, ADR-0018)

Knowledge search runs **BM25-only** until a real embedder is configured
(responses say so: `vector_leg: "unconfigured"`). No chart change is needed
to enable the semantic leg: every workload already receives the chart Secret
via the shared `scf.envFrom` block (ConfigMap then Secret), so set the
`SCF_EMBEDDING_*` keys in `secrets.data` (or your `secrets.existingSecret`)
and both api and worker pick them up identically — they must match, or
stored vectors and query vectors come from different models:

```bash
  --set-string secrets.data.SCF_EMBEDDING_PROVIDER=openai-compatible \
  --set-string secrets.data.SCF_EMBEDDING_MODEL=text-embedding-3-small \
  --set-string secrets.data.SCF_EMBEDDING_BASE_URL=https://api.openai.com/v1 \
  --set-string secrets.data.SCF_EMBEDDING_DIMENSION=1536 \
  --set-string secrets.data.SCF_EMBEDDING_API_KEY="$EMBEDDING_KEY"
```

`SCF_EMBEDDING_DIMENSION` is required for `openai-compatible` and must
equal the vector column width (1536); a missing or mismatched value refuses
api/worker startup rather than failing on first insert. After configuring an
embedder, run one full knowledge sync so pre-existing chunks (indexed
BM25-only, or NULLed by migration 0042) get real vectors.

## Values

| Key | Default | Description |
|---|---|---|
| `scf.domain` | `scf.example.com` | Public DNS host (Ingress). **Required.** |
| `scf.publicUrl` | `https://{domain}` | Public base URL. |
| `scf.logLevel` | `info` | `debug`/`info`/`warning`/`error`. |
| `image.registry` | `ghcr.io/quintinbotes/swarm-code-factory` | Registry for the four images. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `api`/`worker`/`web`/`mcpGateway`.`replicaCount` | `1` | Replicas (HPA overrides when `autoscaling.enabled`). |
| `*.image.{repository,tag,digest}` | per workload | Image ref; set `digest` (`sha256:…`) in production. |
| `*.resources.{requests,limits}.{cpu,memory}` | per workload | Required by the values schema. |
| `*.autoscaling` | enabled | CPU `HorizontalPodAutoscaler`. |
| `*.pdb` | enabled, `minAvailable: 1` | `PodDisruptionBudget`. |
| `worker.keda` | disabled | KEDA `ScaledObject` on Redis list length. |
| `secrets.create` | `true` | Render an in-chart Secret (dev). Set `false` + `secrets.existingSecret` in production. |
| `secrets.existingSecret` | `""` | Operator-managed Secret name. With `temporal.enabled` it must carry a non-blank `TEMPORAL_CODEC_KEY`: without the key the api and both worker pods refuse to start (required `secretKeyRef`); the chart cannot see a blank value. |
| `secrets.data.*` | dev placeholders | Boot-critical + integration secret keys. |
| `postgresql.enabled` / `externalDatabase.host` | bundled on | Bundled (one pod, evaluation only) XOR external Postgres. |
| `redis.enabled` / `externalRedis.host` | bundled on | Bundled (one pod, evaluation only) XOR external Redis. |
| `reranker.enabled` / `reranker.external.url` | disabled | Self-hosted or external Jina reranker (F05). |
| `fileReader.enabled` | `true` | The service that opens PDF and Office files (#784); it runs from the worker's image. |
| `fileReader.image` | `{}` | The worker's image when empty; name one built from `deploy/docker/file-reader.Dockerfile` to read scans and recordings (#785). |
| `fileReader.speechModels.existingClaim` | `""` | A claim with the speech models, for recordings (#785). |
| `temporal.enabled` / `temporal.host` | disabled | Durable engine on an external Temporal frontend, plus a Temporal worker; needs `TEMPORAL_CODEC_KEY` in the Secret. Off, production refuses repository-changing runs (#277). No bundled Temporal server. |
| `ingress.enabled` | `true` | Render the edge. |
| `ingress.api` | `ingress` | `ingress` (classic `Ingress`) or `gateway` (Gateway API `HTTPRoute`). |
| `ingress.routes` | compose edge | Path, service, prefix strip, raw body, streaming; drives both renderers. |
| `ingress.gateway.parentRefs` / `ingress.gateway.create` | `[]` / `false` | The Gateway the `HTTPRoute` attaches to, or one rendered with `gatewayClassName`. |
| `ingress.nginx.annotations` | `{}` | Extra annotations, rendered only for `className: nginx`. |
| `networkPolicy.edgeFrom` | `[]` | Where edge traffic comes from; required for any edge except a classic nginx Ingress. |
| `ingress.tls.certManager.enabled` | `true` | cert-manager-issued TLS. |
| `ingress.tls.secretName` | `""` | Existing TLS secret (alternative to cert-manager). |
| `networkPolicy.enabled` | `true` | Default-deny + data-tier allowlist. |
| `migrations.enabled` | `true` | Pre-install/pre-upgrade `alembic upgrade head` hook (post-install with the bundled Postgres) (override via `migrations.command`). |
| `createAdmin.enabled` | `false` | Opt-in post-install first-admin hook. |
| `runs.executor` | `kubernetes` | One Job per agent run, or `inline` in the worker pods. |
| `runs.egress.model` / `runs.egress.clusterApi` | public HTTPS / read from the cluster | What run pods may reach besides SCF's API and DNS. |
| `sandbox.kubernetes.worktreeClaim` | `""` | The shared ReadWriteMany claim. **Required** unless runs are `inline` without sandbox pods. |
| `backup.enabled` | `false` | Scheduled backups of the database, the specs and the keys. |
| `metrics.serviceMonitor.enabled` | `false` | Prometheus Operator `ServiceMonitor`. |
| `metrics.serviceMonitor.namespace` | `monitoring` | The namespace Prometheus scrapes from. |
| `metrics.prometheusRule.enabled` | `false` | Compose's alert rules, as `PrometheusRule`s. |
| `metrics.dashboards.enabled` | `false` | Compose's Grafana dashboards, in a `ConfigMap`. |
| `otelCollector.enabled` | `false` | An OpenTelemetry collector the services send traces to. |

`values.schema.json` validates this surface at `helm install` time. Profiles:
`values.yaml` (defaults, bundled), `values.example.yaml` (minimal eval),
`values-production.yaml` (managed + HA + digest-pinned).
`values-pre-rename.yaml` goes first when upgrading a release installed before the rename
to scf: it keeps that release's `forge` names
([docs](../../../docs/self-hosting/rename-to-swarm-code-factory.md#helm)).

## Testing

```bash
helm lint deploy/helm/swarm-code-factory
helm template scf deploy/helm/swarm-code-factory \
  -f deploy/helm/swarm-code-factory/tests/run-storage.yaml | kubeconform -strict -ignore-missing-schemas
helm unittest deploy/helm/swarm-code-factory
```
