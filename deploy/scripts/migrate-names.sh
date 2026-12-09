#!/usr/bin/env bash
# Move a Compose install's data from the names before the rename (forge) to the
# new ones (scf). Every step is idempotent: run it again and it skips what is done.
#
#   migrate-names.sh volumes [PROJECT] [OLD_PROJECT]
#       Copy each Docker volume to its new name; a target that exists is skipped and
#       the old volume is kept (delete it yourself once the stack runs on the new one).
#         forge_repos                    -> scf_repos   (unless SCF_WORKTREE_VOLUME is set;
#                                           MIGRATE_REPOS_FROM/_TO name others)
#         <PROJECT>_forge-specs          -> <PROJECT>_scf-specs
#         <OLD_PROJECT>_<x>              -> <PROJECT>_<x>   (a project renamed too, e.g.
#                                           forge-dev -> scf-dev; forge-specs -> scf-specs)
#       PROJECT defaults to $COMPOSE_PROJECT_NAME, else "deploy" (Compose's default for
#       deploy/docker-compose.yml).
#
#   migrate-names.sh postgres DB_CONTAINER
#       In the running Postgres container, rename the role and database forge -> scf
#       and set the role's password to $POSTGRES_PASSWORD (default scf, as Compose
#       now defaults it). Stop everything but the database first.
#
# See docs/self-hosting/rename-to-swarm-code-factory.md ("Data names").
set -euo pipefail

OLD=forge NEW=scf
COPY_IMAGE="${MIGRATE_COPY_IMAGE:-alpine:3.20}"

log() { printf 'migrate-names: %s\n' "$*"; }
exists() { docker volume inspect "$1" >/dev/null 2>&1; }

# copy_volume SRC DST PROJECT KEY: DST created with Compose's labels, then filled.
copy_volume() {
  local src=$1 dst=$2 project=$3 key=$4
  if ! exists "$src"; then return 0; fi
  if exists "$dst"; then
    log "skip $src -> $dst: $dst exists"
    return 0
  fi
  log "copy $src -> $dst"
  docker volume create \
    --label "com.docker.compose.project=$project" \
    --label "com.docker.compose.volume=$key" "$dst" >/dev/null
  # Fixed argv, no shell: cp -a keeps owners, modes and links.
  if ! docker run --rm -v "$src:/from:ro" -v "$dst:/to" "$COPY_IMAGE" cp -a /from/. /to/; then
    docker volume rm "$dst" >/dev/null 2>&1 || true
    log "copy $src -> $dst failed; $dst removed, $src untouched" >&2
    return 1
  fi
}

# The new Compose key of a volume key from before the rename.
new_key() {
  case "$1" in
    "$OLD-specs") printf '%s-specs' "$NEW" ;;
    *) printf '%s' "$1" ;;
  esac
}

volumes() {
  local project=${1:-${COMPOSE_PROJECT_NAME:-deploy}} old_project=${2:-} vol key
  if [[ -z "${SCF_WORKTREE_VOLUME:-${FORGE_WORKTREE_VOLUME:-}}" ]]; then
    copy_volume "${MIGRATE_REPOS_FROM:-${OLD}_repos}" "${MIGRATE_REPOS_TO:-${NEW}_repos}" "$project" "${NEW}_repos"
  fi
  # First: in a project already moved by hand, its own volume is the newer copy.
  copy_volume "${project}_${OLD}-specs" "${project}_${NEW}-specs" "$project" "${NEW}-specs"
  if [[ -n "$old_project" && "$old_project" != "$project" ]]; then
    while read -r vol; do
      key=${vol#"${old_project}_"}
      copy_volume "$vol" "${project}_$(new_key "$key")" "$project" "$(new_key "$key")"
    done < <(docker volume ls -q --filter "name=^${old_project}_")
  fi
}

psql_in() { # psql_in CONTAINER USER SQL...
  local container=$1 user=$2
  shift 2
  docker exec -i "$container" psql -v ON_ERROR_STOP=1 -X -q -At -U "$user" -d postgres "$@"
}

postgres() {
  local container=${1:?usage: migrate-names.sh postgres DB_CONTAINER}
  local password=${POSTGRES_PASSWORD:-$NEW} tmp="${NEW}_migrate_names"
  if psql_in "$container" "$NEW" -c 'select 1' >/dev/null 2>&1; then
    log "skip postgres: role $NEW exists"
    return 0
  fi
  if ! psql_in "$container" "$OLD" -c 'select 1' >/dev/null 2>&1; then
    log "postgres: neither role $NEW nor $OLD answers in $container" >&2
    return 1
  fi
  local others
  others=$(psql_in "$container" "$OLD" -c \
    "select count(*) from pg_stat_activity where datname = '$OLD' and pid <> pg_backend_pid()")
  if [[ "$others" != 0 ]]; then
    log "postgres: $others connection(s) to database $OLD; stop every service but the database first" >&2
    return 1
  fi
  log "rename postgres role and database $OLD -> $NEW"
  # The session user cannot be renamed: a temporary superuser does it.
  psql_in "$container" "$OLD" -c "create role $tmp superuser login"
  psql_in "$container" "$tmp" -v pw="$password" <<SQL
alter role $OLD rename to $NEW;
alter role $NEW password :'pw';
select 'alter database $OLD rename to $NEW'
 where exists (select from pg_database where datname = '$OLD')
   and not exists (select from pg_database where datname = '$NEW') \gexec
SQL
  psql_in "$container" "$NEW" -c "drop role $tmp"
}

case "${1:-}" in
  volumes) shift && volumes "$@" ;;
  postgres) shift && postgres "$@" ;;
  *)
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
