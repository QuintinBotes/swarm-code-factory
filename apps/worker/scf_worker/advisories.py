"""Known vulnerabilities in the dependencies a change adds, from OSV (#945).

The dependency gate's :class:`~scf_policy.dependency_gate.AdvisorySource`: the public
OSV API, or, with ``SCF_OSV_MIRROR_DIR``, a local copy of OSV's data dumps, which needs
no network. The API is sent package names and versions, and nothing else of the change.
Either raises when it cannot answer, which the gate reports as ``could_not_verify``.
``SCF_OSV_LOOKUP=false`` turns the API off: without a copy the gate then says that the
lookup did not run, and never that a change is free of vulnerabilities.
"""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Collection
from pathlib import Path
from typing import Any

import httpx
from packaging.version import Version

from scf_contracts.env import getenv
from scf_policy.dependency_gate import (
    SEVERITIES,
    Advisory,
    AdvisorySource,
    LookupTurnedOff,
    Release,
)

__all__ = [
    "OSV_LOOKUP_ENV",
    "OSV_MIRROR_DIR_ENV",
    "OsvApi",
    "OsvMirror",
    "OsvOff",
    "advisory_source",
]

#: A directory of OSV's dumps, one ``<ecosystem>/all.zip`` each, read instead of the API.
OSV_MIRROR_DIR_ENV = "SCF_OSV_MIRROR_DIR"
#: Whether the API may be asked. Anything but yes is no: a typo never sends a name.
OSV_LOOKUP_ENV = "SCF_OSV_LOOKUP"
_OSV_QUERY = "https://api.osv.dev/v1/query"
#: The gate's ecosystems by OSV's names, which are also the dumps' directories.
_ECOSYSTEMS = {"pypi": "PyPI", "npm": "npm", "go": "Go", "crates": "crates.io", "nuget": "NuGet"}


def advisory_source() -> AdvisorySource:
    mirror = getenv(OSV_MIRROR_DIR_ENV, "").strip()
    if mirror:
        return OsvMirror(Path(mirror))
    lookup = getenv(OSV_LOOKUP_ENV, "").strip().lower()
    return OsvApi() if lookup in ("", "true", "1", "yes", "on") else OsvOff()


class OsvOff:
    """The operator turned the lookup off: nothing is sent, and nothing is verified."""

    def known(self, releases: Collection[Release]) -> dict[Release, list[Advisory]]:
        raise LookupTurnedOff


def _advisories(records: list[dict[str, Any]]) -> list[Advisory]:
    """OSV ``records`` with their ratings. One without a rating takes it from the record
    it is an alias of, as PyPI's own advisories do from GitHub's; else it has none.
    A withdrawn record counts for nothing, its rating included.

    shortcut: a record rated only by a CVSS vector counts as unrated, so it fails the
    gate at any severity; score the vector if that proves too strict.
    """
    live = [record for record in records if not record.get("withdrawn")]
    ratings: dict[str, str] = {}
    for record in live:
        label = str((record.get("database_specific") or {}).get("severity")).lower()
        label = "medium" if label == "moderate" else label
        if label in SEVERITIES:
            ratings[record["id"]] = label
    found = []
    for record in live:
        rated_as = [a for a in record.get("aliases") or [] if a in ratings]
        if record["id"] in ratings or not rated_as:
            found.append(Advisory(record["id"], ratings.get(record["id"])))
    return found


class OsvApi:
    """The public OSV API (https://google.github.io/osv.dev/api/)."""

    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, timeout: float = 10.0
    ) -> None:
        self._transport, self._timeout = transport, timeout

    def known(self, releases: Collection[Release]) -> dict[Release, list[Advisory]]:
        with httpx.Client(transport=self._transport, timeout=self._timeout) as http:
            return {release: _advisories(self._records(http, release)) for release in releases}

    def _records(self, http: httpx.Client, release: Release) -> list[dict[str, Any]]:
        ecosystem, name, version = release
        query: dict[str, Any] = {"package": {"ecosystem": _ECOSYSTEMS[ecosystem], "name": name}}
        if version is not None:
            query["version"] = version
        records: list[dict[str, Any]] = []
        while True:
            response = http.post(_OSV_QUERY, json=query)
            response.raise_for_status()
            page = response.json()
            records += page.get("vulns", [])
            if not page.get("next_page_token"):
                return records
            query["page_token"] = page["next_page_token"]


class OsvMirror:
    """OSV's data dumps on disk: ``<directory>/<ecosystem>/all.zip``.

    shortcut: each check reads its ecosystem's whole dump (npm's takes tens of seconds);
    index the dumps if that delays runs.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def known(self, releases: Collection[Release]) -> dict[Release, list[Advisory]]:
        records: dict[Release, list[dict[str, Any]]] = {r: [] for r in releases}
        for ecosystem in {e for e, _, _ in releases}:
            wanted: dict[str, list[Release]] = {}
            for release in releases:
                if release[0] == ecosystem:
                    wanted.setdefault(_name(ecosystem, release[1]), []).append(release)
            with zipfile.ZipFile(self._directory / _ECOSYSTEMS[ecosystem] / "all.zip") as dump:
                for entry in dump.namelist():
                    record = json.loads(dump.read(entry))
                    for release in {
                        r
                        for affected in record.get("affected", [])
                        for r in _affected(ecosystem, affected, wanted)
                    }:
                        records[release].append(record)
        return {release: _advisories(found) for release, found in records.items()}


def _name(ecosystem: str, name: str) -> str:
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name.lower() if ecosystem == "nuget" else name


def _affected(
    ecosystem: str, affected: dict[str, Any], wanted: dict[str, list[Release]]
) -> list[Release]:
    package = affected.get("package") or {}
    if package.get("ecosystem") != _ECOSYSTEMS[ecosystem]:
        return []
    named = wanted.get(_name(ecosystem, package.get("name", "")), [])
    return [r for r in named if r[2] is None or _in_ranges(ecosystem, affected, r[2])]


_SEMVER = re.compile(r"v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?")


def _order(ecosystem: str, version: str) -> Any:
    """``version`` as its ecosystem orders it. Raises :class:`ValueError` when it cannot."""
    if ecosystem == "pypi":
        return Version(version)  # InvalidVersion is a ValueError
    match = _SEMVER.fullmatch(version)
    if match is None:
        raise ValueError(f"not a version: {version!r}")
    numbers = [int(n) for n in match[1].split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    if match[2] is None:
        return numbers, 1, []
    # a pre-release comes before its release; its numbers compare as numbers, before words
    parts = [(0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in match[2].split(".")]
    return numbers, 0, parts


def _in_ranges(ecosystem: str, affected: dict[str, Any], version: str) -> bool:
    if version in affected.get("versions", []):
        return True
    mine = _order(ecosystem, version)
    for span in affected.get("ranges", []):
        if span.get("type") not in ("SEMVER", "ECOSYSTEM"):
            continue  # commits
        try:
            events = sorted(
                (_order(ecosystem, at), kind)
                for event in span["events"]
                for kind, at in event.items()
                if at != "0" and kind in ("introduced", "fixed", "last_affected")
            )
        except ValueError:
            return True  # bounds that cannot be compared: assume it is affected
        # "0" is before every version, also a Go pseudo-version (0.0.0-<date>-<commit>)
        inside = any(event.get("introduced") == "0" for event in span["events"])
        for at, kind in events:
            if at < mine or (at == mine and kind != "last_affected"):
                inside = kind == "introduced"
        if inside:
            return True
    return False
