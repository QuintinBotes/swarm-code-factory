"""A package manifest is ``scf-package.yaml``; a registry from before the rename serves
``forge-package.yaml``, which is still fetched until 0.2.0."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scf_contracts import legacy_names
from scf_marketplace.manifest import dump_manifest
from scf_marketplace.models import ArtifactKind
from scf_marketplace.packaging import build_package
from scf_marketplace.registry_client import HttpIndexRegistryClient

URI = "skill_profile/backend-tdd-strict/1.2.0/scf-package.yaml"


def _registry(root: Path, manifest_name: str | None) -> HttpIndexRegistryClient:
    if manifest_name:
        manifest = build_package(
            kind=ArtifactKind.skill_profile,
            artifact={"name": "backend-tdd-strict", "min_test_coverage": 95},
            slug="backend-tdd-strict",
            name="Backend TDD",
            version="1.2.0",
            summary="hardened",
        )
        target = root / URI.replace("scf-package.yaml", manifest_name)
        target.parent.mkdir(parents=True)
        target.write_text(dump_manifest(manifest), encoding="utf-8")
    return HttpIndexRegistryClient(index_url=(root / "index.json").as_uri())


@pytest.mark.parametrize("name", ["scf-package.yaml", "forge-package.yaml"])
def test_the_manifest_is_fetched_under_either_name(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(legacy_names, "_warned", set())
    manifest, raw = asyncio.run(_registry(tmp_path, name).fetch_manifest(URI))
    assert manifest.slug == "backend-tdd-strict" and raw
    deprecated = "forge-package.yaml is deprecated, use scf-package.yaml" in caplog.text
    assert deprecated is (name == "forge-package.yaml")


def test_a_missing_manifest_reports_the_new_name(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"scf-package\.yaml"):
        asyncio.run(_registry(tmp_path, None).fetch_manifest(URI))


def test_an_index_that_names_the_old_file_still_reads_it(tmp_path: Path) -> None:
    client = _registry(tmp_path, "forge-package.yaml")
    old_uri = URI.replace("scf-package.yaml", "forge-package.yaml")
    manifest, _ = asyncio.run(client.fetch_manifest(old_uri))
    assert manifest.version == "1.2.0"
