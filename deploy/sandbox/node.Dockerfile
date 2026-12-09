# SCF sandbox image — Node (F19, #598). Node.js 22 with npm and corepack, and pnpm
# prepared through corepack, on the locked-down base. Pinned in env as
# SCF_SANDBOX_IMAGE_NODE.
#
# The sandbox has no network, so pnpm is fetched here, at build time, into a
# read-only COREPACK_HOME. A repository whose package.json pins another pnpm in
# `packageManager` needs an image built with that version (--build-arg PNPM_VERSION).
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM node:22-bookworm-slim@sha256:813a7480f28fdadac1f7f5c824bcdad435b5bc1322a5968bbbdef8d058f9dff4 AS node
FROM ${SCF_SANDBOX_BASE}

ARG PNPM_VERSION=10.34.9
USER root
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
ENV COREPACK_HOME=/usr/local/share/corepack \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    COREPACK_ENABLE_AUTO_PIN=0
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
 && corepack enable --install-directory /usr/local/bin pnpm \
 && corepack install -g "pnpm@${PNPM_VERSION}" \
 && chmod -R a+rX "${COREPACK_HOME}"

USER 10001:10001
# Caches and the pnpm store go to the /tmp tmpfs: the root is read-only and
# /home/forge is a 64 MiB tmpfs.
ENV npm_config_cache=/tmp/npm-cache \
    npm_config_store_dir=/tmp/pnpm-store \
    XDG_CACHE_HOME=/tmp/cache \
    COREPACK_ENABLE_NETWORK=0
