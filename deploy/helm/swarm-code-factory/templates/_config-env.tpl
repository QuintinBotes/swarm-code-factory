{{/*
The ConfigMap's data, a partial so the pod templates can sum it (checksum/config):
helm-unittest loads partials but not the other template files.
*/}}
{{- define "swarm-code-factory.configEnv" -}}
# --- runtime ---
SCF_ENVIRONMENT: "production"
# --- Durable stores (#366): the selection deploy/docker-compose.yml makes in its
#     x-persistence-env block (a parity test holds the two together). Production
#     refuses to boot with any store left at its in-memory test default. ---
SCF_APIKEY_BACKEND: "db"
SCF_APPROVAL_BACKEND: "db"
SCF_AUDIT_BACKEND: "db"
SCF_BOARD_BACKEND: "db"
SCF_OVERRIDE_GRANT_BACKEND: "db"
SCF_PM_LINK_BACKEND: "db"
SCF_POLICY_AUDIT_BACKEND: "db"
SCF_PROJECTION_BACKEND: "db"
SCF_SECRET_BACKEND: "db"
SCF_REALTIME_BACKEND: "redis"
# The spec engine's store: the shared spec-store volume (templates/pvc-specs.yaml).
SCF_SPEC_ROOT: "/srv/scf/specs"
# Set it to force supervised mode everywhere, whatever the database says (#610).
SCF_AUTONOMY_DISABLED: {{ .Values.config.autonomyDisabled | quote }}
# The vulnerability lookup at api.osv.dev, and a copy of its data (docs/trust-layer.md).
SCF_OSV_LOOKUP: {{ .Values.config.osvLookup | quote }}
SCF_OSV_MIRROR_DIR: {{ .Values.config.osvMirrorDir | quote }}
# Knowledge sync from checkouts: a sync's root must lie in <root>/<workspace_id>/.
# Uncomment with the knowledge-sync mount in the api and worker deployments
# (docs/self-hosting/knowledge-sync.md). Unset, such a sync is refused.
# SCF_KNOWLEDGE_SYNC_ROOT: "/srv/scf/knowledge"
LOG_LEVEL: {{ (include "swarm-code-factory.setting" (list . "logLevel")) | quote }}
SCF_PUBLIC_URL: {{ include "swarm-code-factory.publicUrl" . | quote }}
# --- Private hosts SCF may call (docs/self-hosting/security.md) ---
SCF_OUTBOUND_ALLOWLIST: {{ .Values.config.outboundAllowlist | default list | toJson | quote }}
SCF_SSRF_ALLOW_PRIVATE: {{ .Values.config.ssrfAllowPrivate | default false | quote }}
# --- BYOK model provider. SCF_MODEL_PROVIDER is the master switch; the key
#     itself is in the Secret (SCF_MODEL_API_KEY). With the key blank agent
#     runs fail, unless scf.allowScriptedAgent. SCF_MODEL_NAME is optional for
#     anthropic (a reference default is applied) and required for openai. ---
SCF_MODEL_PROVIDER: {{ (include "swarm-code-factory.setting" (list . "modelProvider")) | quote }}
{{- with (include "swarm-code-factory.setting" (list . "modelName")) }}
SCF_MODEL_NAME: {{ . | quote }}
{{- end }}
{{- with .Values.config.modelFallbacks }}
SCF_MODEL_FALLBACKS: {{ . | quote }}
{{- end }}
SCF_ALLOW_SCRIPTED_AGENT: {{ (include "swarm-code-factory.setting" (list . "allowScriptedAgent")) | quote }}
# --- F27 multi-agent coordinator (supervised runs). Read by CoordinatorSettings;
#     the worker consumes this ConfigMap via envFrom. Default "false". ---
MULTI_AGENT_ENABLED: {{ (include "swarm-code-factory.setting" (list . "multiAgentEnabled")) | quote }}
# --- Durable engine (#277). The api, the Celery worker and the Temporal worker
#     all read it from here; TEMPORAL_CODEC_KEY is in the Secret only. Off, a
#     repository-changing run is refused in production (see values temporal). ---
WORKFLOW_ENGINE_BACKEND: {{ ternary "temporal" "postgres_fsm" .Values.temporal.enabled | quote }}
{{- if .Values.temporal.enabled }}
TEMPORAL_HOST: {{ include "swarm-code-factory.temporalHost" . | quote }}
TEMPORAL_NAMESPACE: {{ .Values.temporal.namespace | quote }}
TEMPORAL_TASK_QUEUE: {{ .Values.temporal.taskQueue | quote }}
TEMPORAL_LEGACY_NAMESPACE: {{ .Values.temporal.legacyNamespace | default "" | quote }}
TEMPORAL_LEGACY_TASK_QUEUE: {{ .Values.temporal.legacyTaskQueue | default "" | quote }}
{{- end }}
{{- if .Values.otelCollector.enabled }}
# --- Traces, and the libraries' own metrics, go to the chart's collector ---
OBS_ENABLED: "true"
OTEL_EXPORTER_OTLP_ENDPOINT: {{ printf "http://%s-otel-collector:4318" (include "swarm-code-factory.fullname" .) | quote }}
{{- end }}
MCP_GATEWAY_URL: {{ printf "http://%s-mcp-gateway:%d" (include "swarm-code-factory.fullname" .) (int .Values.mcpGateway.service.port) | quote }}
{{- if .Values.fileReader.enabled }}
# Where PDF and Office files are opened (#784). Unset: they are refused and not indexed.
SCF_FILE_READER_URL: {{ printf "http://%s-file-reader:8090" (include "swarm-code-factory.fullname" .) | quote }}
{{- end }}
# --- BYOK vault: the ACTIVE key VERSION is non-secret; the key MATERIAL
#     (SCF_VAULT_KEYS) is in the Secret only (F37). ---
SCF_VAULT_ACTIVE_KEY_VERSION: {{ .Values.config.vaultActiveKeyVersion | quote }}
# --- F34 kernel-boundary sandbox isolation (workspace MINIMUM; a repo policy
#     may strengthen but never weaken it — no silent downgrade) ---
SCF_SANDBOX_KIND: {{ .Values.sandbox.kind | quote }}
SCF_SANDBOX_GVISOR_RUNTIME: {{ .Values.sandbox.gvisorRuntime | quote }}
SCF_SANDBOX_GVISOR_PLATFORM: {{ .Values.sandbox.gvisorPlatform | quote }}
SCF_SANDBOX_MICROVM_RUNTIME: {{ .Values.sandbox.microvmRuntime | quote }}
SCF_SANDBOX_REQUIRE_KVM: {{ .Values.sandbox.requireKvm | quote }}
SCF_SANDBOX_JAILER_ROOT: {{ .Values.sandbox.jailerRoot | quote }}
{{- with .Values.sandbox.kubernetes }}
{{- if include "swarm-code-factory.podSandboxes" $ }}
# --- Sandbox pods (#234): templates/sandbox-kubernetes.yaml ---
SCF_SANDBOX_BACKEND: "kubernetes"
SCF_SANDBOX_K8S_NAMESPACE: {{ .namespace | quote }}
SCF_SANDBOX_K8S_GVISOR_RUNTIME_CLASS: {{ $.Values.sandbox.runtimeClasses.gvisor.name | quote }}
SCF_SANDBOX_K8S_MICROVM_RUNTIME_CLASS: {{ $.Values.sandbox.runtimeClasses.kataFc.name | quote }}
SCF_SANDBOX_WORKTREE_VOLUME: {{ .worktreeClaim | quote }}
{{- with .policyCheckAddress }}
SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS: {{ . | quote }}
{{- end }}
{{- end }}
{{- end }}
{{- if include "swarm-code-factory.runJobs" . }}
# --- One Job per agent run (#242): templates/run-jobs.yaml ---
SCF_RUN_EXECUTOR: "kubernetes"
SCF_RUN_API_URL: {{ printf "http://%s-api:%d" (include "swarm-code-factory.fullname" .) (int .Values.api.service.port) | quote }}
SCF_RUN_IMAGE: {{ include "swarm-code-factory.image" (dict "ctx" . "wl" .Values.worker) | quote }}
SCF_RUN_K8S_NAMESPACE: {{ .Release.Namespace | quote }}
SCF_RUN_K8S_SERVICE_ACCOUNT: {{ include "swarm-code-factory.runServiceAccountName" . | quote }}
SCF_RUN_K8S_SECRET: {{ include "swarm-code-factory.secretName" . | quote }}
SCF_RUN_TIME_LIMIT: {{ .Values.runs.timeLimitSeconds | quote }}
SCF_RUN_CPUS: {{ .Values.runs.cpus | quote }}
SCF_RUN_MEMORY_MB: {{ .Values.runs.memoryMb | quote }}
{{- if .Values.networkPolicy.enabled }}
{{- with .Values.runs.policyCheckAddress | default (include "swarm-code-factory.runPolicyCheckWeb" .) }}
SCF_RUN_K8S_POLICY_CHECK_ADDRESS: {{ . | quote }}
{{- end }}
{{- end }}
{{- end }}
# Repository mirrors (bare clones holding each run's branch until its pull
# request). The root filesystem is read-only, so they live on the workers'
# worktrees volume, not the app default /var/lib/scf/mirrors.
SCF_REPO_MIRRORS_DIR: "/srv/scf/worktrees/mirrors"
# Run checkouts, one directory each, on the same volume.
SCF_SANDBOX_WORKTREE_ROOT: "/srv/scf/worktrees"
# --- Postgres connection components (password is in the Secret) ---
POSTGRES_HOST: {{ include "swarm-code-factory.postgresHost" . | quote }}
{{- if .Values.postgresql.enabled }}
POSTGRES_PORT: "5432"
POSTGRES_DB: {{ .Values.postgresql.auth.database | quote }}
POSTGRES_USER: {{ .Values.postgresql.auth.username | quote }}
{{- else }}
{{- $db := .Values.externalDatabase }}
POSTGRES_PORT: {{ $db.port | quote }}
POSTGRES_DB: {{ $db.database | quote }}
POSTGRES_USER: {{ $db.user | quote }}
# External Postgres (#405): no password in the URL; libpq reads PGPASSWORD (by
# secretKeyRef on each pod), PGSSLMODE and PGSSLROOTCERT. A SCF_DATABASE_URL
# in the operator Secret overrides this one (envFrom: the Secret comes last).
SCF_DATABASE_URL: {{ printf "postgresql+psycopg://%s@%s:%v/%s" $db.user $db.host $db.port $db.database | quote }}
PGSSLMODE: {{ $db.sslMode | quote }}
{{- if $db.caSecret }}
PGSSLROOTCERT: {{ printf "/etc/scf/db-ca/%s" $db.caKey | quote }}
{{- end }}
{{- end }}
# --- Redis connection components (password is in the Secret) ---
REDIS_HOST: {{ include "swarm-code-factory.redisHost" . | quote }}
{{- if .Values.redis.enabled }}
REDIS_PORT: "6379"
{{- else }}
{{- $r := .Values.externalRedis }}
REDIS_PORT: {{ $r.port | quote }}
# External Redis (#405): SCF inserts SCF_REDIS_PASSWORD, escaped. Celery
# refuses a rediss:// URL without ssl_cert_reqs. The operator Secret's URL wins.
SCF_REDIS_URL: {{ ternary (printf "rediss://%s:%v/0?ssl_cert_reqs=required" $r.host $r.port) (printf "redis://%s:%v/0" $r.host $r.port) $r.tls.enabled | quote }}
{{- end }}
# --- retrieval / reranker (F05) ---
RERANK_ENABLED: {{ .Values.config.rerankEnabled | quote }}
{{- with include "swarm-code-factory.rerankerUrl" . }}
JINA_RERANKER_URL: {{ . | quote }}
{{- end }}
# --- GitHub App (non-secret identifiers; PEM + secrets live in the Secret) ---
GITHUB_APP_ID: {{ .Values.config.githubAppId | quote }}
GITHUB_APP_SLUG: {{ .Values.config.githubAppSlug | quote }}
GITHUB_APP_CLIENT_ID: {{ .Values.config.githubAppClientId | quote }}
{{- with .Values.config.githubApiUrl }}
SCF_GITHUB_API_URL: {{ . | quote }}
{{- end }}
GITHUB_APP_PRIVATE_KEY_PATH: {{ .Values.config.githubAppPrivateKeyPath | quote }}
{{- end -}}
