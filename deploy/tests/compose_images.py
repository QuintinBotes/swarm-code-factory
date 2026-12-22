"""Run a tool from the image the production compose file pins for a service."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"


def run_in_image(service: str, script: str, *mounts: str) -> subprocess.CompletedProcess[str]:
    """Run the shell ``script`` in ``service``'s image; skips without a Docker daemon."""
    docker = shutil.which("docker")
    if docker is None or subprocess.run([docker, "info"], capture_output=True).returncode != 0:
        pytest.skip("no Docker daemon")
    image = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"][service]["image"]
    volumes = [arg for mount in mounts for arg in ("-v", mount)]
    return subprocess.run(
        [docker, "run", "--rm", *volumes, "--entrypoint", "sh", image, "-c", script],
        capture_output=True,
        text=True,
    )
