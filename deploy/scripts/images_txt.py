"""Print every image an install can pull, one reference per line (#370).

The list covers the Helm chart with every optional part switched on (bundled
datastores, reranker, OTel collector, backups, durable engine, Temporal dev server,
the `helm test` pod) and the production and single-user compose stacks, including the
sandbox images the worker starts. Air-gapped operators mirror this list; the release
attaches it as ``images.txt``.

    python3 deploy/scripts/images_txt.py [--version X] [--resolve] > images.txt

``--version`` sets ``SCF_VERSION`` for the compose references. ``--resolve`` pins
every reference without a digest to the digest its tag points at now; one that does
not resolve stays in the list without a digest and is named on stderr. Needs
``helm``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "swarm-code-factory"
COMPOSE_FILES = [
    ROOT / "deploy" / "docker-compose.yml",
    ROOT / "deploy" / "docker-compose.single-user.yml",
]
# The default profile pulls the first-party images by their values.yaml tag (and
# digest, once the release sets it); the other profiles add no third-party image.
CHART_ARGS = [
    "--set", "reranker.enabled=true",
    "--set", "otelCollector.enabled=true",
    "--set", "backup.enabled=true",
    "--set", "backup.withoutKeys=true",
    "--set", "backup.existingClaim=backups",
    "--set", "temporal.enabled=true",
    "--set", "temporal.dev.enabled=true",
    "--set", "secrets.data.TEMPORAL_CODEC_KEY=images-txt",
]  # fmt: skip
# ${VAR}, ${VAR-default} or ${VAR:-default} with no nested braces in the default.
_VAR = re.compile(r"\$\{(\w+)(?::?-([^{}]*))?\}")


#: The sandbox image settings under the new and the deprecated prefix (#595). Spelled
#: out here: the release job runs this script without the workspace packages.
_IMAGE_PREFIXES = tuple(prefix + "SANDBOX_IMAGE_" for prefix in ("SCF_", "FORGE_"))


def walk_images(node: Any) -> Iterator[str]:
    """Yield every string under an ``image`` key in parsed YAML."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "image" and isinstance(value, str):
                yield value
            else:
                yield from walk_images(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk_images(item)


def chart_images(helm: str = "helm", args: list[str] = CHART_ARGS) -> set[str]:
    # Inline runs use the same images and need no storage named.
    argv = [helm, "template", "forge", str(CHART), "--set", "runs.executor=inline", *args]
    out = subprocess.run(argv, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"helm template failed:\n{out.stderr}")
    return {ref for doc in yaml.safe_load_all(out.stdout) for ref in walk_images(doc)}


def compose_images(env: Mapping[str, str]) -> set[str]:
    """Every ``image:`` and ``SCF_SANDBOX_IMAGE_*`` default, with ``${VAR:-default}``
    expanded from ``env``."""

    def expand(text: str) -> str:
        while (inner := _VAR.sub(lambda m: env.get(m[1]) or m[2] or "", text)) != text:
            text = inner  # innermost first, so nested defaults resolve
        return text

    refs: set[str] = set()
    for path in COMPOSE_FILES:
        for svc in yaml.safe_load(path.read_text(encoding="utf-8"))["services"].values():
            if "image" in svc:
                refs.add(expand(svc["image"]))
            environment = svc.get("environment") or {}
            if isinstance(environment, list):
                environment = dict(item.split("=", 1) for item in environment if "=" in item)
            for key, value in environment.items():
                if key.startswith(_IMAGE_PREFIXES) and value:
                    refs.add(expand(str(value)))
    return refs


def collect(env: Mapping[str, str], helm: str = "helm") -> list[str]:
    return sorted(chart_images(helm) | compose_images(env))


def resolve(ref: str) -> str:
    if "@sha256:" in ref:
        return ref
    out = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", ref, "--format", "{{json .Manifest.Digest}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    digest = out.stdout.strip().strip('"')
    if out.returncode != 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        # Listed unpinned, not dropped: the install pulls it, so a mirror must try it too.
        print(f"WARNING: cannot resolve {ref}: {out.stderr.strip() or digest}", file=sys.stderr)
        return ref
    return f"{ref}@{digest}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", help="SCF_VERSION for the compose references")
    parser.add_argument("--resolve", action="store_true", help="pin each tag to its digest")
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.version:
        env["SCF_VERSION"] = args.version
    refs = collect(env)
    for ref in refs:
        print(resolve(ref) if args.resolve else ref)
    return 0


if __name__ == "__main__":
    sys.exit(main())
