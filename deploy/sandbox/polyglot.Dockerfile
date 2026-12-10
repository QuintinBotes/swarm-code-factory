# SCF sandbox image — polyglot (#598). Python with uv, Node.js 22 with pnpm, Rust
# and Go in one image, for a repository whose policy names more than one of them
# (for example a Rust crate beside a pnpm workspace). Each toolchain is set up as
# in its own image here (python, node, rust, go). Pinned in env as
# SCF_SANDBOX_IMAGE_POLYGLOT. No .NET: a repository that needs it with another
# toolchain fails its preflight as `toolchain_missing: dotnet`.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM ghcr.io/astral-sh/uv:latest@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM node:22-bookworm-slim@sha256:813a7480f28fdadac1f7f5c824bcdad435b5bc1322a5968bbbdef8d058f9dff4 AS node
FROM rust:1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS rust
RUN rustup component add rustfmt clippy
FROM golang:1-bookworm@sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f AS go

FROM ${SCF_SANDBOX_BASE}
ARG PNPM_VERSION=10.34.9
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo/bin /usr/local/cargo/bin
COPY --from=go /usr/local/go /usr/local/go
ENV COREPACK_HOME=/usr/local/share/corepack \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    COREPACK_ENABLE_AUTO_PIN=0
# Commands run in a login shell, whose /etc/profile resets PATH: every tool is
# linked into /usr/local/bin, which it keeps.
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
 && corepack enable --install-directory /usr/local/bin pnpm \
 && corepack install -g "pnpm@${PNPM_VERSION}" \
 && chmod -R a+rX "${COREPACK_HOME}" \
 && ln -s /usr/local/cargo/bin/* /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/

USER 10001:10001
# Caches and build state go to the /tmp tmpfs; the root is read-only.
ENV UV_CACHE_DIR=/tmp/uv-cache \
    PIP_NO_INPUT=1 \
    npm_config_cache=/tmp/npm-cache \
    npm_config_store_dir=/tmp/pnpm-store \
    XDG_CACHE_HOME=/tmp/cache \
    COREPACK_ENABLE_NETWORK=0 \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/tmp/cargo \
    GOCACHE=/tmp/go-cache \
    GOPATH=/tmp/go \
    GOTOOLCHAIN=local \
    CGO_ENABLED=0
