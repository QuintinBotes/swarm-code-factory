# syntax=docker/dockerfile:1
# SCF API image (plan Task 0.6 substrate; built + verified in Phase 2 Task 2.1).
FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim@sha256:7cf77f594be8042dab6daa9fe326f90962252268b4f120a7f5dccce4d947e6c1

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# git: an incremental knowledge sync diffs refs and commit-history indexing reads
# git log, both in the request (#520).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Workspace metadata first for layer caching, then sources.
COPY pyproject.toml uv.lock README.md ./
COPY packages ./packages
COPY apps ./apps
# `providers`: the anthropic and openai SDKs, which POST /agent/runs calls a model with.
RUN uv sync --frozen --no-dev --group providers --no-editable
# The guides of this version, for the help search (#753).
COPY docs ./docs

# Run as a non-root user (uid/gid 1000 matches the compose `user:` directive).
RUN groupadd -g 1000 scf && useradd -u 1000 -g scf -m scf \
    && chown -R scf:scf /app
# Spec-engine store. Created here, owned by `scf`, so that when compose mounts
# a named volume over it Docker seeds the volume from this directory and the
# non-root process can write. A volume mounted onto a path absent from the image
# is created root-owned, and the engine then fails to write any spec.
# /srv/forge, /etc/forge: the paths before the rename, for settings that still name
# them (until 0.2.0); the chart mounts its secrets under /etc/scf.
RUN mkdir -p /srv/scf/specs && chown -R scf:scf /srv/scf && ln -s /srv/scf /srv/forge \
    && mkdir -p /etc/scf && ln -s /etc/scf /etc/forge
USER scf

EXPOSE 8000
CMD ["uvicorn", "scf_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
