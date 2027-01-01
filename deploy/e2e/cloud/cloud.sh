#!/usr/bin/env bash
# A local stand-in for one cloud at a time: installs the chart the way
# docs/self-hosting/kubernetes.md says to on EKS, AKS or GKE, and checks it.
#
#   deploy/e2e/cloud/cloud.sh up    aws|azure|gcp   # create, install; leaves it running
#   deploy/e2e/cloud/cloud.sh upgrade aws|azure|gcp # the chart again, after a change to it
#   deploy/e2e/cloud/cloud.sh check aws|azure|gcp
#   deploy/e2e/cloud/cloud.sh down  aws|azure|gcp
#   deploy/e2e/cloud/cloud.sh all                   # each in turn: up, check, down
#
# What it stands in for, and what it cannot show: docs/self-hosting/testing-installs.md.
# Needs docker, kind, kubectl, helm >= 3.14, openssl and the images of `make build-images`.
# It uses a kubeconfig of its own and never touches ~/.kube/config.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
CHART=$ROOT/deploy/helm/swarm-code-factory
VERSION=$(sed -n 's/^appVersion: *"\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$CHART/Chart.yaml")
STATE_ROOT=${SCF_CLOUD_STATE:-$HOME/.cache/scf-local-cloud}
DOMAIN=scf.example.com
TEMPORAL_HOST=scf-temporal.managed.example.com
ENVOY_GATEWAY=v1.10.1 CERT_MANAGER=v1.22.0 KEDA=2.21.2 METRICS_SERVER=3.14.0
SERVICE_MONITOR_CRD=https://raw.githubusercontent.com/prometheus-operator/prometheus-operator/v0.96.0/example/prometheus-operator-crd/monitoring.coreos.com_servicemonitors.yaml

say() { printf '\n== %s\n' "$*"; }
die() { echo "error: $*" >&2; exit 1; }
# A value from the cloud's example file, so that the stand-ins take its names unchanged.
example() { sed -n "/^$1:/,/^[a-z]/s/^  $2: *\([^ #]*\).*/\1/p" "$VALUES"; }

settings() {
  CLOUD=$1
  # Node pods come from POD_CIDR; the first node gets its first block, and the gateway's
  # proxies are pinned there. That makes them the load balancer of the file's `edgeFrom`.
  NODE_MASK=24 SUBNET=10.99.0.0/24 DB_IP=10.99.0.3 REDIS_IP=10.99.0.4 DB_SSL=verify-full
  case $CLOUD in
    aws)   VALUES=$CHART/examples/values-eks.yaml POD_CIDR=10.244.0.0/16 ;;
    azure) VALUES=$CHART/examples/values-aks.yaml POD_CIDR=10.225.0.0/16 ;;
    gcp)   VALUES=$CHART/examples/values-gke.yaml POD_CIDR=130.211.0.0/16 NODE_MASK=22
           SUBNET=10.10.0.0/24 DB_IP=10.10.0.3 REDIS_IP=10.10.0.4 DB_SSL=verify-ca ;;
    *) die "unknown cloud '$CLOUD': aws, azure or gcp" ;;
  esac
  NAME=scf-cloud-$CLOUD
  STATE=$STATE_ROOT/$CLOUD
  export KUBECONFIG=$STATE/kubeconfig KIND_EXPERIMENTAL_DOCKER_NETWORK=$NAME
  DB_HOST=$(example externalDatabase host)
  REDIS_HOST=$(example externalRedis host)
  CLASS=$(sed -n 's/^ *gatewayClassName: *//p' "$VALUES")
  STORAGE=$(sed -n 's/^ *storageClass: *//p' "$VALUES")
}

certificate() { # name, host: signed by the stand-in for the clouds' public authorities
  local san="DNS:$2"
  [[ $2 =~ ^[0-9.]+$ ]] && san="IP:$2"
  openssl req -newkey rsa:2048 -nodes -subj "/CN=$1" -keyout "$STATE/$1.key" -out "$STATE/$1.csr" 2>/dev/null
  openssl x509 -req -in "$STATE/$1.csr" -CA "$STATE/ca.crt" -CAkey "$STATE/ca.key" -CAcreateserial \
    -days 30 -extfile <(printf 'subjectAltName=%s\nauthorityKeyIdentifier=keyid\n' "$san") -out "$STATE/$1.crt" 2>/dev/null
}

managed_services() {
  say "managed Postgres, Redis and Temporal, outside the cluster"
  docker network create --subnet "$SUBNET" "$NAME" >/dev/null
  local pg=pgvector/pgvector:pg16 redis=redis:7.4-alpine
  # TLS only, and an application user that is no superuser, as the clouds have it.
  printf 'local all all trust\nhostssl all all all scram-sha-256\n' > "$STATE/pg_hba.conf"
  cat > "$STATE/init.sql" <<SQL
CREATE ROLE scf LOGIN PASSWORD '$PG_PASSWORD';
CREATE DATABASE scf OWNER scf;
\c scf
CREATE EXTENSION vector;
SQL
  docker create --name "$NAME-postgres" --network "$NAME" --ip "$DB_IP" --network-alias "$DB_HOST" \
    -e POSTGRES_PASSWORD="$(openssl rand -hex 16)" --entrypoint bash "$pg" -c \
    'chown postgres /tls/* && chmod 600 /tls/*.key && exec docker-entrypoint.sh postgres -c ssl=on \
     -c ssl_cert_file=/tls/postgres.crt -c ssl_key_file=/tls/postgres.key -c hba_file=/tls/pg_hba.conf' >/dev/null
  docker create --name "$NAME-redis" --network "$NAME" --ip "$REDIS_IP" --network-alias "$REDIS_HOST" \
    --entrypoint sh "$redis" -c 'chown redis /tls/* && exec docker-entrypoint.sh redis-server /tls/redis.conf' >/dev/null
  {
    echo "requirepass $REDIS_PASSWORD"
    case $CLOUD in   # the ports each service really listens on
      aws)   echo "port 0"; echo "tls-port 6379" ;;
      azure) echo "port 0"; echo "tls-port 6380" ;;
      gcp)   echo "port 6379" ;;
    esac
    [ "$CLOUD" = gcp ] || printf '%s\n' "tls-cert-file /tls/redis.crt" "tls-key-file /tls/redis.key" "tls-auth-clients no"
  } > "$STATE/redis.conf"
  mkdir -p "$STATE/pg" "$STATE/rd"
  cp "$STATE"/postgres.{crt,key} "$STATE/pg_hba.conf" "$STATE/pg/"
  cp "$STATE"/redis.{crt,key,conf} "$STATE/rd/"
  docker cp -q "$STATE/pg" "$NAME-postgres:/tls"
  docker cp -q "$STATE/init.sql" "$NAME-postgres:/docker-entrypoint-initdb.d/init.sql"
  docker cp -q "$STATE/rd" "$NAME-redis:/tls"
  docker start "$NAME-postgres" "$NAME-redis" >/dev/null
  docker run -d --name "$NAME-temporal" --network "$NAME" --network-alias "$TEMPORAL_HOST" \
    temporalio/temporal:1.10.1 server start-dev --ip 0.0.0.0 --headless --namespace scf >/dev/null
}

images() {
  # The clouds' Redis certificates chain to public authorities, which the images already
  # trust. Here the stand-in authority takes their place in the images' own bundle.
  say "images"
  local name user
  for name in api worker web mcp-gateway; do
    user=$(docker image inspect -f '{{.Config.User}}' "swarm-code-factory/$name:$VERSION")
    printf 'FROM swarm-code-factory/%s:%s\nUSER 0\nCOPY ca.crt /tmp/ca.crt\nRUN mkdir -p /etc/ssl/certs && cat /tmp/ca.crt >> /etc/ssl/certs/ca-certificates.crt\nUSER %s\n' \
      "$name" "$VERSION" "${user:-0}" > "$STATE/Dockerfile"
    docker build -q -t "scf-cloud/$name:$VERSION" -f "$STATE/Dockerfile" "$STATE" >/dev/null
    # One platform per archive: kubernetes-sigs/kind#3795.
    docker save --platform "linux/$(docker version -f '{{.Server.Arch}}')" -o "$STATE/image.tar" "scf-cloud/$name:$VERSION"
    kind load image-archive -q --name "$NAME" "$STATE/image.tar"
    rm "$STATE/image.tar"
  done
}

cluster() {
  say "cluster of three nodes"
  mkdir -p "$STATE/shared"
  {
    cat <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking: {podSubnet: $POD_CIDR}
kubeadmConfigPatches:
  - |
    kind: ClusterConfiguration
    controllerManager: {extraArgs: [{name: node-cidr-mask-size, value: "$NODE_MASK"}]}
nodes:
YAML
    for role in control-plane worker worker; do
      echo "  - {role: $role, extraMounts: [{hostPath: $STATE/shared, containerPath: /shared}]}"
    done
  } > "$STATE/kind.yaml"
  kind create cluster -q --name "$NAME" --config "$STATE/kind.yaml" --wait 3m
  # One directory of all three nodes: the cloud's ReadWriteMany class.
  kubectl -n local-path-storage patch configmap local-path-config --type merge \
    -p '{"data":{"config.json":"{\"sharedFileSystemPath\":\"/shared\"}"}}' >/dev/null
  kubectl -n local-path-storage rollout restart deploy/local-path-provisioner >/dev/null
  kubectl apply -f - >/dev/null <<YAML
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata: {name: $STORAGE}
provisioner: rancher.io/local-path
YAML
}

addons() {
  say "gateway, certificates, KEDA, metrics server"
  helm install eg oci://docker.io/envoyproxy/gateway-helm --version "$ENVOY_GATEWAY" \
    -n envoy-gateway-system --create-namespace --wait --timeout 5m >/dev/null
  kubectl apply -f - >/dev/null <<YAML
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyProxy
metadata: {name: edge, namespace: envoy-gateway-system}
spec:
  provider:
    type: Kubernetes
    kubernetes:
      envoyService: {type: ClusterIP}
      envoyDeployment:
        pod:
          nodeSelector: {node-role.kubernetes.io/control-plane: ""}
          tolerations: [{key: node-role.kubernetes.io/control-plane, operator: Exists}]
---
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata: {name: $CLASS}
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
  parametersRef: {group: gateway.envoyproxy.io, kind: EnvoyProxy, name: edge, namespace: envoy-gateway-system}
YAML
  if [ "$CLOUD" != gcp ]; then   # the GKE file brings its own TLS secret
    helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version "$CERT_MANAGER" \
      -n cert-manager --create-namespace --set crds.enabled=true --set config.gatewayAPI.enabled=true \
      --set config.enableGatewayAPI=true --wait --timeout 5m >/dev/null
    kubectl -n cert-manager create secret tls ca --cert="$STATE/ca.crt" --key="$STATE/ca.key" >/dev/null
    kubectl apply -f - >/dev/null <<YAML
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: {name: letsencrypt-prod}
spec: {ca: {secretName: ca}}
YAML
  fi
  kubectl create namespace keda >/dev/null
  kubectl -n keda create secret generic ca --from-file=ca.crt="$STATE/ca.crt" >/dev/null
  helm install keda keda --repo https://kedacore.github.io/charts --version "$KEDA" -n keda \
    --set 'volumes.keda.extraVolumes[0].name=ca,volumes.keda.extraVolumes[0].secret.secretName=ca' \
    --set 'volumes.keda.extraVolumeMounts[0].name=ca,volumes.keda.extraVolumeMounts[0].mountPath=/custom/ca' \
    --wait --timeout 5m >/dev/null
  helm install metrics-server metrics-server --repo https://kubernetes-sigs.github.io/metrics-server \
    --version "$METRICS_SERVER" -n kube-system --set 'args={--kubelet-insecure-tls}' --wait --timeout 5m >/dev/null
  kubectl apply --server-side -f "$SERVICE_MONITOR_CRD" >/dev/null
}

prepare() { # docs/self-hosting/kubernetes.md, "Before you install"
  say "namespaces, checkouts claim and secrets"
  docker exec "$NAME-control-plane" sh -c 'mkdir -p /shared/worktrees && chmod 777 /shared/worktrees'
  kubectl create namespace scf >/dev/null
  kubectl create namespace scf-sandbox >/dev/null
  kubectl label namespace scf-sandbox pod-security.kubernetes.io/enforce=restricted >/dev/null
  for ns in scf scf-sandbox; do
    kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: PersistentVolume
metadata: {name: worktrees-$ns}
spec:
  accessModes: [ReadWriteMany]
  capacity: {storage: 1Gi}
  storageClassName: ""
  hostPath: {path: /shared/worktrees}
  claimRef: {namespace: $ns, name: scf-worktrees}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: scf-worktrees, namespace: $ns}
spec:
  accessModes: [ReadWriteMany]
  storageClassName: ""
  volumeName: worktrees-$ns
  resources: {requests: {storage: 1Gi}}
YAML
  done
  local keys=()
  for key in SCF_SECRET_KEY AUTH_SECRET API_KEY_PEPPER INTERNAL_SERVICE_TOKEN TEMPORAL_CODEC_KEY; do
    keys+=("--from-literal=$key=$(openssl rand -hex 32)")
  done
  kubectl -n scf create secret generic scf-external "${keys[@]}" \
    --from-literal=SCF_VAULT_KEYS="1:$(openssl rand -base64 32)" \
    --from-literal=POSTGRES_PASSWORD="$PG_PASSWORD" --from-literal=REDIS_PASSWORD="$REDIS_PASSWORD" >/dev/null
  kubectl -n scf create secret generic scf-db-ca --from-file=ca.crt="$STATE/ca.crt" >/dev/null
  [ "$CLOUD" != gcp ] || kubectl -n scf create secret tls scf-tls --cert="$STATE/edge.crt" --key="$STATE/edge.key" >/dev/null
  # Only what an operator must set anyway: images, the claim, and the database's authority.
  cat > "$STATE/operator.yaml" <<YAML
image: {registry: scf-cloud, pullPolicy: Never}
api: {image: {tag: "$VERSION", digest: ""}}
worker: {image: {tag: "$VERSION", digest: ""}}
web: {image: {tag: "$VERSION", digest: ""}}
mcpGateway: {image: {tag: "$VERSION", digest: ""}}
sandbox: {kubernetes: {createNamespace: false, worktreeClaim: scf-worktrees}}
externalDatabase: {sslMode: $DB_SSL, caSecret: scf-db-ca}
YAML
}

upgrade() {
  say "helm upgrade --install with values-production.yaml and $(basename "$VALUES")"
  helm upgrade --install scf "$CHART" -n scf -f "$CHART/values-production.yaml" -f "$VALUES" \
    -f "$STATE/operator.yaml" --wait --timeout 10m >/dev/null
}

up() {
  [ ! -e "$STATE" ] || die "$STATE exists: run '$0 down $CLOUD' first"
  for tool in docker kind kubectl helm openssl; do command -v $tool >/dev/null || die "$tool is not installed"; done
  mkdir -p "$STATE" && chmod 700 "$STATE"
  PG_PASSWORD="p@ss/w:rd#$(openssl rand -hex 8)" REDIS_PASSWORD="r@ss/w:rd#$(openssl rand -hex 8)"
  # Python 3.13 and later refuse an authority without these extensions.
  printf '%s\n' '[req]' 'distinguished_name=dn' 'x509_extensions=ca' '[dn]' '[ca]' 'subjectKeyIdentifier=hash' \
    'basicConstraints=critical,CA:TRUE' 'keyUsage=critical,keyCertSign,cRLSign' > "$STATE/ca.cnf"
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=SCF local cloud" -config "$STATE/ca.cnf" -keyout "$STATE/ca.key" -out "$STATE/ca.crt" 2>/dev/null
  certificate postgres "$DB_HOST"; certificate redis "$REDIS_HOST"; certificate edge "$DOMAIN"
  managed_services; cluster; images; addons; prepare; upgrade
  say "$CLOUD is up: export KUBECONFIG=$KUBECONFIG"
}

down() {
  kind delete cluster -q --name "$NAME" || true
  docker rm -fv "$NAME-postgres" "$NAME-redis" "$NAME-temporal" >/dev/null 2>&1 || true
  docker network rm "$NAME" >/dev/null 2>&1 || true
  rm -rf "${STATE_ROOT:?}/$CLOUD"
}

FAILED=0
expect() { # what, expected (a pattern), command...
  local what=$1 want=$2 got; shift 2
  got=$("$@" 2>&1) || true
  if [[ $got =~ $want ]]; then echo "ok    $what"; else FAILED=1; echo "FAIL  $what: wanted '$want', got '${got:0:400}'"; fi
}
k() { kubectl -n scf "$@"; }
edge() { curl -sS -m 20 --cacert "$STATE/ca.crt" --connect-to "$DOMAIN:443:127.0.0.1:$EDGE_PORT" "$@"; }
status() { edge -o /dev/null -w '%{http_code}' "https://$DOMAIN$1" "${@:2}"; }

check() {
  [ -e "$KUBECONFIG" ] || die "$CLOUD is not up"
  say "checks on $CLOUD"
  local svc log=$STATE/forward.log token
  svc=$(kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name=scf -o name)
  kubectl -n envoy-gateway-system port-forward "$svc" :443 > "$log" 2>&1 &
  local forward=$!
  # shellcheck disable=SC2064
  trap "kill $forward 2>/dev/null || true" RETURN EXIT
  for _ in $(seq 20); do grep -q 127.0.0.1 "$log" && break; sleep 1; done
  EDGE_PORT=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' "$log" | head -1)

  expect "gateway accepts the release"   '^True$' k get gateway scf -o 'jsonpath={.status.conditions[?(@.type=="Programmed")].status}'
  expect "web app over HTTPS"            '^(200|307|302)$' status /
  expect "API is ready over HTTPS"       '^200$' status /readyz
  expect "/api prefix is stripped"       '^200$' status /api/healthz
  expect "API refuses without a sign-in" '^401$' status /api/board/tasks
  expect "webhooks reach the API"        '^4(00|01|03|22)$' status /api/integration/github/webhooks -X POST -d '{}'

  token=$(k exec deploy/scf-api -c api -- env SCF_SEED_ADMIN_KEY=1 python -m scf_api.scripts.seed 2>/dev/null |
    awk '/Admin API key/{n=NR+2} NR==n{gsub(/ /,"");print}')
  seed write; k delete pod -l app.kubernetes.io/component=api --wait >/dev/null
  k rollout status deploy/scf-api --timeout=5m >/dev/null; seed verify

  expect "database connections use TLS"  '^0$' docker exec "$NAME-postgres" psql -U postgres -tAc \
    "select count(*) from pg_stat_ssl join pg_stat_activity using (pid) where usename='scf' and not ssl"
  expect "the application user is no superuser" '^f$' docker exec "$NAME-postgres" psql -U postgres -tAc "select rolsuper from pg_roles where rolname='scf'"
  k exec deploy/scf-api -c api -- sh -c 'echo shared > /srv/scf/specs/.cloud-check'
  expect "pods on two nodes share the spec store" '^all$' shared_store
  expect "worker answers over Redis"     'pong' k exec deploy/scf-worker -- celery -A scf_worker inspect ping --timeout 20
  expect "worker autoscaler reads the queue" '^True$' wait_for_scaler
  expect "other pods cannot reach the API" 'blocked' kubectl run probe --rm -i --restart=Never --image=curlimages/curl:8.11.1 -- \
    sh -c "curl -s -m 8 http://scf-api.scf/healthz || echo blocked"
  expect "helm test" 'Succeeded' helm test scf -n scf
  expect "no container restarted more than twice" '^$' restarts
  return $FAILED
}

seed() {
  local what="data written"; [ "$1" = write ] || what="data survives an API restart"
  local out=$STATE/seed.log
  k port-forward svc/scf-api :http > "$STATE/api.log" 2>&1 & local pf=$!
  for _ in $(seq 20); do grep -q 127.0.0.1 "$STATE/api.log" && break; sleep 1; done
  local port; port=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' "$STATE/api.log" | head -1)
  local command=seed; [ "$1" = write ] || command=verify
  if python3 "$ROOT/deploy/e2e/seed.py" $command --base-url "http://127.0.0.1:$port" --token "$token" --state "$STATE/seed.json" > "$out" 2>&1
  then echo "ok    $what"; else FAILED=1; echo "FAIL  $what: $(tail -3 "$out")"; fi
  kill $pf 2>/dev/null || true; wait $pf 2>/dev/null || true
}
shared_store() { # "all" when the workers are on two nodes and each reads the API pod's file
  local pods seen=0 n=0 pod
  [ "$(k get pod -l app.kubernetes.io/component=worker -o 'jsonpath={range .items[*]}{.spec.nodeName}{"\n"}{end}' |
    sort -u | wc -l)" -gt 1 ] || { echo "the workers are on one node"; return; }
  pods=$(k get pod -l app.kubernetes.io/component=worker -o name)
  for pod in $pods; do n=$((n+1)); k exec "$pod" -- grep -q shared /srv/scf/specs/.cloud-check && seen=$((seen+1)); done
  [ "$n" -gt 1 ] && [ "$n" = "$seen" ] && echo all || echo "$seen of $n pods"
}
wait_for_scaler() {
  k wait scaledobject/scf-worker --for=condition=Ready --timeout=60s >/dev/null 2>&1 || true
  k get hpa keda-hpa-scf-worker -o 'jsonpath={.status.conditions[?(@.type=="ScalingActive")].status}'
}
restarts() { k get pods -o 'jsonpath={range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | awk '$2>2'; }

case "${1:-}" in
  up|upgrade|check|down) settings "${2:-}"; "$1" ;;
  all)
    result=0
    for cloud in aws azure gcp; do
      # Its own process, so that one cloud's failure still removes its cluster.
      if "$0" up "$cloud" && "$0" check "$cloud"; then echo "$cloud: passed"; else result=1; echo "$cloud: FAILED"; fi
      "$0" down "$cloud"
    done
    exit $result ;;
  *) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
