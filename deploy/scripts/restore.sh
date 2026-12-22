#!/usr/bin/env bash
# Put a backup of deploy/scripts/backup.sh, or of the `backup` service, back.
#
# Usage: deploy/scripts/restore.sh <backup_dir>     (from the repo root)
#
# It overwrites the databases and the volumes, so it asks first. Only `db` should be
# running (docs/self-hosting/restore.md). The keys are not restored: this host cannot
# read them.
set -euo pipefail

SRC="${1:-}"
if [[ -z "${SRC}" || ! -f "${SRC}/postgres.dump" ]]; then
	echo "usage: $0 <backup_dir>   (a directory with a postgres.dump)" >&2
	exit 2
fi

read -r -p "This will OVERWRITE the databases and the volumes. Type 'yes' to continue: " confirm
if [[ "${confirm}" != "yes" ]]; then
	echo "aborted"
	exit 1
fi

SRC="$(cd "${SRC}" && pwd)"
SCF_BACKUP_DIR="$(dirname "${SRC}")"
export SCF_BACKUP_DIR
docker compose -f "${COMPOSE_FILE:-deploy/docker-compose.yml}" run --rm --no-deps -T \
	backup restore "$(basename "${SRC}")"
