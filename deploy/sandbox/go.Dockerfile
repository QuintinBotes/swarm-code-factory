# SCF sandbox image — Go (F19). Go toolchain on the locked-down base.
# Pinned in env as SCF_SANDBOX_IMAGE_GO.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM ${SCF_SANDBOX_BASE}

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends golang \
 && rm -rf /var/lib/apt/lists/*

USER 10001:10001
ENV GOCACHE=/tmp/go-cache \
    GOPATH=/tmp/go
