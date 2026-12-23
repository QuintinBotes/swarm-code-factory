"""Shared drives and cloud storage as knowledge sources (#780), each against a stand-in.

``tests/`` of knowledge-core checks the signature of S3 against Amazon's own examples, and
``test_drives_rclone.py`` reads from real WebDAV and S3 servers.
"""

from __future__ import annotations

import base64
import json
import logging
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, unquote
from xml.sax.saxutils import escape

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.vault import SecretNotFoundError
from scf_contracts import KnowledgeScope
from scf_db.models import KnowledgeSource, RetrievalChunk, Workspace
from scf_knowledge import DeterministicEmbeddingClient, FixtureRerankerClient, KnowledgeService
from scf_knowledge import sync as sync_module
from scf_reader.client import FileRefusedError
from scf_worker.tasks import knowledge_mcp
from scf_worker.tasks.knowledge_mcp import mcp_incremental_sync

WS = uuid.UUID("00000000-0000-0000-0000-000000007811")
MARKER = "marker-key-of-the-drive"


class Standin:
    """A service that holds files: ``{path: (bytes, version)}``."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, int]] = {}
        self.read: list[str] = []
        self.status = 200
        #: The status of one file only.
        self.broken: dict[str, int] = {}
        self.said: list[str] = []

    def put(self, path: str, text: str | bytes) -> None:
        version = self.files.get(path, (b"", 0))[1] + 1
        self.files[path] = (text.encode() if isinstance(text, str) else text, version)

    def reads(self) -> list[str]:
        read, self.read = sorted(self.read), []
        return read

    def file(self, path: str) -> httpx.Response:
        self.read.append(path)
        if path in self.broken:
            return httpx.Response(self.broken[path])
        if path not in self.files:
            return httpx.Response(404)
        return httpx.Response(200, content=self.files[path][0])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.said.append(request.headers.get("authorization", ""))
        answer = httpx.Response(self.status) if self.status != 200 else self.answer(request)
        # As it comes from a socket: the client reads the raw bytes.
        return httpx.Response(
            answer.status_code, headers=answer.headers, stream=httpx.ByteStream(answer.content)
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        raise NotImplementedError


class WebDavServer(Standin):
    config: dict[str, Any] = {"url": "https://cloud.example.com/dav/My files"}  # noqa: RUF012
    key: dict[str, str] = {"user": "ann", "password": MARKER}  # noqa: RUF012
    root = "/dav/My files/"

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode())
        if request.method == "GET":
            return self.file(path.removeprefix(self.root))
        assert (request.method, request.headers["depth"]) == ("PROPFIND", "1")
        folder = path.removeprefix(self.root)
        inside = {name for name in self.files if name.startswith(folder)}
        folders = {
            name[len(folder) :].split("/")[0] for name in inside if "/" in name[len(folder) :]
        }
        rows = [self._row(path, "<D:collection/>")]
        rows += [self._row(f"{path}{name}/", "<D:collection/>") for name in sorted(folders)]
        for name in sorted(inside):
            if "/" not in name[len(folder) :]:
                body, version = self.files[name]
                rows.append(self._row(self.root + name, "", f'"{version}"', len(body)))
        body = f'<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">{"".join(rows)}</D:multistatus>'
        return httpx.Response(207, text=body)

    def _row(self, path: str, kind: str, etag: str = "", size: int = 0) -> str:
        return (
            f"<D:response><D:href>{quote(path)}</D:href><D:propstat><D:prop>"
            f"<D:resourcetype>{kind}</D:resourcetype><D:getetag>{etag}</D:getetag>"
            f"<D:getcontentlength>{size}</D:getcontentlength></D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        )


class S3Server(Standin):
    config: dict[str, Any] = {  # noqa: RUF012
        "url": "https://s3.example.com",
        "bucket": "papers",
        "prefix": "team/",
        "region": "eu-west-1",
    }
    key: dict[str, str] = {"access_key": "someone", "secret_key": MARKER}  # noqa: RUF012

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode().partition("?")[0]).removeprefix("/papers")
        if path:
            return self.file(path.removeprefix("/team/"))
        asked = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        assert (asked["list-type"], asked["prefix"]) == ("2", "team/")
        names = sorted(self.files)
        start = int(asked.get("continuation-token", "0"))
        rows = "".join(
            f"<Contents><Key>{escape(quote('team/' + name).replace('%20', '+'))}</Key>"
            f"<ETag>&quot;{self.files[name][1]}&quot;</ETag>"
            f"<Size>{len(self.files[name][0])}</Size></Contents>"
            for name in names[start : start + 2]
        )
        more = start + 2 < len(names)
        return httpx.Response(
            200,
            text='<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<EncodingType>url</EncodingType><IsTruncated>{str(more).lower()}</IsTruncated>{rows}"
            + (f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else "")
            + "</ListBucketResult>",
        )


class NotionServer(Standin):
    """Its files are pages: ``abc.md`` is the page ``abc``."""

    config: dict[str, Any] = {}  # noqa: RUF012
    key: dict[str, str] = {"token": MARKER}  # noqa: RUF012
    #: Pages that its search leaves out, though they are there.
    hidden: tuple[str, ...] = ()

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["notion-version"] == "2026-03-11"
        path = request.url.path.removeprefix("/v1")
        if path == "/search":
            assert json.loads(request.content)["filter"]["value"] == "page"
            names = [name for name in sorted(self.files) if name not in self.hidden]
            pages = [self._page(name) for name in names]
            return httpx.Response(200, json={"results": pages, "has_more": False})
        name = path.split("/")[2] + ".md"
        if name not in self.files:
            return httpx.Response(404)
        if not path.endswith("/markdown"):
            return httpx.Response(200, json=self._page(name))
        found = self.file(name)
        if found.status_code != 200:
            return found
        return httpx.Response(200, json={"markdown": found.text, "truncated": False})

    def _page(self, name: str) -> dict[str, Any]:
        title = {"type": "title", "title": [{"plain_text": f"Page {name}"}]}
        return {
            "object": "page",
            "id": name.removesuffix(".md"),
            "last_edited_time": f"version {self.files[name][1]}",
            "url": f"https://www.notion.so/{name}",
            "in_trash": False,
            "properties": {"Name": title},
        }


_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _PRIVATE.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()


class DriveServer(Standin):
    """A Google document is a file whose name has no ending."""

    config: dict[str, Any] = {"folder": "top"}  # noqa: RUF012
    key: dict[str, str] = {  # noqa: RUF012
        "key": json.dumps({"client_email": f"{MARKER}@example.com", "private_key": _PEM})
    }

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "oauth2.googleapis.com":
            sent = parse_qs(request.content.decode())["assertion"][0]
            said = jwt.decode(
                sent,
                _PRIVATE.public_key(),
                algorithms=["RS256"],
                audience="https://oauth2.googleapis.com/token",
            )
            assert said["scope"].endswith("drive.readonly")
            return httpx.Response(200, json={"access_token": "one-hour", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer one-hour"
        path = request.url.path.removeprefix("/drive/v3/files").strip("/")
        asked = dict(request.url.params)
        if path == "top":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path:
            name = path.removesuffix("/export")
            if path.endswith("/export"):
                assert asked["mimeType"] == "text/markdown"
            else:
                assert asked["alt"] == "media"
            return self.file(self._named(name))
        parent = asked["q"].split("'")[1]
        folder = "" if parent == "top" else self._named(parent) + "/"
        inside = [name for name in sorted(self.files) if name.startswith(folder)]
        folders = {
            name[len(folder) :].split("/")[0] for name in inside if "/" in name[len(folder) :]
        }
        files = [
            {
                "id": self._id(folder + name),
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
            }
            for name in sorted(folders)
        ]
        for name in inside:
            if "/" not in name[len(folder) :]:
                google = "." not in name
                files.append(
                    {
                        "id": self._id(name),
                        "name": name.rsplit("/", 1)[-1],
                        "mimeType": "application/vnd.google-apps.document" if google else "x/y",
                        "modifiedTime": f"version {self.files[name][1]}",
                        "webViewLink": f"https://drive.google.com/{self._id(name)}",
                    }
                )
        return httpx.Response(200, json={"files": files})

    def _id(self, name: str) -> str:
        return "f" + name.encode().hex()

    def _named(self, id_: str) -> str:
        return bytes.fromhex(id_[1:]).decode()


SERVERS = {"webdav": WebDavServer, "s3": S3Server, "notion": NotionServer, "gdrive": DriveServer}
#: Where a source can have folders and files of several kinds.
FOLDERS = ("webdav", "s3", "gdrive")


class Drive(SimpleNamespace):
    """A source, its stand-in, and the index it is read into."""

    server: Standin
    factory: sessionmaker[Session]
    service: KnowledgeService
    source_id: str

    def sync(self) -> Any:
        return mcp_incremental_sync(
            self.source_id, session_factory=self.factory, store=self.service
        )

    def texts(self) -> str:
        with self.factory() as session:
            return "\n".join(session.scalars(select(RetrievalChunk.content)))


@pytest.fixture
def connect(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], Drive]]:
    factory = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with factory() as session:
        session.add(Workspace(id=WS, name="WS", slug="ws"))
        session.commit()
    monkeypatch.setattr(
        "scf_api.security.ssrf.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.215.14", 0))],
    )

    def make(kind: str) -> Drive:
        server = SERVERS[kind]()
        monkeypatch.setattr(
            "scf_knowledge.fetch._TimedTransport", lambda _c: httpx.MockTransport(server)
        )
        vault = SimpleNamespace(get_secret=lambda *_args: json.dumps(server.key))
        monkeypatch.setattr(knowledge_mcp, "get_auth_service", lambda: SimpleNamespace(vault=vault))
        with factory() as session:
            source = KnowledgeSource(
                workspace_id=WS,
                kind="url",
                name="Drive",
                uri="https://drive.example.com/",
                config={"connector": kind, "secret_ref": str(uuid.uuid4()), **server.config},
            )
            session.add(source)
            session.commit()
            source_id = str(source.id)
        service = KnowledgeService.from_session_factory(
            factory, DeterministicEmbeddingClient(), FixtureRerankerClient()
        )
        return Drive(server=server, factory=factory, service=service, source_id=source_id)

    yield make


@pytest.mark.parametrize("kind", SERVERS)
def test_only_what_changed_is_fetched_and_what_is_gone_goes(connect, kind) -> None:
    drive = connect(kind)
    drive.server.put("one.md", "# One\n\nThe zeppelin leaves at noon.")
    drive.server.put("two.md", "# Two\n\nThe harbour closes at dusk.")
    drive.server.put("three.md", "# Three\n\nNobody is at the pier.")
    report = drive.sync()
    assert (report.error, report.resources_indexed) == (None, 3)
    assert drive.server.reads() == ["one.md", "three.md", "two.md"]
    found = drive.service.search("zeppelin noon", KnowledgeScope(source_ids=[drive.source_id]), k=1)
    assert "zeppelin" in found[0].content
    if kind != "s3":  # a link to it there would have to be signed
        assert found[0].metadata["url"].startswith("https://")

    assert drive.sync().resources_skipped == 3
    assert drive.server.reads() == []

    drive.server.put("two.md", "# Two\n\nThe harbour never closes.")
    del drive.server.files["one.md"]
    report = drive.sync()
    assert (report.error, report.resources_indexed, report.resources_deleted) == (None, 1, 1)
    assert drive.server.reads() == ["two.md"]
    assert "zeppelin" not in drive.texts() and "never closes" in drive.texts()


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("kind", SERVERS)
def test_losing_access_is_a_failed_sync_and_deletes_nothing(connect, kind, status, caplog) -> None:
    drive = connect(kind)
    drive.server.put("one.md", "The zeppelin leaves at noon.")
    drive.sync()
    drive.server.status = status
    with caplog.at_level(logging.DEBUG):
        report = drive.sync()
    assert "access was refused" in report.error
    assert report.resources_deleted == 0
    assert "zeppelin" in drive.texts()
    assert MARKER not in caplog.text + str(report)


@pytest.mark.parametrize("kind", SERVERS)
def test_a_place_that_is_suddenly_empty_deletes_nothing(connect, kind) -> None:
    drive = connect(kind)
    drive.server.put("one.md", "The zeppelin leaves at noon.")
    drive.sync()
    drive.server.files = {}
    assert "they are kept" in drive.sync().error
    assert "zeppelin" in drive.texts()


@pytest.mark.parametrize("kind", SERVERS)
def test_one_file_that_cannot_be_read_stops_no_other_and_keeps_its_text(connect, kind) -> None:
    drive = connect(kind)
    drive.server.put("one.md", "The zeppelin leaves at noon.")
    drive.server.put("two.md", "The harbour closes at dusk.")
    drive.sync()
    drive.server.put("one.md", "Changed.")
    drive.server.put("two.md", "The harbour never closes.")
    drive.server.broken = {"one.md": 403}
    report = drive.sync()
    assert (report.error, report.files_skipped) == (None, {"The server said 403": 1})
    assert "zeppelin" in drive.texts() and "never closes" in drive.texts()
    drive.server.broken = {}
    drive.server.reads()
    drive.sync()
    assert drive.server.reads() == ["one.md"]


def test_a_place_that_is_down_ends_the_sync_soon(connect) -> None:
    drive = connect("webdav")
    for number in range(9):
        drive.server.put(f"{number}.md", "text")
        drive.server.broken[f"{number}.md"] = 500
    assert "500" in drive.sync().error
    assert len(drive.server.reads()) == 3


@pytest.mark.parametrize("kind", FOLDERS)
def test_folders_are_read_and_files_that_are_no_documents_are_not(connect, kind) -> None:
    drive = connect(kind)
    drive.server.put("a folder/deep/notes & more+.md", "The zeppelin leaves at noon.")
    drive.server.put("a folder/tides.csv", "Harbour,Tide\nQuay 7,42 cm\n")
    drive.server.put("page.html", "<title>Pier</title><p>Nobody is at the pier.</p>")
    drive.server.put("program.exe", b"MZ")
    drive.server.put("picture.png", b"\x89PNG")
    drive.server.put("talk.mp3", b"ID3")
    drive.server.put("large.txt", "x" * 1_000_001)
    report = drive.sync()
    assert (report.error, report.files_skipped) == (None, {"too_large": 1})
    assert drive.server.reads() == [
        "a folder/deep/notes & more+.md",
        "a folder/tides.csv",
        # Google's list in this stand-in doesn't say how large a file is.
        *(["large.txt"] if kind == "gdrive" else []),
        "page.html",
    ]
    assert all(words in drive.texts() for words in ("zeppelin", "Quay 7", "at the pier"))


@pytest.mark.parametrize("kind", FOLDERS)
def test_a_pdf_goes_to_the_file_reader_and_a_refused_one_is_fetched_once(
    connect, kind, monkeypatch
) -> None:
    asked = []

    def ask(name: str, data: bytes, **_: object) -> dict[str, Any]:
        asked.append(name)
        if data == b"%PDF-locked":
            raise FileRefusedError("it is locked with a password")
        return {"text": "<!-- page 3 -->\n\nThe zeppelin leaves at noon."}

    monkeypatch.setattr(sync_module.FileReading.__init__, "__kwdefaults__", {"ask": ask})
    drive = connect(kind)
    drive.server.put("good.pdf", b"%PDF-good")
    drive.server.put("locked.pdf", b"%PDF-locked")
    refused = {"it is locked with a password": 1}
    assert drive.sync().files_skipped == refused
    assert sorted(asked) == ["good.pdf", "locked.pdf"]
    found = drive.service.search("zeppelin noon", KnowledgeScope(source_ids=[drive.source_id]), k=1)
    assert found[0].metadata["page"] == 3

    asked.clear()
    drive.server.reads()
    assert drive.sync().files_skipped == refused  # said again, and not fetched again
    assert (drive.server.reads(), asked) == ([], [])

    drive.server.put("locked.pdf", b"%PDF-open")
    assert drive.sync().files_skipped == {}
    assert asked == ["locked.pdf"]


def test_a_page_that_notions_search_leaves_out_is_asked_for_before_it_goes(connect) -> None:
    drive = connect("notion")
    drive.server.put("one.md", "The zeppelin leaves at noon.")
    drive.server.put("two.md", "The harbour closes at dusk.")
    drive.sync()
    drive.server.hidden = ("one.md",)
    assert drive.sync().resources_deleted == 0
    del drive.server.files["one.md"]
    assert drive.sync().resources_deleted == 1
    assert "harbour" in drive.texts()


def test_a_google_document_is_read_as_markdown_without_its_pictures(connect) -> None:
    drive = connect("gdrive")
    picture = "[image1]: <data:image/png;base64," + "A" * 2_000_000 + ">"
    drive.server.put("Plans", f"# Plans\n\nThe zeppelin leaves at noon. ![][image1]\n\n{picture}\n")
    assert drive.sync().files_skipped == {}
    assert "zeppelin" in drive.texts() and "AAAA" not in drive.texts()


ROWS = "<D:multistatus xmlns:D='DAV:'>{}</D:multistatus>"
ELSEWHERE = (
    "<D:response><D:href>/dav/My%20files/</D:href><D:propstat><D:prop><D:resourcetype>"
    "<D:collection/></D:resourcetype></D:prop></D:propstat></D:response>"
    "<D:response><D:href>{}</D:href><D:propstat><D:prop><D:resourcetype/></D:prop>"
    "</D:propstat></D:response>"
)


@pytest.mark.parametrize(
    "href",
    [
        "/etc/passwd.txt",
        "https://other.example.com/dav/other.txt",
        "/dav/My%20files/%2e%2e/x.txt",
        "/dav/My%20files/a/b.txt",
    ],
)
def test_a_webdav_server_cannot_send_the_sync_out_of_its_folder(connect, href) -> None:
    drive = connect("webdav")
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["host"] + request.url.raw_path.decode())
        return httpx.Response(207, text=ROWS.format(ELSEWHERE.format(href)))

    drive.server.answer = answer
    assert drive.sync().resources_seen == 0
    assert asked == ["cloud.example.com/dav/My%20files/"]


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (ROWS.format(""), "not of the folder"),
        ("<!DOCTYPE x [<!ENTITY a 'b'>]><x>&a;</x>", "DOCTYPE"),
        ("no xml", "can't be read"),
        (
            ROWS.format(
                "<D:response><D:href>/dav/My%20files/secret/</D:href>"
                "<D:status>HTTP/1.1 403 Forbidden</D:status></D:response>"
            ),
            "403",
        ),
    ],
)
def test_a_webdav_answer_that_is_not_a_whole_list_fails_the_sync(connect, body, said) -> None:
    drive = connect("webdav")
    drive.server.put("one.md", "The zeppelin leaves at noon.")
    drive.sync()
    drive.server.answer = lambda _request: httpx.Response(207, text=body)
    assert said in drive.sync().error
    assert "zeppelin" in drive.texts()


def test_a_key_that_is_gone_is_a_failed_sync(connect, monkeypatch) -> None:
    drive = connect("s3")

    def gone(*_args: object) -> str:
        raise SecretNotFoundError

    vault = SimpleNamespace(get_secret=gone)
    monkeypatch.setattr(knowledge_mcp, "get_auth_service", lambda: SimpleNamespace(vault=vault))
    assert "give it again" in drive.sync().error


def test_the_key_of_a_webdav_folder_goes_to_its_own_host_only(connect) -> None:
    drive = connect("webdav")
    drive.server.put("one.md", "text")
    own = drive.server.answer
    hosts = []

    def answer(request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        hosts.append((host, "authorization" in request.headers))
        if request.method == "GET" and host == "cloud.example.com":
            return httpx.Response(302, headers={"location": "https://files.example.com/x"})
        return httpx.Response(200, text="moved") if request.method == "GET" else own(request)

    drive.server.answer = answer
    drive.sync()
    assert hosts == [
        ("cloud.example.com", True),
        ("cloud.example.com", True),
        ("files.example.com", False),
    ]
    assert drive.server.said[0] == "Basic " + base64.b64encode(f"ann:{MARKER}".encode()).decode()
