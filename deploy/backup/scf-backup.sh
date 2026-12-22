#!/usr/bin/env bash
# Back up and restore the state SCF cannot rebuild (#939): the databases, the volumes
# and the encryption keys. Compose's `backup` service and the Helm chart's CronJob run
# it in the Postgres image; deploy/scripts/{backup,restore}.sh call it for one backup.
#
#   scf-backup.sh once              one backup; exits non-zero unless it is complete
#   scf-backup.sh schedule          one every BACKUP_INTERVAL_HOURS, for ever
#   scf-backup.sh restore <name>    put $BACKUP_DIR/<name> back
#
# A backup is a directory named after its UTC time. It gets that name once it is whole.
# The keys in it are encrypted to BACKUP_CERTIFICATE, whose private key belongs on
# another machine: nothing here can read them back.
#
# Env: BACKUP_DATABASES (the first is SCF's), BACKUP_VOLUMES (name=path ...),
# BACKUP_CERTIFICATE, BACKUP_WITHOUT_KEYS, BACKUP_KEEP_DAYS (empty: remove nothing),
# BACKUP_DUE_HOURS (empty: no alert when the next one is late) and libpq's PG*
# variables. /tmp must be in memory: the keys pass through it.
set -euo pipefail
umask 077

DIR="${BACKUP_DIR:-/backups}"
read -ra DATABASES <<<"${BACKUP_DATABASES:-scf}"
read -ra VOLUMES <<<"${BACKUP_VOLUMES:-}"
MAIN="${DATABASES[0]}"
NAME_GLOB='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z'
FAILED=/tmp/backup-failed

fail() {
	echo "ERROR: $*" >&2
	exit 1
}

sql() { psql -X -v ON_ERROR_STOP=1 -qtA -d "$MAIN" -c "$1"; }

archive() { # name path
	local status=0
	tar --numeric-owner -C "$2" -czf "$1.tar.gz" . || status=$?
	# 1 is a file that changed while it was read: the stack is running.
	((status <= 1)) || fail "could not archive $2"
}

encrypt_keys() {
	local keys=/tmp/keys name extra=()
	rm -rf "$keys"
	mkdir -p "$keys/env"
	# Every credential this container was given, one file each.
	while read -r name; do
		[[ -z "${!name}" ]] || printf %s "${!name}" >"$keys/env/$name"
	done < <(compgen -e | grep -E '(KEYS?|SECRET|TOKEN|PASSWORD|PEPPER)(_V[0-9]+|_VERSION)?$')
	[[ -d /run/secrets ]] && extra=(-C /run secrets)
	[[ -s "$keys/env/SCF_SECRET_KEY" || -s /run/secrets/scf_secret_key ]] ||
		fail "no SCF_SECRET_KEY to back up"
	tar -cf - -C "$keys" env "${extra[@]}" |
		openssl cms -encrypt -stream -binary -outform DER -aes-256-gcm "$BACKUP_CERTIFICATE" >keys.cms
}

back_up() {
	local stamp work db found volume path sums old cutoff
	trap 'rm -rf /tmp/keys' EXIT
	stamp="$(date -u +%Y%m%dT%H%M%SZ)"
	work="$DIR/.partial-$stamp"
	rm -rf "$DIR"/.partial-*
	mkdir -p "$work"
	cd "$work"

	for db in "${DATABASES[@]}"; do
		found="$(sql "SELECT count(*) FROM pg_database WHERE datname = '$db'")"
		if [[ "$found" == 0 ]]; then
			echo "==> no database $db"
			continue
		fi
		echo "==> database $db"
		path="$([[ "$db" == "$MAIN" ]] && echo postgres || echo "$db").dump"
		pg_dump -d "$db" -Fc -f "$path"
		pg_restore --list "$path" >/dev/null
	done
	for volume in "${VOLUMES[@]}"; do
		echo "==> volume ${volume%%=*}"
		archive "${volume%%=*}" "${volume#*=}"
	done
	if [[ -s "${BACKUP_CERTIFICATE:-}" ]]; then
		echo "==> encryption keys"
		encrypt_keys
	fi
	[[ -z "${BACKUP_KEEP_DAYS:-}" ]] || touch expires
	sums="$(find . -type f -exec sha256sum {} +)"
	echo "$sums" >SHA256SUMS
	# Whoever owns the directory on the host can read what is in it.
	((EUID != 0)) || chown -R --reference="$DIR" .
	sync
	cd "$DIR"
	mv "$work" "$DIR/$stamp"
	echo "OK: $DIR/$stamp"

	[[ -e "$DIR/$stamp/keys.cms" || "${BACKUP_WITHOUT_KEYS:-false}" == true ]] ||
		fail "the backup has no encryption keys, and without them the stored credentials in it" \
			"cannot be read: give it a certificate, or say you keep the keys yourself" \
			"(docs/self-hosting/backup.md#encryption-keys)"

	if [[ -n "${BACKUP_KEEP_DAYS:-}" ]]; then
		cutoff="$(date -u -d "-$BACKUP_KEEP_DAYS days" +%Y%m%dT%H%M%SZ)"
		for old in "$DIR"/$NAME_GLOB; do
			# `expires` is in scheduled backups only: one made by hand is kept.
			if [[ -e "$old/expires" && "${old##*/}" < "$cutoff" ]]; then
				echo "==> removing ${old##*/}"
				rm -rf "$old"
			fi
		done
	fi
}

# The API reads these for Prometheus (scf_backup_*). They are settings of the database,
# so they need no table and a dump does not carry them.
record() { # 1|0
	local due=""
	if [[ "$1" == 1 && -n "${BACKUP_DUE_HOURS:-}" ]]; then
		due="ALTER DATABASE \"$MAIN\" SET scf.backup_due = '$(($(date +%s) + BACKUP_DUE_HOURS * 3600))';"
	fi
	sql "ALTER DATABASE \"$MAIN\" SET scf.backup_ok = '$1'; $due" ||
		echo "WARNING: could not record the result for the alerts" >&2
}

once() {
	# A process of its own, so that `set -e` holds inside it.
	if "$BASH" "$0" back-up; then
		record 1
	else
		record 0
		echo "ERROR: THE BACKUP FAILED" >&2
		return 1
	fi
}

schedule() {
	local last wait
	while true; do
		last="$(cat "$DIR/.last-scheduled" 2>/dev/null || echo 0)"
		wait=$((last + ${BACKUP_INTERVAL_HOURS:-24} * 3600 - $(date +%s)))
		if ((wait > 0)); then
			echo "next backup in $((wait / 60)) minutes"
			sleep "$wait"
		elif once; then
			date +%s >"$DIR/.last-scheduled"
			rm -f "$FAILED"
		else
			touch "$FAILED"
			echo "trying again in an hour" >&2
			sleep 3600
		fi
	done
}

restore() { # name
	local dump db found volume name path as_is=()
	[[ -n "$1" && -f "$DIR/$1/postgres.dump" ]] || fail "$DIR/$1/postgres.dump not found"
	cd "$DIR/$1"
	[[ ! -f SHA256SUMS ]] || sha256sum --check --quiet SHA256SUMS || fail "$1 is damaged"
	for dump in *.dump; do
		db="${dump%.dump}"
		[[ "$db" != postgres ]] || db="$MAIN"
		echo "==> database $db"
		found="$(psql -X -qtA -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '$db'")"
		[[ "$found" == 1 ]] || createdb "$db"
		pg_restore -d "$db" --clean --if-exists "$dump"
	done
	for volume in "${VOLUMES[@]}"; do
		name="${volume%%=*}" path="${volume#*=}"
		if [[ -f "$name.tar.gz" ]]; then
			echo "==> volume $name"
			# Only root may give the volume's own directory (`.`) its owner and mode back.
			((EUID == 0)) || as_is=(--strip-components=1)
			tar --numeric-owner "${as_is[@]}" -C "$path" -xpzf "$name.tar.gz"
		elif [[ "$name" == specs && -d specs ]]; then # a backup from before #939
			echo "==> volume specs"
			cp -R specs/. "$path"
			chown -R --reference="$path" "$path"
		else
			echo "==> the backup has no volume $name"
		fi
	done
	echo "OK: restored $1"
}

case "${1:-}" in
once) once ;;
back-up) back_up ;;
schedule) schedule ;;
restore) restore "${2:-}" ;;
*) fail "usage: scf-backup.sh once|schedule|restore <name>" ;;
esac
