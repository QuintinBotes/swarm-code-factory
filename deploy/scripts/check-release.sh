#!/usr/bin/env bash
# Check the images a release pushed (#758): each is there for amd64 and arm64, and works
# on the platform this runs on. The release runs it on a machine of each kind.
#
#   deploy/scripts/check-release.sh <version>
#
# The four services start in the production stack, where their health commands must pass
# (smoke.sh). A sandbox image has no health command: its shell and git must run.
set -euo pipefail

VERSION="${1:?usage: check-release.sh <version>}"
REGISTRY="${REGISTRY:-ghcr.io/quintinbotes/swarm-code-factory}"
SERVICES=(api worker web mcp-gateway)
SANDBOXES=(base python node go rust dotnet polyglot)

echo "== platforms =="
for image in "${SERVICES[@]}" "${SANDBOXES[@]/#/sandbox-}"; do
	ref="$REGISTRY/$image:$VERSION"
	platforms="$(docker buildx imagetools inspect --raw "$ref" |
		python3 -c 'import json, sys
for m in json.load(sys.stdin).get("manifests", []):
    print(m["platform"]["os"] + "/" + m["platform"]["architecture"])')"
	for platform in linux/amd64 linux/arm64; do
		grep -qx "$platform" <<<"$platforms" || {
			echo "error: $ref has no $platform (it has: ${platforms//$'\n'/ })" >&2
			exit 1
		}
	done
	echo "ok: $ref"
done

echo "== the sandbox images run on $(uname -m) =="
for image in "${SANDBOXES[@]}"; do
	docker run --rm --pull always --quiet "$REGISTRY/sandbox-$image:$VERSION" sh -c 'git --version'
done

echo "== the services are healthy on $(uname -m) =="
export SCF_IMAGE_REGISTRY="$REGISTRY" SCF_VERSION="$VERSION" SCF_PUBLIC_URL=https://release.invalid/api
export SCF_SECRET_KEY="release-check-not-a-secret-0123456789"
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
docker compose -f deploy/docker-compose.yml pull --quiet
SMOKE_PROJECT="${SMOKE_PROJECT:-scf-release-check}" deploy/scripts/smoke.sh
echo "RELEASE CHECK PASS"
