# SCF sandbox image — Go (F19, #598). The current Go release from the official
# image on the locked-down base. Pinned in env as SCF_SANDBOX_IMAGE_GO.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM golang:1-bookworm@sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f AS go
FROM ${SCF_SANDBOX_BASE}

USER root
COPY --from=go /usr/local/go /usr/local/go
# Commands run in a login shell, whose /etc/profile resets PATH.
RUN ln -s /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/

USER 10001:10001
# GOTOOLCHAIN=local: never download another toolchain (the sandbox has no network).
# No C compiler here, so cgo is off.
ENV GOCACHE=/tmp/go-cache \
    GOPATH=/tmp/go \
    GOTOOLCHAIN=local \
    CGO_ENABLED=0
