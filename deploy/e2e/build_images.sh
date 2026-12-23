#!/usr/bin/env bash
# Build the images the install tests run, as swarm-code-factory/<name>:<the chart's appVersion>:
# the names deploy/helm/swarm-code-factory/tests/e2e/values.kind.yaml expects.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

VERSION="$(sed -n 's/^appVersion: "\(.*\)"$/\1/p' deploy/helm/swarm-code-factory/Chart.yaml)"
[[ -n "$VERSION" ]] || { echo "no appVersion in Chart.yaml" >&2; exit 1; }

for svc in api worker web mcp-gateway; do
  docker build -t "swarm-code-factory/$svc:$VERSION" -f "deploy/docker/$svc.Dockerfile" .
done
docker build -t "swarm-code-factory/sandbox-base:$VERSION" -f deploy/sandbox/base.Dockerfile deploy/sandbox
docker build -t "swarm-code-factory/sandbox-python:$VERSION" \
  --build-arg "SCF_SANDBOX_BASE=swarm-code-factory/sandbox-base:$VERSION" \
  -f deploy/sandbox/python.Dockerfile deploy/sandbox
