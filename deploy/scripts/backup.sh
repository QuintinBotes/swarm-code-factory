#!/usr/bin/env bash
# SCF backup — Postgres dump + spec documents.
#
# Creates a timestamped backup directory containing a compressed Postgres dump
# and the spec engine's documents.
# Intended to run from the repo root against a running
# `docker compose -f deploy/docker-compose.yml` stack.
#
# The spec documents are a SECOND store, not a copy of the first. The spec
# engine is filesystem backed: Postgres holds the version history
# (`spec_version`), but the live document — what `GET /spec/specs/{id}` returns
# and what the implementation gate reads — is a file on the `scf-specs`
# volume. A Postgres-only backup restores a stack with no specs.
#
# Usage: deploy/scripts/backup.sh [output_dir]
set -euo pipefail
# SCF_* names, with the deprecated old-prefix names as fallbacks (#595).
# shellcheck source=scripts/lib/scf-env.sh
. "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib/scf-env.sh"
scf_env_compat

COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
OUT_ROOT="${1:-./backups}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${OUT_ROOT}/${STAMP}"

POSTGRES_USER="${POSTGRES_USER:-scf}"
POSTGRES_DB="${POSTGRES_DB:-scf}"
SCF_SPEC_ROOT="${SCF_SPEC_ROOT:-/srv/scf/specs}"

mkdir -p "${DEST}"
echo "Backing up to ${DEST}"

echo "==> Postgres dump"
docker compose -f "${COMPOSE_FILE}" exec -T db \
	pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -Fc \
	>"${DEST}/postgres.dump"

echo "==> Spec documents (scf-specs volume)"
docker compose -f "${COMPOSE_FILE}" cp "api:${SCF_SPEC_ROOT}" "${DEST}/specs" 2>/dev/null ||
	echo "    (no spec documents to copy yet)"

echo "OK: backup complete at ${DEST}"
