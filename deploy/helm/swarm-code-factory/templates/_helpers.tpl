{{/*
Common helpers for the SCF chart: names, labels, image refs, env wiring and
the bundled-vs-external datastore guards.
*/}}

{{/* Base name (overridable). */}}
{{- define "swarm-code-factory.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully-qualified release name. */}}
{{- define "swarm-code-factory.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
One key of the `scf:` values block, as a string. Call with (list . "domain").
A values file from before the rename names the block `forge:`; its keys are read
until 0.2.0 and win over the chart defaults (NOTES warns).
*/}}
{{- define "swarm-code-factory.setting" -}}
{{- $ctx := index . 0 -}}
{{- $key := index . 1 -}}
{{- $old := $ctx.Values.forge | default dict -}}
{{- if hasKey $old $key -}}
{{- index $old $key -}}
{{- else -}}
{{- index $ctx.Values.scf $key -}}
{{- end -}}
{{- end -}}

{{/*
A release installed before the rename has objects named after `forge`. Upgrading
it under another name would create new objects beside them: a new, empty specs
claim, and datastore hosts that do not match the bundled Services. Refuse, and
point at values-pre-rename.yaml. lookup sees no cluster under `helm template` or
a client dry run, so this check runs on install and upgrade only.
*/}}
{{- define "swarm-code-factory.validateRename" -}}
{{- if ne (include "swarm-code-factory.name" .) "forge" -}}
{{- $deployments := lookup "apps/v1" "Deployment" .Release.Namespace "" | default dict -}}
{{- range ($deployments.items | default list) -}}
{{- $labels := .metadata.labels | default dict -}}
{{- if and (eq (get $labels "app.kubernetes.io/instance") $.Release.Name) (eq (get $labels "app.kubernetes.io/name") "forge") -}}
{{- fail (printf "release %q was installed before the rename: its objects are forge-*. Upgrade it with -f values-pre-rename.yaml to keep its object names and data (docs/self-hosting/rename-to-swarm-code-factory.md#helm)." $.Release.Name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "swarm-code-factory.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Common (recommended) labels applied to every object. */}}
{{- define "swarm-code-factory.labels" -}}
helm.sh/chart: {{ include "swarm-code-factory.chart" . }}
{{ include "swarm-code-factory.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/part-of: scf
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Immutable selector labels (instance scope). */}}
{{- define "swarm-code-factory.selectorLabels" -}}
app.kubernetes.io/name: {{ include "swarm-code-factory.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/*
Per-workload labels. Call with (dict "ctx" . "component" "api").
Adds the immutable component label (part of the selector) plus the common set.
*/}}
{{- define "swarm-code-factory.componentLabels" -}}
{{- $ctx := .ctx -}}
{{ include "swarm-code-factory.labels" $ctx }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* Per-workload selector labels (immutable subset). */}}
{{- define "swarm-code-factory.componentSelectorLabels" -}}
{{- $ctx := .ctx -}}
{{ include "swarm-code-factory.selectorLabels" $ctx }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/*
Build a workload image ref. Call with (dict "ctx" . "wl" .Values.api).
Prefers an immutable @sha256 digest; falls back to repository:tag (chart
appVersion when tag is empty). Honours a shared image.registry / global registry.
*/}}
{{- define "swarm-code-factory.image" -}}
{{- $ctx := .ctx -}}
{{- $wl := .wl -}}
{{- $registry := "" -}}
{{- if and $ctx.Values.global $ctx.Values.global.imageRegistry -}}
{{- $registry = $ctx.Values.global.imageRegistry -}}
{{- else if and $ctx.Values.image $ctx.Values.image.registry -}}
{{- $registry = $ctx.Values.image.registry -}}
{{- end -}}
{{- $repo := $wl.image.repository -}}
{{- $ref := "" -}}
{{- if $wl.image.digest -}}
{{- $ref = printf "%s@%s" $repo $wl.image.digest -}}
{{- else -}}
{{- $ref = printf "%s:%s" $repo (default $ctx.Chart.AppVersion $wl.image.tag) -}}
{{- end -}}
{{- if $registry -}}
{{- printf "%s/%s" $registry $ref -}}
{{- else -}}
{{- $ref -}}
{{- end -}}
{{- end -}}

{{/* Name of the Secret carrying secret env (created or external). */}}
{{- define "swarm-code-factory.secretName" -}}
{{- if .Values.secrets.create -}}
{{- printf "%s-secret" (include "swarm-code-factory.fullname" .) -}}
{{- else -}}
{{- required "secrets.create is false: secrets.existingSecret must name an existing Secret" .Values.secrets.existingSecret -}}
{{- end -}}
{{- end -}}

{{- define "swarm-code-factory.configMapName" -}}
{{- printf "%s-env" (include "swarm-code-factory.fullname" .) -}}
{{- end -}}

{{- define "swarm-code-factory.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "swarm-code-factory.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* "true" when each agent run is its own Job (#242). */}}
{{- define "swarm-code-factory.runJobs" -}}
{{- if not (and .Values.runs .Values.sandbox.kubernetes) -}}
{{- fail "these values come from an older chart and lack this one's defaults (helm upgrade --reuse-values): use --reset-then-reuse-values, or pass your values file." -}}
{{- end -}}
{{- if eq .Values.runs.executor "kubernetes" -}}true{{- end -}}
{{- end -}}

{{/* host:port of the web app, which run pods wait for their own policy to close; empty without
one, without policies, or where runs.policyCheckAddress names another address. */}}
{{- define "swarm-code-factory.runPolicyCheckWeb" -}}
{{- if and (include "swarm-code-factory.runJobs" .) .Values.networkPolicy.enabled .Values.web.enabled (not .Values.runs.policyCheckAddress) -}}
{{- printf "%s-web:%d" (include "swarm-code-factory.fullname" .) (int .Values.web.service.port) -}}
{{- end -}}
{{- end -}}

{{/* "true" when sandboxes are pods: asked for, or implied by run Jobs, which have no daemon. */}}
{{- define "swarm-code-factory.podSandboxes" -}}
{{- if or (include "swarm-code-factory.runJobs" .) .Values.sandbox.kubernetes.enabled -}}true{{- end -}}
{{- end -}}

{{/* What a run pod runs as: an account of its own, never the workers'. */}}
{{- define "swarm-code-factory.runServiceAccountName" -}}
{{- if .Values.runs.serviceAccountName -}}
{{- if eq .Values.runs.serviceAccountName (include "swarm-code-factory.workerServiceAccountName" .) -}}
{{- fail (printf "runs.serviceAccountName must not be the workers' account %q: run pods would get its right to create Jobs and Secrets. Name an account of their own." .Values.runs.serviceAccountName) -}}
{{- end -}}
{{- .Values.runs.serviceAccountName -}}
{{- else if .Values.serviceAccount.create -}}
{{- printf "%s-run" (include "swarm-code-factory.serviceAccountName" . | trunc 59 | trimSuffix "-") -}}
{{- else -}}
{{- fail "runs.executor=kubernetes with serviceAccount.create=false requires runs.serviceAccountName: a service account of its own for run pods, in the release namespace." -}}
{{- end -}}
{{- end -}}

{{/*
The Celery and Temporal workers' account. With the pod sandbox backend they get one
of their own, which alone may manage sandbox pods; an operator's account
(serviceAccount.create=false) is used as it is.
*/}}
{{- define "swarm-code-factory.workerServiceAccountName" -}}
{{- if and (include "swarm-code-factory.podSandboxes" .) .Values.serviceAccount.create -}}
{{- printf "%s-worker" (include "swarm-code-factory.serviceAccountName" . | trunc 56 | trimSuffix "-") -}}
{{- else -}}
{{- include "swarm-code-factory.serviceAccountName" . -}}
{{- end -}}
{{- end -}}

{{/* The workers' worktrees volume: the claim sandbox pods mount too, else private to the pod. */}}
{{- define "swarm-code-factory.worktreesVolume" -}}
- name: worktrees
  {{- if include "swarm-code-factory.podSandboxes" . }}
  persistentVolumeClaim:
    claimName: {{ .Values.sandbox.kubernetes.worktreeClaim }}
  {{- else }}
  emptyDir: {}
  {{- end }}
{{- end -}}

{{- define "swarm-code-factory.validateSandbox" -}}
{{- $k := .Values.sandbox.kubernetes -}}
{{- if and (include "swarm-code-factory.runJobs" .) (not $k.worktreeClaim) -}}
{{- fail (printf "each agent run is a Job (runs.executor=kubernetes, the default), which requires sandbox.kubernetes.worktreeClaim: a ReadWriteMany claim of that name over the same storage, in the release namespace and in %s (docs/self-hosting/kubernetes.md#before-you-install-storage-for-runs). Set runs.executor=inline to run agents inside the worker pods instead." $k.namespace) -}}
{{- end -}}
{{- if and $k.enabled (not $k.worktreeClaim) -}}
{{- fail (printf "sandbox.kubernetes.enabled=true requires sandbox.kubernetes.worktreeClaim: a ReadWriteMany claim of that name over the same storage, in the release namespace and in %s (docs/self-hosting/kubernetes.md#sandbox-pods)." $k.namespace) -}}
{{- end -}}
{{- end -}}

{{/*
The cluster API as egress rules for run pods: runs.egress.clusterApi, else the addresses
the cluster itself publishes. `helm template` sees no cluster, so there it must be set.
*/}}
{{- define "swarm-code-factory.clusterApiEgress" -}}
{{- $rules := list -}}
{{- range .Values.runs.egress.clusterApi -}}
{{- $rules = append $rules (dict "to" (list (dict "ipBlock" (dict "cidr" .cidr))) "ports" (list (dict "protocol" "TCP" "port" (int .port)))) -}}
{{- end -}}
{{- if not $rules -}}
{{- range (lookup "v1" "Endpoints" "default" "kubernetes" | default dict).subsets | default list -}}
{{- $to := list -}}
{{- range .addresses -}}
{{- $to = append $to (dict "ipBlock" (dict "cidr" (printf "%s/%s" .ip (ternary "128" "32" (contains ":" .ip))))) -}}
{{- end -}}
{{- range .ports -}}
{{- $rules = append $rules (dict "to" $to "ports" (list (dict "protocol" "TCP" "port" (int .port)))) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $rules -}}
{{- fail "run pods create their sandbox pods, so their NetworkPolicy must name the cluster API and none was found: set runs.egress.clusterApi, for example [{cidr: 10.0.0.1/32, port: 6443}], from `kubectl -n default get endpoints kubernetes`. It is found by itself when Helm renders against the cluster." -}}
{{- end -}}
{{- with $rules -}}{{- toYaml . -}}{{- end -}}{{/* helm lint goes on after a fail */}}
{{- end -}}

{{/* image pull secrets block (global). */}}
{{- define "swarm-code-factory.imagePullSecrets" -}}
{{- if and .Values.global .Values.global.imagePullSecrets -}}
imagePullSecrets:
{{ toYaml .Values.global.imagePullSecrets | indent 2 }}
{{- end -}}
{{- end -}}

{{/*
Pod-template annotations summing the env a pod reads at start. envFrom is not
re-read, so a changed ConfigMap (or chart-created Secret) must change the pod
template for `helm upgrade` to roll it; the engine workloads must roll together.
*/}}
{{- define "swarm-code-factory.envChecksums" -}}
checksum/config: {{ include "swarm-code-factory.configEnv" . | sha256sum }}
{{- if .Values.secrets.create }}
{{- /* The Secret is secrets.data plus URLs built from it and from ConfigMap values. */}}
checksum/secret: {{ toYaml .Values.secrets.data | sha256sum }}
{{- end }}
{{- end -}}

{{/*
Explicit env of the engine workloads (temporal.enabled): the codec key by a
required secretKeyRef. The chart cannot read an existingSecret, so a Secret
without the key must stop the pod from starting rather than let the process run
without the codec (payloads to Temporal unencrypted and unredacted).
*/}}
{{- define "swarm-code-factory.codecKeyEnv" -}}
- name: TEMPORAL_CODEC_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "swarm-code-factory.secretName" . }}
      key: TEMPORAL_CODEC_KEY
      optional: false
{{- end -}}

{{/* The codec key alone, as an env block. shortcut: kept for the beat Deployment in
     open PR #412, which includes it; switch that to podEnv and delete this. */}}
{{- define "swarm-code-factory.engineEnv" -}}
env:
  {{- include "swarm-code-factory.codecKeyEnv" . | nindent 2 }}
{{- end -}}

{{/*
The external datastores' passwords (#405), by secretKeyRef so the operator's
secret manager fills them and no URL carries them: PGPASSWORD (libpq reads it)
and SCF_REDIS_PASSWORD (SCF escapes it into the Redis URL). Optional, so an
operator Secret that still carries full URLs, which win, keeps working.
*/}}
{{- define "swarm-code-factory.datastoreEnv" -}}
{{- if not .Values.postgresql.enabled }}
- name: PGPASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalDatabase.existingSecret | default (include "swarm-code-factory.secretName" .) }}
      key: {{ .Values.externalDatabase.passwordKey }}
      optional: true
{{- end }}
{{- if not .Values.redis.enabled }}
- name: SCF_REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalRedis.existingSecret | default (include "swarm-code-factory.secretName" .) }}
      key: {{ .Values.externalRedis.passwordKey }}
      optional: true
{{- end }}
{{- end -}}

{{/*
The env block of a pod that talks to the datastores: datastoreEnv, plus the codec
key when engine is true and temporal.enabled, plus the /metrics port when metrics is
true and the ServiceMonitor is on. Call with (dict "ctx" . "engine" true). Renders
nothing when there is nothing to set.
*/}}
{{- define "swarm-code-factory.podEnv" -}}
{{- $items := include "swarm-code-factory.datastoreEnv" .ctx -}}
{{- if and .engine .ctx.Values.temporal.enabled -}}
{{- $items = printf "%s\n%s" $items (include "swarm-code-factory.codecKeyEnv" .ctx) -}}
{{- end -}}
{{- if and .metrics .ctx.Values.metrics.serviceMonitor.enabled -}}
{{- $items = printf "%s\n%s" $items "- name: OBS_ENABLED\n  value: \"true\"\n- name: SCF_METRICS_PORT\n  value: \"9100\"" -}}
{{- end -}}
{{- with trim $items }}
env:
  {{- . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* The external Postgres CA bundle (externalDatabase.caSecret), as PGSSLROOTCERT reads it. */}}
{{- define "swarm-code-factory.dbCaVolumeMount" -}}
{{- if and (not .Values.postgresql.enabled) .Values.externalDatabase.caSecret }}
- name: db-ca
  mountPath: /etc/scf/db-ca
  readOnly: true
{{- end }}
{{- end -}}

{{- define "swarm-code-factory.dbCaVolume" -}}
{{- if and (not .Values.postgresql.enabled) .Values.externalDatabase.caSecret }}
- name: db-ca
  secret:
    secretName: {{ .Values.externalDatabase.caSecret }}
    items:
      - key: {{ .Values.externalDatabase.caKey }}
        path: {{ .Values.externalDatabase.caKey }}
{{- end }}
{{- end -}}

{{/*
envFrom block shared by every workload + hook: non-secret ConfigMap then Secret.
*/}}
{{- define "swarm-code-factory.envFrom" -}}
- configMapRef:
    name: {{ include "swarm-code-factory.configMapName" . }}
- secretRef:
    name: {{ include "swarm-code-factory.secretName" . }}
{{- end -}}

{{/* ----------------------------------------------------------------------- */}}
{{/* Datastore bundled-XOR-external guards (fail fast at template time).      */}}
{{/* ----------------------------------------------------------------------- */}}

{{- define "swarm-code-factory.validateDatastores" -}}
{{- $pgBundled := .Values.postgresql.enabled -}}
{{- $pgExternal := and .Values.externalDatabase .Values.externalDatabase.host -}}
{{- if and $pgBundled $pgExternal -}}
{{- fail "Configure either bundled or external postgres, not both: set postgresql.enabled=false when externalDatabase.host is set. The bundled one is for evaluation only; production uses managed datastores (docs/self-hosting/kubernetes.md#managed-datastores)." -}}
{{- end -}}
{{- if and (not $pgBundled) (not $pgExternal) -}}
{{- fail "Configure either bundled or external postgres, not neither: set postgresql.enabled=true or externalDatabase.host." -}}
{{- end -}}
{{- $redisBundled := .Values.redis.enabled -}}
{{- $redisExternal := and .Values.externalRedis .Values.externalRedis.host -}}
{{- if and $redisBundled $redisExternal -}}
{{- fail "Configure either bundled or external redis, not both: set redis.enabled=false when externalRedis.host is set. The bundled one is for evaluation only; production uses managed datastores (docs/self-hosting/kubernetes.md#managed-datastores)." -}}
{{- end -}}
{{- if and (not $redisBundled) (not $redisExternal) -}}
{{- fail "Configure either bundled or external redis, not neither: set redis.enabled=true or externalRedis.host." -}}
{{- end -}}
{{- end -}}

{{/*
secrets.data with the deprecated SECRET_KEY input (accepted for one release)
written under its canonical name SCF_SECRET_KEY, as YAML. An explicit
SECRET_KEY wins over the SCF_SECRET_KEY placeholder default: only an operator
sets it. Likewise a key under the deprecated "FORGE_" prefix (#595, removed in
0.2.0) is written under its SCF_ name and wins over that name's default.
*/}}
{{- define "swarm-code-factory.secretData" -}}
{{- $in := .Values.secrets.data | default dict -}}
{{- $out := omit $in "SECRET_KEY" -}}
{{- with get $in "SECRET_KEY" -}}
{{- $_ := set $out "SCF_SECRET_KEY" . -}}
{{- end -}}
{{- range $key, $val := $in -}}
{{- if hasPrefix "FORGE_" $key -}}
{{- $out = omit $out $key -}}
{{- $_ := set $out (printf "SCF_%s" (trimPrefix "FORGE_" $key)) $val -}}
{{- end -}}
{{- end -}}
{{- toYaml $out -}}
{{- end -}}

{{/*
Validate the secret surface. When the chart creates the Secret, the boot-critical
keys must be non-empty (mirrors F37 fail-closed). When using an existingSecret,
its name is required (and the same keys are the operator's responsibility).
*/}}
{{- define "swarm-code-factory.validateSecrets" -}}
{{- if .Values.secrets.create -}}
{{- $data := include "swarm-code-factory.secretData" . | fromYaml -}}
{{- /* The BYOK model key (SCF_MODEL_API_KEY) is intentionally NOT here: the
       worker/api boot fine without it (agent runs then fail), so it is
       optional, not fail-closed. */ -}}
{{- range $key := (list "SCF_SECRET_KEY" "AUTH_SECRET" "SCF_VAULT_KEYS" "API_KEY_PEPPER" "INTERNAL_SERVICE_TOKEN") -}}
{{- if not (get $data $key) -}}
{{- fail (printf "secrets.data.%s is required (api/worker fail closed without it — F37). Generate one (e.g. openssl rand -hex 32) and pass it via --set or a values file." $key) -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- $_ := required "secrets.create is false: secrets.existingSecret must name an existing Secret carrying the boot-critical keys (F37)." .Values.secrets.existingSecret -}}
{{- end -}}
{{- end -}}

{{/*
Validate ingress/TLS coherence: TLS on requires either cert-manager or a TLS
secret name.
*/}}
{{- define "swarm-code-factory.validateIngress" -}}
{{- if and .Values.ingress.enabled .Values.ingress.tls.enabled -}}
{{- $cm := .Values.ingress.tls.certManager -}}
{{- if and (not (and $cm $cm.enabled)) (not .Values.ingress.tls.secretName) -}}
{{- fail "ingress.tls.enabled=true requires either ingress.tls.certManager.enabled=true or ingress.tls.secretName." -}}
{{- end -}}
{{- end -}}
{{- if .Values.ingress.enabled -}}
{{- $gw := .Values.ingress.gateway -}}
{{- if eq .Values.ingress.api "gateway" -}}
{{- if and (not $gw.create) (not $gw.parentRefs) -}}
{{- fail "ingress.api=gateway needs a Gateway to attach to: set ingress.gateway.parentRefs, or ingress.gateway.create=true with ingress.gateway.gatewayClassName." -}}
{{- end -}}
{{- if and $gw.create (not $gw.gatewayClassName) -}}
{{- fail "ingress.gateway.create=true requires ingress.gateway.gatewayClassName." -}}
{{- end -}}
{{- else if and (ne .Values.ingress.className "nginx") (not .Values.ingress.stripPrefixAnnotations) -}}
{{- range .Values.ingress.routes -}}
{{- if .stripPrefix -}}
{{- fail (printf "ingress.routes %s strips its prefix, which a classic Ingress can do portably only on nginx. For ingress.className=%q set ingress.stripPrefixAnnotations to your controller's prefix-strip annotations, or use ingress.api=gateway." .path $.Values.ingress.className) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The NetworkPolicy peers allowed to reach web and api from the edge:
networkPolicy.edgeFrom, else the namespace in
networkPolicy.ingressControllerNamespaceSelector, else ingress-nginx for a classic
nginx Ingress. Any other edge (a Gateway data plane, a cloud load balancer,
another controller) has no safe default, so it must be named.
*/}}
{{- define "swarm-code-factory.edgePeers" -}}
{{- $np := .Values.networkPolicy -}}
{{- if $np.edgeFrom -}}
{{- toYaml $np.edgeFrom -}}
{{- else if $np.ingressControllerNamespaceSelector -}}
- namespaceSelector:
    matchLabels:
      {{- toYaml $np.ingressControllerNamespaceSelector | nindent 6 }}
{{- else if and (eq .Values.ingress.api "ingress") (eq .Values.ingress.className "nginx") -}}
- namespaceSelector:
    matchLabels:
      kubernetes.io/metadata.name: ingress-nginx
{{- else -}}
{{- fail (printf "networkPolicy.edgeFrom (NetworkPolicy peers) or networkPolicy.ingressControllerNamespaceSelector is required with ingress.api=%s and className %q: name where your edge's traffic comes from (the Gateway data-plane namespace, or the load balancer's source ranges as ipBlock)." .Values.ingress.api .Values.ingress.className) -}}
{{- end -}}
{{- end -}}

{{/* The Temporal frontend: the evaluation dev engine's Service, else temporal.host. */}}
{{- define "swarm-code-factory.temporalHost" -}}
{{- if .Values.temporal.dev.enabled -}}
{{- printf "%s-temporal-dev:7233" (include "swarm-code-factory.fullname" .) -}}
{{- else -}}
{{- .Values.temporal.host -}}
{{- end -}}
{{- end -}}

{{/*
Validate the durable engine: enabling it needs a frontend, either external or the
evaluation dev engine and never both, and a chart-created Secret needs the codec
key (an existingSecret must carry it; that is the operator's responsibility).
*/}}
{{- define "swarm-code-factory.validateTemporal" -}}
{{- $dev := .Values.temporal.dev.enabled -}}
{{- if and $dev .Values.temporal.host -}}
{{- fail "temporal.dev.enabled runs an evaluation Temporal in the release and cannot be combined with temporal.host. The production profile (values-production.yaml) sets temporal.host: production uses Temporal Cloud or a Temporal cluster, never the dev engine." -}}
{{- end -}}
{{- if and $dev (not .Values.temporal.enabled) -}}
{{- fail "temporal.dev.enabled=true needs temporal.enabled=true: the dev engine only serves the durable engine." -}}
{{- end -}}
{{- if .Values.temporal.enabled -}}
{{- $_ := required "temporal.enabled=true requires temporal.host (the host:port of Temporal Cloud or a Temporal cluster), or temporal.dev.enabled=true for an evaluation engine in the release." (include "swarm-code-factory.temporalHost" .) -}}
{{- if and .Values.secrets.create (not (get (.Values.secrets.data | default dict) "TEMPORAL_CODEC_KEY")) -}}
{{- fail "temporal.enabled=true requires secrets.data.TEMPORAL_CODEC_KEY (workflow payloads are encrypted with it). Generate one (e.g. openssl rand -hex 32) and pass it via --set or a values file." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* The spec-store claim: the operator's existingClaim or the chart's own. */}}
{{- define "swarm-code-factory.specsClaimName" -}}
{{- .Values.specs.persistence.existingClaim | default (printf "%s-specs" (include "swarm-code-factory.fullname" .)) -}}
{{- end -}}

{{/*
A ReadWriteOnce spec store attaches to one node, so every pod that mounts it
must be a single replica: refuse any mounting workload that can scale past one.
*/}}
{{- define "swarm-code-factory.validateSpecStore" -}}
{{- if eq .Values.specs.persistence.accessMode "ReadWriteOnce" -}}
{{- $multi := list -}}
{{- range $name, $wl := dict "api" .Values.api "worker" .Values.worker "mcpGateway" .Values.mcpGateway -}}
{{- $keda := and $wl.keda $wl.keda.enabled (gt (int $wl.keda.maxReplicaCount) 1) -}}
{{- $hpa := and $wl.autoscaling.enabled (gt (int $wl.autoscaling.maxReplicas) 1) -}}
{{- if and $wl.enabled (or (gt (int $wl.replicaCount) 1) $hpa $keda) -}}
{{- $multi = append $multi $name -}}
{{- end -}}
{{- end -}}
{{- if and .Values.temporal.enabled (gt (int .Values.temporal.worker.replicaCount) 1) -}}
{{- $multi = append $multi "temporal.worker" -}}
{{- end -}}
{{- if $multi -}}
{{- fail (printf "specs.persistence.accessMode=ReadWriteOnce mounts on one node only, but %s can run more than one replica. Use ReadWriteMany (EFS, Filestore, Azure Files or an NFS provisioner) or run each of them as a single replica with autoscaling off." (join ", " $multi)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Until this release the bundled datastores were Bitnami subcharts. Upgrading such a
release in place would delete the MinIO claim, and start Postgres and Redis on data
their images cannot read. Refuse until the operator has moved the data; a Postgres
that already ran on the pgvector image keeps its claim and needs no step. lookup sees
no cluster under `helm template` or a client dry run.
*/}}
{{- define "swarm-code-factory.validateBitnamiUpgrade" -}}
{{- $todo := list -}}
{{- $sts := lookup "apps/v1" "StatefulSet" .Release.Namespace (printf "%s-postgresql" .Release.Name) | default dict -}}
{{- if and .Values.postgresql.enabled (contains "bitnami" (dig "spec" "template" "spec" "containers" list $sts | first | default dict | dig "image" "")) -}}
{{- $todo = append $todo (printf "dump the database and delete StatefulSet %s-postgresql" .Release.Name) -}}
{{- end -}}
{{- $sts = lookup "apps/v1" "StatefulSet" .Release.Namespace (printf "%s-redis-master" .Release.Name) | default dict -}}
{{- if and .Values.redis.enabled (hasPrefix "redis-" (dig "metadata" "labels" "helm.sh/chart" "" $sts)) -}}
{{- $todo = append $todo (printf "let the queues drain and delete StatefulSet %s-redis-master" .Release.Name) -}}
{{- end -}}
{{- $pvc := lookup "v1" "PersistentVolumeClaim" .Release.Namespace (printf "%s-minio" .Release.Name) | default dict -}}
{{- if and $pvc (hasPrefix "minio-" (dig "metadata" "labels" "helm.sh/chart" "" $pvc)) (ne "keep" (dig "metadata" "annotations" "helm.sh/resource-policy" "" $pvc)) -}}
{{- $todo = append $todo (printf "annotate PersistentVolumeClaim %s-minio with helm.sh/resource-policy=keep, or the upgrade deletes it" .Release.Name) -}}
{{- end -}}
{{- if $todo -}}
{{- fail (printf "release %q still has the Bitnami datastores this chart no longer ships. First %s. Steps: docs/self-hosting/upgrade.md#the-charts-bitnami-datastores-382" .Release.Name (join "; " $todo)) -}}
{{- end -}}
{{- end -}}

{{/*
Labels of a bundled datastore: its own app.kubernetes.io/name, which the selectors
and the datastore NetworkPolicy use. Call with (dict "ctx" . "name" "redis"
"component" "master").
*/}}
{{- define "swarm-code-factory.datastoreSelectorLabels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "swarm-code-factory.datastoreLabels" -}}
{{ include "swarm-code-factory.datastoreSelectorLabels" . }}
helm.sh/chart: {{ include "swarm-code-factory.chart" .ctx }}
app.kubernetes.io/version: {{ .ctx.Chart.AppVersion | quote }}
app.kubernetes.io/part-of: scf
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
{{- end -}}

{{/* A bundled datastore's claim spec. Call with (dict "ctx" . "persistence" {size, storageClass}). */}}
{{- define "swarm-code-factory.datastoreClaim" -}}
accessModes: [ReadWriteOnce]
{{- with .persistence.storageClass | default .ctx.Values.global.storageClass }}
storageClassName: {{ . | quote }}
{{- end }}
resources:
  requests:
    storage: {{ .persistence.size }}
{{- end -}}

{{/*
A bundled datastore's image: third-party, so never under image.registry, only a
mirror's global.imageRegistry. Call with (dict "ctx" . "image" .Values.redis.image).
*/}}
{{- define "swarm-code-factory.datastoreImage" -}}
{{- $img := .image -}}
{{ .ctx.Values.global.imageRegistry | default $img.registry }}/{{ $img.repository }}:{{ $img.tag }}{{ with $img.digest }}@{{ . }}{{ end }}
{{- end -}}

{{/* Run all validations once, from a single included template. */}}
{{- define "swarm-code-factory.validate" -}}
{{- include "swarm-code-factory.validateDatastores" . -}}
{{- include "swarm-code-factory.validateSecrets" . -}}
{{- include "swarm-code-factory.validateIngress" . -}}
{{- include "swarm-code-factory.validateTemporal" . -}}
{{- include "swarm-code-factory.validateSpecStore" . -}}
{{- include "swarm-code-factory.validateSandbox" . -}}
{{- include "swarm-code-factory.validateRename" . -}}
{{- include "swarm-code-factory.validateBitnamiUpgrade" . -}}
{{- include "swarm-code-factory.validateScriptedAgent" . -}}
{{- end -}}

{{/* Canned agent output is for evaluation; an external database marks a real install. */}}
{{- define "swarm-code-factory.validateScriptedAgent" -}}
{{- if and (eq (include "swarm-code-factory.setting" (list . "allowScriptedAgent")) "true") (not .Values.postgresql.enabled) -}}
{{- fail "scf.allowScriptedAgent=true is for evaluation only: agent runs would give canned output and change nothing. Set a model key (secrets.data.SCF_MODEL_API_KEY, or in secrets.existingSecret) instead." -}}
{{- end -}}
{{- end -}}

{{/* Non-secret Postgres connection host (bundled service or external host). */}}
{{- define "swarm-code-factory.postgresHost" -}}
{{- if .Values.postgresql.enabled -}}
{{- printf "%s-postgresql" .Release.Name -}}
{{- else -}}
{{- .Values.externalDatabase.host -}}
{{- end -}}
{{- end -}}

{{- define "swarm-code-factory.redisHost" -}}
{{- if .Values.redis.enabled -}}
{{- printf "%s-redis-master" .Release.Name -}}
{{- else -}}
{{- .Values.externalRedis.host -}}
{{- end -}}
{{- end -}}

{{- define "swarm-code-factory.publicUrl" -}}
{{- default (printf "https://%s" (include "swarm-code-factory.setting" (list . "domain"))) (include "swarm-code-factory.setting" (list . "publicUrl")) -}}
{{- end -}}

{{- define "swarm-code-factory.rerankerUrl" -}}
{{- if .Values.reranker.enabled -}}
{{- printf "http://%s-reranker:%d" (include "swarm-code-factory.fullname" .) (int .Values.reranker.port) -}}
{{- else if .Values.reranker.external.url -}}
{{- .Values.reranker.external.url -}}
{{- end -}}
{{- end -}}
