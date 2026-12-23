#!/usr/bin/env bash
# One SCF backup, now: the databases, the volumes and the encrypted keys, in
# <output_dir>/<UTC time>/. Compose's `backup` service makes it, with
# deploy/backup/scf-backup.sh; docs/self-hosting/backup.md says what is in it and how to
# schedule it. Exits non-zero unless the backup is complete.
#
# Usage: deploy/scripts/backup.sh [output_dir]     (from the repo root)
set -euo pipefail

mkdir -p "${1:-./backups}"
SCF_BACKUP_DIR="$(cd "${1:-./backups}" && pwd)"
export SCF_BACKUP_DIR
# No retention and no due time: those belong to the scheduled backups.
docker compose -f "${COMPOSE_FILE:-deploy/docker-compose.yml}" run --rm --no-deps -T \
	-e BACKUP_KEEP_DAYS= -e BACKUP_DUE_HOURS= backup once
