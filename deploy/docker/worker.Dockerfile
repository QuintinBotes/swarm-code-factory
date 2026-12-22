# syntax=docker/dockerfile:1
# SCF Celery worker image (plan Task 0.6 substrate; built + verified in Phase 2 Task 2.1).
FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim@sha256:7cf77f594be8042dab6daa9fe326f90962252268b4f120a7f5dccce4d947e6c1

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# git: every repository-changing run clones a mirror, adds a worktree and
# commits on the run branch; without it no run can change a repository.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock README.md ./
COPY packages ./packages
COPY apps ./apps
# `sast`: bandit, which the SAST gate runs on agent diffs (#311). `providers`: the
# anthropic and openai SDKs, which every run calls a model with.
RUN uv sync --frozen --no-dev --group sast --group providers --no-editable
# semgrep, which the SAST gate runs on the other languages (#946): on its own, as in CI,
# since it pins mcp and opentelemetry exactly. --exclude-newer fixes its dependencies too.
RUN UV_NO_CACHE=1 UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
    uv tool install --exclude-newer 2026-12-15T00:00:00Z semgrep==1.180.0

RUN groupadd -g 1000 scf && useradd -u 1000 -g scf -m scf \
    && chown -R scf:scf /app
# Spec-engine store and worktree volume (run checkouts and repository mirrors).
# Created here, owned by `scf`, so that when compose mounts
# a named volume over it Docker seeds the volume from this directory and the
# non-root process can write. A volume mounted onto a path absent from the image
# is created root-owned, and the engine then fails to write any spec.
# /srv/forge, /etc/forge: the paths before the rename, for settings that still name
# them (until 0.2.0); the chart mounts its secrets under /etc/scf.
RUN mkdir -p /srv/scf/specs /srv/scf/worktrees && chown -R scf:scf /srv/scf && ln -s /srv/scf /srv/forge \
    && mkdir -p /etc/scf && ln -s /etc/scf /etc/forge
USER scf

CMD ["celery", "-A", "scf_worker", "worker", "--loglevel=info"]
