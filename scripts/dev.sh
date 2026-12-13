#!/usr/bin/env bash
# SCF local dev stack helper.
#
#   scripts/dev.sh up     Build + start the whole stack, run migrations + seed,
#                         wait until every service is healthy, print URLs.
#   scripts/dev.sh down   Stop and remove the stack (keeps named volumes).
#   scripts/dev.sh logs   Follow logs for all services (or: logs <service>).
#   scripts/dev.sh seed    Re-run the idempotent demo-workspace seed.
#
# The underlying one command is:
#   docker compose -f deploy/docker-compose.dev.yml up -d --build --wait
set -euo pipefail
# SCF_* names, with the deprecated old-prefix names as fallbacks (#595).
# shellcheck source=scripts/lib/scf-env.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/scf-env.sh"
scf_env_compat
# shellcheck source=scripts/lib/bridge-token.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/bridge-token.sh"

# Resolve repo root from this script's location so it works from any CWD.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

COMPOSE_FILE="deploy/docker-compose.dev.yml"
# Your own settings on top of it, when the file exists (gitignored, #601).
LOCAL_COMPOSE_FILE="deploy/docker-compose.dev.local.yml"
ENV_FILE="deploy/.env.dev"
PROJECT="scf-dev"
# The project before the rename; its volumes are copied once (migrate_names).
LEGACY_PROJECT="forge-dev"

# The local CLI bridge's token, from the file `make cli-bridge` reads too, so the
# stack and the bridge always agree (#603). An exported SCF_CLI_BRIDGE_TOKEN wins.
scf_bridge_token
if [ -f "${ENV_FILE}" ] && grep -qE '^[A-Z]+_CLI_BRIDGE_TOKEN=' "${ENV_FILE}"; then
  echo "note: ${ENV_FILE} sets the CLI bridge token, which is not used: the stack gets" \
    "the one in ${scf_bridge_token_file} (or an exported SCF_CLI_BRIDGE_TOKEN). Remove the line." >&2
fi

WEB_PORT="${WEB_PORT:-3000}"
API_PORT="${API_PORT:-8000}"
CADDY_PORT="${CADDY_PORT:-8080}"

compose() {
  local args=(compose -p "${PROJECT}" -f "${COMPOSE_FILE}")
  [ -f "${LOCAL_COMPOSE_FILE}" ] && args+=(-f "${LOCAL_COMPOSE_FILE}")
  [ -f "${ENV_FILE}" ] && args+=(--env-file "${ENV_FILE}")
  docker "${args[@]}" "$@"
}

# The admin API key the `seed` one-shot minted, recovered from its log. The
# token is printed exactly once and is unrecoverable afterwards, so `up` has to
# read it back out of the container log rather than re-derive it. The pattern has
# no bounded repeat: ugrep, which many macOS users alias as grep, rejects
# `[a-z_]+_[A-Za-z0-9_-]{20,}` as too complex (#651).
seed_api_key() {
  compose logs --no-log-prefix seed 2>/dev/null \
    | grep -oE '(scf|forge)_[a-z]+_[A-Za-z0-9_-]+' \
    | tail -n 1
}

# The demo admin the seed reported: admin@scf.local, or the admin@forge.local a seed
# made before the rename, which stays the admin.
seed_admin_email() {
  local email
  email="$(compose logs --no-log-prefix seed 2>/dev/null \
    | grep -oE "admin='[^']+'" | tail -n 1 | cut -d"'" -f2)"
  printf '%s' "${email:-admin@scf.local}"
}

# The same truthy spellings the API accepts for its boolean settings.
is_true() {
  case "$(printf '%s' "${1}" | tr '[:upper:]' '[:lower:]')" in
    1 | true | yes | on) return 0 ;;
    *) return 1 ;;
  esac
}

print_urls() {
  local key admin
  key="$(seed_api_key)"
  admin="$(seed_admin_email)"

  cat <<EOF

SCF dev stack is up. Open the edge — it serves the UI and /api/* on ONE
origin, so the browser needs no CORS and no separate API host:

  SCF    ->  http://localhost:${CADDY_PORT}

  (direct, bypasses the proxy: web http://localhost:${WEB_PORT} ·
   API http://localhost:${API_PORT} · docs http://localhost:${API_PORT}/docs)

Demo workspace seeded: slug=demo  admin=${admin} (sign in as this account)
EOF

  # The stack is fully healthy without a model provider, and gives no other
  # hint that agent runs cannot work. Say so here rather than letting the first
  # run fail with a 503 the reader has to go looking for. Mirrors the API's
  # order: a configured local CLI bridge wins over the scripted fallback.
  if [ -z "${SCF_MODEL_PROVIDER:-}" ] && is_true "${SCF_LOCAL_CLI_ENABLED:-}" \
    && [ -n "${SCF_CLI_BRIDGE_URL:-}" ] && [ -n "${SCF_CLI_BRIDGE_TOKEN:-}" ]; then
    cat <<EOF

Agent runs use the local CLI bridge at ${SCF_CLI_BRIDGE_URL}.
EOF
  elif [ -z "${SCF_MODEL_PROVIDER:-}" ] && is_true "${SCF_ALLOW_SCRIPTED_AGENT:-}"; then
    cat <<EOF

Agent runs use the offline scripted model (SCF_ALLOW_SCRIPTED_AGENT): canned
output, NO real work.
EOF
  elif [ -z "${SCF_MODEL_PROVIDER:-}" ]; then
    if command -v claude >/dev/null 2>&1 || command -v codex >/dev/null 2>&1; then
      cat <<EOF

Local agent CLI detected. To use it instead of an API key:

  make cli-bridge                       # in another terminal, on the host

  Then add to deploy/.env.dev and re-run 'make dev-up':
    SCF_LOCAL_CLI_ENABLED=1
    SCF_CLI_BRIDGE_URL=http://host.docker.internal:8099

  Both sides read the bridge token from ${scf_bridge_token_file}.

  Dev/self-host convenience only — see docs/self-hosting/local-cli-provider.md.
EOF
    fi
    cat <<EOF

No model provider configured — agent runs will be REFUSED (HTTP 503).
Everything else (board, specs, approvals) works.

  Set SCF_MODEL_PROVIDER (anthropic|openai) and a key in deploy/.env.dev or
  your shell, then re-run. This stack does NOT read the repo-root .env.
  For offline canned output instead: SCF_ALLOW_SCRIPTED_AGENT=1
EOF
  fi

  if [ -n "${key}" ]; then
    cat <<EOF

Admin API key (dev only — shown once by the seed, full admin on the demo
workspace), for curl and scripts. The web app signs in by sign-in link or SSO:
  docker compose -f deploy/docker-compose.dev.yml exec api scf-cli admin sign-in-link --workspace demo --email ${admin}

  ${key}

  curl -H "Authorization: Bearer ${key}" http://localhost:${CADDY_PORT}/api/auth/me
EOF
  else
    cat <<EOF

No admin API key found in the seed log. Mint one with:

  scripts/dev.sh seed
EOF
  fi
  echo
}

# Move a dev stack from before the rename to the new names, once: its volumes
# (forge-dev_* -> scf-dev_*, forge-specs -> scf-specs) and its database role and
# name (-> scf). Each step skips what is already done.
migrate_names() {
  deploy/scripts/migrate-names.sh volumes "${PROJECT}" "${LEGACY_PROJECT}"
  local user
  user="$(compose config --format json | python3 -c \
    'import json, sys; print(json.load(sys.stdin)["services"]["db"]["environment"]["POSTGRES_USER"])')"
  # An env file that pins the old user keeps it: nothing to rename.
  [ "${user}" = "scf" ] || return 0
  compose up -d --wait db
  local db
  db="$(compose ps -q db)"
  if docker exec "${db}" psql -U scf -d postgres -Atc 'select 1' >/dev/null 2>&1; then
    return 0
  fi
  # The rename needs the database to itself.
  compose stop
  compose up -d --wait db
  POSTGRES_PASSWORD="$(compose config --format json | python3 -c \
    'import json, sys; print(json.load(sys.stdin)["services"]["db"]["environment"]["POSTGRES_PASSWORD"])')" \
    deploy/scripts/migrate-names.sh postgres "${db}"
}

cmd="${1:-up}"
case "${cmd}" in
  up)
    migrate_names
    # Build and start everything, including the one-shot `migrate` and `seed`.
    compose up -d --build

    # Then wait for health — but only on the long-running services. `--wait`
    # treats a one-shot that has exited as a failed service even when it exited
    # 0, so waiting on the whole project makes a completely successful bring-up
    # return non-zero and `make dev` report failure. Naming the long-running
    # services keeps the health gate while letting migrate/seed finish and exit.
    # Every active service but those two, so a profile's services (the `temporal`
    # profile's governed path, #638) are waited on too.
    # shellcheck disable=SC2046  # service names have no spaces; one word each
    compose up -d --wait $(compose config --services | grep -vxE 'migrate|seed')

    compose ps
    print_urls
    ;;
  down)
    compose down "${@:2}"
    ;;
  logs)
    compose logs -f "${@:2}"
    ;;
  seed)
    # Re-run the idempotent demo seed against the running stack. This retires the
    # previous bootstrap key and mints a fresh one, so it is also how you recover
    # access after losing the token.
    compose run --rm seed
    ;;
  ps)
    compose ps
    ;;
  *)
    echo "usage: scripts/dev.sh {up|down|logs|seed|ps}" >&2
    exit 2
    ;;
esac
