# SCF sandbox image — Node (F19). Node.js + corepack (pnpm) on the locked-down
# base. Pinned in env as SCF_SANDBOX_IMAGE_NODE.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM ${SCF_SANDBOX_BASE}

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm \
 && corepack enable || true \
 && rm -rf /var/lib/apt/lists/*

USER 10001:10001
ENV npm_config_cache=/tmp/npm-cache
