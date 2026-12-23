"""The signature of S3 requests, and reading from real WebDAV and S3 servers (#780).

``apps/worker/tests/test_drive_sources.py`` tests whole syncs, against stand-ins.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scf_knowledge.drives import S3, Place, WebDav, sign_s3
from scf_knowledge.fetch import FetchError, WebClient

#: Amazon's example key, in parts so that no secret scanner takes it for a real one.
ACCESS = "AKIA" + "IOSFODNN7" + "EXAMPLE"
SECRET = "/".join(["wJalrXUtnFEMI", "K7MDENG", "bPxRfiCY" + "EXAMPLEKEY"])


@pytest.mark.parametrize(
    ("path", "headers", "signature"),
    [
        (
            "test.txt",
            {"range": "bytes=0-9"},
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        ),
        ("?lifecycle=", {}, "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
        (
            "?max-keys=2&prefix=J",
            {},
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
    ],
)
def test_the_signature_is_the_one_of_amazons_examples(path, headers, signature) -> None:
    # https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
    sent = sign_s3(
        f"https://examplebucket.s3.amazonaws.com/{path}",
        access_key=ACCESS,
        secret_key=SECRET,
        region="us-east-1",
        now=datetime(2013, 5, 24, tzinfo=UTC),
        headers=headers,
    )
    assert sent["authorization"].endswith(f",Signature={signature}")
    assert f"Credential={ACCESS}/20130524/us-east-1/s3/aws4_request," in sent["authorization"]


FILES = {
    "one.md": "The zeppelin leaves at noon.",
    "a folder/deep/notes & more+100%.md": "The harbour closes at dusk.",
    "a folder/überblick.txt": "Nobody is at the pier.",
}


@pytest.fixture
def served(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[tuple[str, Path]]:
    """``rclone serve``: a real server of either protocol, with files under ``bucket/``."""
    rclone = shutil.which("rclone")
    if rclone is None:
        pytest.skip("rclone is not installed")
    for name, text in FILES.items():
        path = tmp_path / "bucket" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    key = {"webdav": ["--user=ann", "--pass=right"], "s3": ["--auth-key=ann,right-key"]}
    server = subprocess.Popen(
        [
            rclone,
            "serve",
            request.param,
            str(tmp_path),
            f"--addr=127.0.0.1:{port}",
            "--config=/dev/null",
            "--dir-cache-time=0s",
            *key[request.param],
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        yield f"http://127.0.0.1:{port}", tmp_path / "bucket"
    finally:
        server.terminate()
        server.wait(10)


def _listed(place: Place) -> dict[str, str]:
    """What a sync would hold: each file's text, by its path."""
    held, cursor = {}, None
    while True:
        items, cursor = place.items(cursor)
        held |= {item.uri: place.read(item, 1000).decode() for item in items}
        if cursor is None:
            return held


def _tokens(place: Place) -> dict[str, str | None]:
    tokens, cursor = {}, None
    while True:
        items, cursor = place.items(cursor)
        tokens |= {item.uri: item.token for item in items}
        if cursor is None:
            return tokens


def _webdav(url: str, password: str) -> WebDav:
    return WebDav(_client(), f"{url}/bucket", "ann", password)


def _s3(url: str, key: str) -> S3:
    return S3(_client(), url, "bucket", "", "us-east-1", "ann", key)


def _client() -> WebClient:
    return WebClient(lambda inner: inner, any_port=["127.0.0.1"])


@pytest.mark.parametrize(
    ("served", "open_with", "right"),
    [("webdav", _webdav, "right"), ("s3", _s3, "right-key")],
    indirect=["served"],
)
def test_a_real_server_is_read_and_says_what_changed(served, open_with, right) -> None:
    url, folder = served
    assert _listed(open_with(url, right)) == FILES
    before = _tokens(open_with(url, right))
    assert None not in before.values()

    (folder / "one.md").write_text("The zeppelin has left already.", encoding="utf-8")
    (folder / "a folder/überblick.txt").unlink()
    after = _tokens(open_with(url, right))
    changed = {name for name in after if after[name] != before[name]}
    assert (changed, before.keys() - after.keys()) == ({"one.md"}, {"a folder/überblick.txt"})

    with pytest.raises((FetchError, ValueError), match=r"40[13]|refused"):
        _listed(open_with(url, "wrong"))
