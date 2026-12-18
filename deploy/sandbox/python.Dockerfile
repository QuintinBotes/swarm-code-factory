# SCF sandbox image — Python (F19). cpython + uv on top of the locked-down base.
# Built FROM the curated base so the hardening (non-root 10001, tini, timeout) is
# inherited. Pinned in env as SCF_SANDBOX_IMAGE_PYTHON and on the workspace
# SCF_SANDBOX_ALLOWED_IMAGES allowlist.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM ghcr.io/astral-sh/uv:latest@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM ${SCF_SANDBOX_BASE}

USER root
# python-is-python3: `python -m ...` tests_command values resolve here too (#663).
# python3-pytest: the scheduled benchmarks score held-out tests with `python -m pytest` (#627).
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv python-is-python3 \
    python3-pytest \
 && rm -rf /var/lib/apt/lists/*
# uv installed to a system path readable by uid 10001.
COPY --from=uv /uv /usr/local/bin/uv

USER 10001:10001
ENV UV_CACHE_DIR=/tmp/uv-cache \
    PIP_NO_INPUT=1
