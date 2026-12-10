# SCF sandbox image — Rust (#598). Stable rustc and cargo (with rustfmt and clippy)
# from the official image, on the locked-down base. Pinned in env as
# SCF_SANDBOX_IMAGE_RUST.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM rust:1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS rust
RUN rustup component add rustfmt clippy

FROM ${SCF_SANDBOX_BASE}
USER root
# cc links what rustc compiles.
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo/bin /usr/local/cargo/bin
# Commands run in a login shell, whose /etc/profile resets PATH: link the tools
# into /usr/local/bin, which it keeps.
RUN ln -s /usr/local/cargo/bin/* /usr/local/bin/

USER 10001:10001
# The registry cache and build state go to the /tmp tmpfs; the root is read-only.
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/tmp/cargo
