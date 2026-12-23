#!/usr/bin/env bash
# #407 — upgrade the production compose stack from the previous release with
# real data in it, following docs/self-hosting/upgrade.md literally.
#
#   1. previous release up (its own checkout, compose file and images)
#   2. seed through the public API (deploy/e2e/seed.py)
#   3. "Before you start": backup.sh, record the version
#   4. "Upgrade procedure": checkout the candidate, build, migrate while the old
#      app serves (and check the old app still reads the data), up -d
#   5. "Verify after upgrading": alembic current == heads, every seeded item
#      reads back, the old API key authenticates, the vault secret decrypts
#   6. restore.md: restore the pre-upgrade backup into a fresh candidate stack
#      with the same SCF_SECRET_KEY, and verify again
#
# The previous release is the newest v* tag before UPGRADE_TO. Until the first
# release exists it prints "UPGRADE SKIP: ..." and exits 0; set UPGRADE_FROM to
# any git ref to test from a commit instead. Images are built from each ref's
# checkout, not pulled: this tests the code, not a release's published images.
#
# Env knobs: UPGRADE_FROM, UPGRADE_TO (HEAD), UPGRADE_PROJECT (forge-upgrade),
# CADDY_HTTP_PORT (18080), CADDY_HTTPS_PORT (18443), UPGRADE_KEEP=1 to leave the
# stacks and checkout up for inspection.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SEED=(python3 "$REPO_ROOT/deploy/e2e/seed.py")
TO="$(git -C "$REPO_ROOT" rev-parse "${UPGRADE_TO:-HEAD}")"
FROM="${UPGRADE_FROM:-$(git -C "$REPO_ROOT" describe --tags --abbrev=0 --match 'v*' "$TO^" 2>/dev/null || true)}"
if [[ -z "$FROM" ]]; then
  skip="UPGRADE SKIP: no previous release to upgrade from (no v* tag before ${TO:0:12})."
  echo "$skip Set UPGRADE_FROM=<git ref> to test from a commit."
  [[ -z "${GITHUB_ACTIONS:-}" ]] || echo "::notice title=Upgrade test skipped::$skip"
  exit 0
fi

PROJECT="${UPGRADE_PROJECT:-forge-upgrade}"
export CADDY_HTTP_PORT="${CADDY_HTTP_PORT:-18080}" CADDY_HTTPS_PORT="${CADDY_HTTPS_PORT:-18443}"
export DOMAIN=localhost
# These have one name for every stack on the machine: `down -v` must not remove another's.
export SCF_WORKTREE_VOLUME="${PROJECT}_repos" SCF_SANDBOX_EGRESS_NETWORK="${PROJECT}_sandbox_egress"
export SCF_RUN_NETWORK="${PROJECT}_run_units"
# The names that a release from before the rename reads.
export FORGE_WORKTREE_VOLUME="$SCF_WORKTREE_VOLUME" FORGE_SANDBOX_EGRESS_NETWORK="$SCF_SANDBOX_EGRESS_NETWORK"
# One key for the whole run: the restore must decrypt the vault with it.
SCF_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export SCF_SECRET_KEY
export SCF_BACKUP_WITHOUT_KEYS=true # this script keeps the key itself
API="https://localhost:${CADDY_HTTPS_PORT}/api"
export SCF_PUBLIC_URL="$API"
SCRATCH="$(mktemp -d)"
WORK="$SCRATCH/checkout"
STATE="$SCRATCH/seed.json"
CA="$SCRATCH/edge-ca.crt"
START=$(date +%s)

dc() { docker compose -f deploy/docker-compose.yml "$@"; }

RESULT="FAIL"
cleanup() {
  if [[ "$RESULT" != "PASS" && -d "$WORK" ]]; then
    echo "--- upgrade test failed; last logs (${COMPOSE_PROJECT_NAME:-}) ---" >&2
    (cd "$WORK" && dc ps >&2 && dc logs --tail 40 api worker >&2) || true
  fi
  if [[ "${UPGRADE_KEEP:-}" != "1" ]]; then
    for p in "$PROJECT" "$PROJECT-restore"; do
      (cd "$WORK" 2>/dev/null && COMPOSE_PROJECT_NAME="$p" dc down -v --remove-orphans >/dev/null 2>&1) || true
    done
    git -C "$REPO_ROOT" worktree remove --force "$WORK" >/dev/null 2>&1 || true
    rm -rf "$SCRATCH"
  fi
  echo "UPGRADE ${RESULT} (${FROM} -> ${TO:0:12}, $(( $(date +%s) - START ))s)"
  [[ "$RESULT" == "PASS" ]]
}
trap cleanup EXIT

bring_up() {
  dc up -d --wait db redis
  dc run --rm --no-deps api alembic -c packages/db/alembic.ini upgrade head
  dc up -d --wait
}

wait_edge() { # also fetches this stack's Caddy root, so every call verifies TLS
  local deadline=$(( $(date +%s) + 180 ))
  until dc cp caddy:/data/caddy/pki/authorities/local/root.crt "$CA" >/dev/null 2>&1 &&
    curl -fsS --cacert "$CA" "$API/health" >/dev/null 2>&1; do
    (( $(date +%s) < deadline )) || { echo "edge $API/health never answered" >&2; return 1; }
    sleep 3
  done
}

revisions() { # alembic current|heads -> sorted revision ids
  dc exec -T api alembic -c packages/db/alembic.ini "$1" 2>/dev/null |
    grep -oE '^[0-9A-Za-z_]+' | sort | tr '\n' ' '
}

echo "== 1/6 previous release ${FROM} up (project ${PROJECT}) =="
git -C "$REPO_ROOT" worktree add --detach "$WORK" "$FROM" >/dev/null
cd "$WORK"
export COMPOSE_PROJECT_NAME="$PROJECT" SCF_VERSION=upgrade-from
dc build
bring_up
wait_edge

echo "== 2/6 seed through the API =="
ADMIN_KEY="$(dc exec -T -e SCF_SEED_ADMIN_KEY=1 api python -m scf_api.scripts.seed |
  sed -n '/Admin API key/{n;n;p;}' | tr -d '[:space:]')"
[[ -n "$ADMIN_KEY" ]] || { echo "seed printed no admin key" >&2; exit 1; }
"${SEED[@]}" seed --base-url "$API" --token "$ADMIN_KEY" --state "$STATE" --cacert "$CA"

echo "== 3/6 upgrade.md: before you start =="
deploy/scripts/backup.sh ./backups
git rev-parse HEAD >./backups/PREVIOUS_VERSION
dc images >./backups/PREVIOUS_IMAGES.txt
BACKUPS=("$PWD"/backups/*T*Z)
BACKUP="${BACKUPS[${#BACKUPS[@]}-1]}"

echo "== 4/6 upgrade.md: upgrade procedure to ${TO:0:12} =="
git checkout --quiet --detach "$TO"
export SCF_VERSION=upgrade-to
dc build
dc run --rm api alembic -c packages/db/alembic.ini upgrade head
echo "-- the old app, still serving, reads the data on the new schema"
"${SEED[@]}" verify --base-url "$API" --token "$ADMIN_KEY" --state "$STATE" --cacert "$CA"
dc up -d --remove-orphans
dc up -d --wait
wait_edge

echo "== 5/6 upgrade.md: verify after upgrading =="
current="$(revisions current)" heads="$(revisions heads)"
echo "alembic current: ${current} heads: ${heads}"
[[ -n "$heads" && "$current" == "$heads" ]] || { echo "alembic current != heads" >&2; exit 1; }
"${SEED[@]}" verify --base-url "$API" --token "$ADMIN_KEY" --state "$STATE" --cacert "$CA"

echo "== 6/6 restore.md: pre-upgrade backup into a fresh stack, same key =="
dc down -v --remove-orphans
export COMPOSE_PROJECT_NAME="$PROJECT-restore"
dc up -d --wait db
echo yes | deploy/scripts/restore.sh "$BACKUP"
dc up -d
dc exec -T api alembic -c packages/db/alembic.ini upgrade head
dc up -d --wait
wait_edge
"${SEED[@]}" verify --base-url "$API" --token "$ADMIN_KEY" --state "$STATE" --cacert "$CA"

RESULT="PASS"
