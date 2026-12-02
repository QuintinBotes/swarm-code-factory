#!/bin/sh
# Register forge's Temporal namespace once the server answers (#377). Idempotent:
# an existing namespace is left as it is.
set -eu

: "${TEMPORAL_ADDRESS:?}" "${TEMPORAL_NAMESPACE:?}"
attempt=0
until temporal operator cluster health --address "$TEMPORAL_ADDRESS" >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  [ "$attempt" -lt 60 ] || { echo "temporal at $TEMPORAL_ADDRESS never became healthy" >&2; exit 1; }
  sleep 2
done
if temporal operator namespace describe -n "$TEMPORAL_NAMESPACE" --address "$TEMPORAL_ADDRESS" >/dev/null 2>&1; then
  echo "namespace $TEMPORAL_NAMESPACE already registered"
else
  temporal operator namespace create -n "$TEMPORAL_NAMESPACE" \
    --retention "${TEMPORAL_RETENTION:-30d}" --address "$TEMPORAL_ADDRESS"
fi
