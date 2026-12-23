#!/usr/bin/env bash
# HARD-07 — production-compose smoke: build artifacts must actually RUN.
#
#   up -d (distinct project; the one-shot `migrate` service applies the
#   migrations before the api starts) -> wait for every healthchecked service
#   to report healthy -> hit /health on api + mcp-gateway (+ / on web) -> down -v.
#
# The production compose publishes NO app ports (only Caddy is on the edge),
# so the /health probes exec inside the containers with the same stdlib
# probes the healthchecks use. Non-zero exit on any failure; always tears
# the stack down (trap).
#
# Env knobs: SMOKE_PROJECT (forge-prod-smoke), SMOKE_TIMEOUT_SECONDS (300),
# COMPOSE_FILE (deploy/docker-compose.yml), SCF_VERSION (0.1.0),
# CADDY_HTTP_PORT and CADDY_HTTPS_PORT (0: any free port).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
PROJECT="${SMOKE_PROJECT:-forge-prod-smoke}"
TIMEOUT="${SMOKE_TIMEOUT_SECONDS:-300}"
# Any free host ports: the probes below run inside the containers, and the machine may
# serve 80 or 443 itself, as some GitHub runners do.
export CADDY_HTTP_PORT="${CADDY_HTTP_PORT:-0}" CADDY_HTTPS_PORT="${CADDY_HTTPS_PORT:-0}"

DC=(docker compose -p "$PROJECT" -f "$REPO_ROOT/$COMPOSE_FILE")
# These have one name for every stack on the machine: `down -v` must not remove another's.
export SCF_WORKTREE_VOLUME="${PROJECT}_repos" SCF_SANDBOX_EGRESS_NETWORK="${PROJECT}_sandbox_egress"
export SCF_RUN_NETWORK="${PROJECT}_run_units"
# Every service with a healthcheck (autoheal has none — it is the watcher).
# The durable engine (#377): the Temporal server and the Temporal worker.
WAIT_SERVICES=(db redis api mcp-gateway web worker caddy docker-proxy sandbox-proxy temporal temporal-worker)

RESULT="FAIL"
cleanup() {
  if [[ "$RESULT" != "PASS" ]]; then
    echo "--- smoke failed; last container logs ---" >&2
    "${DC[@]}" ps >&2 || true
    "${DC[@]}" logs --tail 40 >&2 || true
  fi
  "${DC[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  echo "SMOKE ${RESULT}"
  [[ "$RESULT" == "PASS" ]]
}
trap cleanup EXIT

wait_healthy() {
  local deadline remaining
  deadline=$(( $(date +%s) + TIMEOUT ))
  while :; do
    # The readiness check operators run too (deploy/scripts/verify_stack.py, #224).
    remaining="$("${DC[@]}" ps --format json \
      | python3 "$REPO_ROOT/deploy/scripts/verify_stack.py" --unhealthy "${WAIT_SERVICES[@]}")"
    if [[ -z "$remaining" ]]; then
      echo "all services healthy: ${WAIT_SERVICES[*]}"
      return 0
    fi
    if (( $(date +%s) > deadline )); then
      echo "TIMEOUT (${TIMEOUT}s) waiting for healthy: $remaining" >&2
      return 1
    fi
    echo "waiting for: $remaining"
    sleep 5
  done
}

echo "== 1/4 data tier up (db redis) =="
"${DC[@]}" up -d --wait db redis

# `up` fails here when the migrate one-shot exits non-zero: the api waits on it.
echo "== 2/4 full stack up (migrate runs first) =="
"${DC[@]}" up -d

echo "== 3/4 waiting for healthy =="
wait_healthy

echo "== 4/4 /health probes =="
"${DC[@]}" exec -T api python -c '
import sys
import urllib.request

r = urllib.request.urlopen("http://localhost:8000/health")
body = r.read().decode()
print("api /health", r.status, body)
sys.exit(0 if r.status == 200 and "\"status\":\"ok\"" in body else 1)
'
"${DC[@]}" exec -T mcp-gateway python -c '
import sys
import urllib.request

r = urllib.request.urlopen("http://localhost:8001/health")
body = r.read().decode()
print("mcp-gateway /health", r.status, body)
sys.exit(0 if r.status == 200 and "\"status\":\"ok\"" in body else 1)
'
"${DC[@]}" exec -T web node -e '
fetch("http://localhost:3000/")
  .then((r) => { console.log("web /", r.status); process.exit(r.ok ? 0 : 1); })
  .catch((e) => { console.error(e); process.exit(1); });
'

for service in api worker; do
  "${DC[@]}" exec -T "$service" python -c 'import anthropic, openai'
  echo "$service: model SDKs import"
done

RESULT="PASS"
