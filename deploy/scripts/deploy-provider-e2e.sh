#!/usr/bin/env bash
# #612: deploy a sample application through the webhook provider, break its health
# check, and check the abort, the restore and the outcome verdicts
# (deploy/e2e/deploy_provider.py). Calls nothing outside the stack, publishes no port,
# and leaves no container, volume or image behind.
#
#   deploy/scripts/deploy-provider-e2e.sh [compose project]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

project="${1:-scf-e2e-612}"
image="$project/worker:e2e"
SCF_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
# No Temporal: nothing here runs a workflow.
export SCF_SECRET_KEY SCF_PUBLIC_URL=http://localhost WORKFLOW_ENGINE_BACKEND=postgres_fsm

dc() {
  docker compose -p "$project" --env-file /dev/null \
    -f deploy/docker-compose.yml -f deploy/e2e/deploy-provider.yml "$@"
}

cleanup() {
  status=$?
  if ((status)); then dc logs --no-color --tail 60 api worker sample-app migrate || true; fi
  dc down -v --remove-orphans || true
  docker image rm "$image" >/dev/null || true
  exit "$status"
}
trap cleanup EXIT

docker build -q -f deploy/docker/worker.Dockerfile -t "$image" .
dc up -d --no-build --wait --wait-timeout 600 db redis api worker sample-app
dc exec -T api python /e2e/deploy_provider.py drive
