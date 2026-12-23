#!/usr/bin/env bash
# The restore drill (#939): a stack with data in it is backed up on schedule, destroyed
# with its volumes and its keys, and restored from the backup and the private key alone.
#
#   1. the stack up, with data in it (deploy/e2e/seed.py and seed_fact.py)
#   2. the `backup` service makes its first scheduled backup and is healthy
#   3. everything is destroyed: containers, volumes and SCF_SECRET_KEY
#   4. the keys come back from the backup, then restore.sh, then the stack
#   5. every seeded item reads back through the API
#
# It passes only when step 5 ran. Env knobs: DRILL_PROJECT (scf-restore-drill),
# DRILL_KEEP=1 to leave the stack up for inspection.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export COMPOSE_PROJECT_NAME="${DRILL_PROJECT:-scf-restore-drill}" SCF_VERSION=restore-drill
# Three names in the compose file do not follow the project: never another stack's.
export SCF_WORKTREE_VOLUME="$COMPOSE_PROJECT_NAME-repos"
export SCF_SANDBOX_EGRESS_NETWORK="$COMPOSE_PROJECT_NAME-egress"
export SCF_RUN_NETWORK="$COMPOSE_PROJECT_NAME-run-units"
export SCF_IMAGE_REGISTRY="$COMPOSE_PROJECT_NAME" SCF_PUBLIC_URL=https://drill.invalid/api
SCRATCH="$(mktemp -d)"
export SCF_BACKUP_DIR="$SCRATCH/backups"
CERTIFICATE=deploy/secrets/backup-certificate.pem
START=$(date +%s)
RESULT=FAIL

dc() { docker compose -f deploy/docker-compose.yml "$@"; }

cleanup() {
	if [[ "$RESULT" != PASS ]]; then
		echo "--- the drill failed; last logs ---" >&2
		dc --profile backup ps -a >&2 || true
		dc --profile backup logs --tail 60 api backup db >&2 || true
	fi
	if [[ "${DRILL_KEEP:-}" != 1 ]]; then
		dc --profile backup down -v --remove-orphans >/dev/null 2>&1 || true
		rm -rf "$SCRATCH"
	fi
	rm -f "$CERTIFICATE"
	echo "RESTORE DRILL $RESULT ($(($(date +%s) - START))s)"
}

[[ ! -e "$CERTIFICATE" ]] || {
	echo "error: $CERTIFICATE exists; the drill writes its own there" >&2
	exit 2
}
trap cleanup EXIT

random() { openssl rand -base64 32; }
SCF_SECRET_KEY="$(random)" TEMPORAL_CODEC_KEY="$(random)"
export SCF_SECRET_KEY TEMPORAL_CODEC_KEY

mkdir -p "$SCF_BACKUP_DIR" "$SCRATCH/seed"
chmod 777 "$SCRATCH/seed" # the api image's user writes seed.json there
cp deploy/e2e/seed.py deploy/e2e/seed_fact.py "$SCRATCH/seed/"
openssl req -x509 -newkey rsa:3072 -nodes -days 1 -subj /CN=scf-restore-drill \
	-keyout "$SCRATCH/private.pem" -out "$CERTIFICATE" 2>/dev/null

seed() { # seed|verify
	dc run --rm --no-deps -T -v "$SCRATCH/seed:/drill" --entrypoint python api \
		/drill/seed.py "$1" --base-url http://api:8000 --token "$ADMIN_KEY" --state /drill/seed.json
}
in_backup() { dc run --rm --no-deps -T --entrypoint bash backup -euc "$1"; }

echo "== 1/5 a stack with data in it =="
dc build api
dc up -d --wait api temporal
ADMIN_KEY="$(dc exec -T -e SCF_SEED_ADMIN_KEY=1 api python -m scf_api.scripts.seed |
	sed -n '/Admin API key/{n;n;p;}' | tr -d '[:space:]')"
[[ -n "$ADMIN_KEY" ]] || { echo "seed printed no admin key" >&2; exit 1; }
seed seed
dc run --rm --no-deps -T -v "$SCRATCH/seed:/drill" --entrypoint python api \
	/drill/seed_fact.py /drill/seed.json
in_backup 'mkdir -p /srv/scf/worktrees/mirrors && echo drill >/srv/scf/worktrees/mirrors/marker'

echo "== 2/5 the scheduled backup =="
dc --profile backup up -d --no-deps backup
for _ in {1..60}; do
	NAME="$(find "$SCF_BACKUP_DIR" -maxdepth 1 -name '2*Z' -exec basename {} \;)"
	[[ -z "$NAME" ]] || break
	sleep 2
done
[[ -n "$NAME" ]] || { echo "the backup service made no backup" >&2; exit 1; }
dc --profile backup up -d --no-deps --wait backup
dc --profile backup logs --no-log-prefix backup
[[ -z "$(find "$SCF_BACKUP_DIR" -type f -exec grep -lF "$SCF_SECRET_KEY" {} +)" ]] ||
	{ echo "the backup holds SCF_SECRET_KEY in plain text" >&2; exit 1; }

echo "== 3/5 everything is lost =="
dc --profile backup down -v --remove-orphans
unset SCF_SECRET_KEY TEMPORAL_CODEC_KEY

echo "== 4/5 docs/self-hosting/restore.md =="
key() { # the backup image has the OpenSSL that this format needs
	docker run --rm -v "$SCRATCH:/drill:ro" --entrypoint bash \
		"$(SCF_SECRET_KEY=x dc config --images backup | grep pgvector | head -n 1)" -euo pipefail -c \
		"openssl cms -decrypt -inform DER -in '/drill/backups/$NAME/keys.cms' -inkey /drill/private.pem |
		tar -xO 'env/$1'"
}
SCF_SECRET_KEY="$(key SCF_SECRET_KEY)" TEMPORAL_CODEC_KEY="$(key TEMPORAL_CODEC_KEY)"
export SCF_SECRET_KEY TEMPORAL_CODEC_KEY
dc up -d --wait db
echo yes | deploy/scripts/restore.sh "$SCF_BACKUP_DIR/$NAME"
dc up -d --wait api temporal

echo "== 5/5 the data reads back =="
seed verify
[[ "$(in_backup 'cat /srv/scf/worktrees/mirrors/marker')" == drill ]] ||
	{ echo "the repositories volume did not come back" >&2; exit 1; }
RESULT=PASS
