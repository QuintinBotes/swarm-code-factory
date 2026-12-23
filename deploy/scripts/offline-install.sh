#!/usr/bin/env bash
# The offline install (#758): the production stack comes up from images that are already
# here, on networks with no way out, and answers.
#
#   1. pull and build every image (the only step that uses the internet)
#   2. a copy of the compose file that may pull and build nothing, whose networks are all
#      `internal`, and in which the api waits for a container that proves they are closed
#   3. deploy/scripts/smoke.sh on that copy: every service healthy, /health answers
#
# It passes only when step 3 ran. Env knob: OFFLINE_PROJECT (scf-offline).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
PROJECT="${OFFLINE_PROJECT:-scf-offline}"
export SCF_IMAGE_REGISTRY="$PROJECT" SCF_VERSION=offline SCF_PUBLIC_URL=https://offline.invalid/api
# Three names in the compose file do not follow the project: never another stack's.
export SCF_WORKTREE_VOLUME="$PROJECT-repos" SCF_SANDBOX_EGRESS_NETWORK="$PROJECT-egress"
export SCF_RUN_NETWORK="$PROJECT-run-units"
SCF_SECRET_KEY="$(openssl rand -base64 32)" TEMPORAL_CODEC_KEY="$(openssl rand -base64 32)"
export SCF_SECRET_KEY TEMPORAL_CODEC_KEY
# Any free host ports: the machine may serve 80 or 443 itself, as some GitHub runners do.
export CADDY_HTTP_PORT=0 CADDY_HTTPS_PORT=0
OFFLINE=deploy/.offline.json
trap 'rm -f "$OFFLINE"' EXIT
dc() { docker compose -p "$PROJECT" -f deploy/docker-compose.yml "$@"; }

echo "== 1/3 the images =="
dc pull --quiet --ignore-buildable
dc build --quiet

echo "== 2/3 a stack with no way out =="
dc config --format json | python3 deploy/scripts/offline_compose.py >"$OFFLINE"
# The same probe finds the way out from here, so that "no way out" means something.
API_IMAGE="$(python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["api"]["image"])' <"$OFFLINE")"
if docker run --rm --entrypoint python "$API_IMAGE" -c \
	"$(python3 deploy/scripts/offline_compose.py --probe)"; then
	echo "this machine has no internet itself, so the test would prove nothing" >&2
	exit 1
fi

echo "== 3/3 the install =="
SMOKE_PROJECT="$PROJECT" COMPOSE_FILE="$OFFLINE" deploy/scripts/smoke.sh
echo "OFFLINE INSTALL PASS"
