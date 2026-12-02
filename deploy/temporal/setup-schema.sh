#!/bin/sh
# Create or update the Temporal schemas in the stack's Postgres (#377).
#
# Runs in temporalio/admin-tools before the server starts, on every `up`. On a
# fresh stack it creates the `temporal` and `temporal_visibility` databases and
# their schemas. On an existing one, including one an earlier forge release made, the
# first two steps change nothing and update-schema applies only the versions the
# image's server needs, so workflow history stays.
set -eu

: "${POSTGRES_SEEDS:?}" "${POSTGRES_USER:?}" "${SQL_PASSWORD:?}"
schema=/etc/temporal/schema/postgresql/v12

sql() {
  db=$1
  shift
  temporal-sql-tool --plugin postgres12 --ep "$POSTGRES_SEEDS" -p "${DB_PORT:-5432}" \
    -u "$POSTGRES_USER" --db "$db" "$@"
}

for pair in temporal:temporal temporal_visibility:visibility; do
  db=${pair%%:*}
  sql "$db" create
  sql "$db" setup-schema -v 0.0
  sql "$db" update-schema -d "$schema/${pair#*:}/versioned"
done
echo "temporal schemas are current"
