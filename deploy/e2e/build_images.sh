#!/usr/bin/env bash
# Build the images the install tests run, as swarm-code-factory/<name>:0.1.0: the names
# deploy/helm/swarm-code-factory/tests/e2e/values.kind.yaml expects.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

for svc in api worker web mcp-gateway; do
  docker build -t "swarm-code-factory/$svc:0.1.0" -f "deploy/docker/$svc.Dockerfile" .
done
docker build -t swarm-code-factory/sandbox-base:0.1.0 -f deploy/sandbox/base.Dockerfile deploy/sandbox
docker build -t swarm-code-factory/sandbox-python:0.1.0 \
  --build-arg SCF_SANDBOX_BASE=swarm-code-factory/sandbox-base:0.1.0 \
  -f deploy/sandbox/python.Dockerfile deploy/sandbox
