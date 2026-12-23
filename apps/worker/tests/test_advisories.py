"""#945: the advisory sources, against recorded OSV shapes (no network)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from scf_policy.dependency_gate import Advisory, LookupTurnedOff
from scf_worker.advisories import OsvApi, OsvMirror, advisory_source


def _record(
    id_: str, name: str, *events: dict[str, str], ecosystem: str = "npm", **fields: Any
) -> dict[str, Any]:
    kind = "ECOSYSTEM" if ecosystem in ("PyPI", "NuGet") else "SEMVER"
    affected = {
        "package": {"ecosystem": ecosystem, "name": name},
        "ranges": [{"type": kind, "events": list(events)}],
    }
    return {"id": id_, "affected": [affected], "database_specific": {"severity": "HIGH"}, **fields}


def test_the_api_is_sent_names_and_versions_only() -> None:
    sent: list[Any] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if "page_token" in sent[-1]:
            return httpx.Response(200, json={"vulns": [_record("GHSA-2", "left-pad")]})
        page = {"vulns": [_record("GHSA-1", "left-pad")], "next_page_token": "p2"}
        return httpx.Response(200, json=page)

    release = ("npm", "left-pad", "1.0.0")
    known = OsvApi(transport=httpx.MockTransport(answer)).known([release])

    assert known == {release: [Advisory("GHSA-1", "high"), Advisory("GHSA-2", "high")]}
    query = {"package": {"ecosystem": "npm", "name": "left-pad"}, "version": "1.0.0"}
    assert sent == [query, {**query, "page_token": "p2"}]


def test_no_advisory_is_an_answer_and_an_error_is_not() -> None:
    release = ("pypi", "rich", None)
    none = OsvApi(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})))
    assert none.known([release]) == {release: []}
    for response in (httpx.Response(503), httpx.Response(200, text="<html>sign in</html>")):
        down = OsvApi(transport=httpx.MockTransport(lambda _, r=response: r))
        with pytest.raises((httpx.HTTPError, ValueError)):
            down.known([release])


def test_a_rating_comes_from_the_advisory_or_the_one_it_is_an_alias_of() -> None:
    records = [
        {"id": "GHSA-1", "database_specific": {"severity": "MODERATE"}},
        {"id": "PYSEC-1", "aliases": ["CVE-1", "GHSA-1"]},
        {"id": "MAL-1"},
        {
            "id": "GHSA-2",
            "withdrawn": "2026-01-01T00:00:00Z",
            "database_specific": {"severity": "HIGH"},
        },
        {"id": "PYSEC-2", "aliases": ["GHSA-2"]},  # not withdrawn with its alias
    ]
    source = OsvApi(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"vulns": records}))
    )
    release = ("pypi", "acme", "1.0")
    assert source.known([release])[release] == [
        Advisory("GHSA-1", "medium"),
        Advisory("MAL-1", None),
        Advisory("PYSEC-2", None),
    ]


def _mirror(directory: Path, ecosystem: str, *records: dict[str, Any]) -> OsvMirror:
    (directory / ecosystem).mkdir(parents=True)
    with zipfile.ZipFile(directory / ecosystem / "all.zip", "w") as dump:
        for record in records:
            dump.writestr(f"{record['id']}.json", json.dumps(record))
    return OsvMirror(directory)


FIXED = ({"introduced": "0"}, {"fixed": "1.2.0"})
AGAIN = (*FIXED, {"introduced": "2.0.0"}, {"last_affected": "2.0.5"})


@pytest.mark.parametrize(
    ("ecosystem", "name", "version", "events", "affected"),
    [
        ("npm", "a", "1.1.9", FIXED, True),
        ("npm", "a", "1.2.0", FIXED, False),
        ("npm", "a", "1.2.0-rc.1", FIXED, True),
        ("npm", "a", "1.10.0", FIXED, False),
        ("npm", "a", "2.0.5", AGAIN, True),
        ("npm", "a", "2.0.6", AGAIN, False),
        ("npm", "a", None, FIXED, True),
        ("npm", "b", "1.1.9", FIXED, False),
        ("go", "a", "0.0.0-20230101000000-abcdefabcdef", FIXED, True),
        ("crates", "a", "1.1.0", FIXED, True),
        ("nuget", "A", "1.1.0.4", FIXED, True),
        ("nuget", "A", "1.2.0.0", FIXED, False),
        ("pypi", "A", "1.2rc1", FIXED, True),
        ("pypi", "A", "1.2", FIXED, False),
        ("pypi", "A", "1.1.post1", FIXED, True),
        ("npm", "a", "9.0.0", ({"introduced": "0"}, {"fixed": "unreadable"}), True),
    ],
)
def test_the_mirror_matches_versions_as_the_ecosystem_orders_them(
    tmp_path: Path,
    ecosystem: str,
    name: str,
    version: str | None,
    events: tuple[dict[str, str], ...],
    affected: bool,
) -> None:
    folder = {"pypi": "PyPI", "go": "Go", "crates": "crates.io", "nuget": "NuGet"}
    osv = folder.get(ecosystem, ecosystem)
    source = _mirror(tmp_path, osv, _record("GHSA-1", "a", *events, ecosystem=osv))
    release = (ecosystem, name, version)

    assert source.known([release]) == {release: [Advisory("GHSA-1", "high")] if affected else []}


def test_a_mirror_without_the_ecosystem_or_with_a_broken_dump_does_not_answer(
    tmp_path: Path,
) -> None:
    source = _mirror(tmp_path, "npm")
    with pytest.raises(FileNotFoundError):
        source.known([("pypi", "rich", "1.0")])
    (tmp_path / "npm" / "all.zip").write_bytes(b"half a down")
    with pytest.raises(zipfile.BadZipFile):
        source.known([("npm", "a", "1.0.0")])


def test_the_setting_picks_the_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_OSV_MIRROR_DIR", raising=False)
    assert isinstance(advisory_source(), OsvApi)
    monkeypatch.setenv("SCF_OSV_MIRROR_DIR", str(tmp_path))
    assert isinstance(advisory_source(), OsvMirror)
    # The copy needs no network, so turning the API off leaves it in use.
    monkeypatch.setenv("SCF_OSV_LOOKUP", "false")
    assert isinstance(advisory_source(), OsvMirror)


@pytest.mark.parametrize("value", ["", "true", "ON"])
def test_the_lookup_is_on_by_default(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_OSV_MIRROR_DIR", raising=False)
    monkeypatch.setenv("SCF_OSV_LOOKUP", value)
    assert isinstance(advisory_source(), OsvApi)


@pytest.mark.parametrize("value", ["false", "0", "off", "disabled"])
def test_turned_off_it_answers_nothing(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_OSV_MIRROR_DIR", raising=False)
    monkeypatch.setenv("SCF_OSV_LOOKUP", value)
    with pytest.raises(LookupTurnedOff):
        advisory_source().known([("pypi", "rich", "1.0")])
