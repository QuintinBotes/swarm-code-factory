"""Shared drives and cloud storage as knowledge sources (#780).

A :class:`Place` lists the files of a WebDAV folder, an S3 bucket, a Notion workspace or a
Google Drive folder, and reads one. :class:`DriveFetcher` makes a knowledge source of it: the
sync asks for a file only when its place says that it changed. Nothing is ever written.

A place that can't be listed in full raises, so its sync fails and what search holds stays.
What it says of an address or a name is not trusted: nothing it answers leads out of the
folder that was asked for, or to another host.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Protocol
from urllib.parse import quote, unquote, unquote_plus, urlencode, urljoin, urlsplit

import jwt
from lxml import etree

from scf_knowledge.chunking import csv_to_markdown
from scf_knowledge.fetch import Fetched, FetchError, TooLargeError, WebClient
from scf_knowledge.html_text import HtmlRefused, read_html
from scf_knowledge.mcp_chunking import McpResourceSnapshot
from scf_knowledge.mcp_indexer import LeftOutError, ResourceRef
from scf_knowledge.sync import NO_FILE_READER, FileReading, decode_text
from scf_reader.client import readable
from scf_reader.kinds import MAX_FILE_BYTES, MAX_TEXT_CHARS, is_picture, is_recording

__all__ = [
    "S3",
    "DriveFetcher",
    "GoogleDrive",
    "Item",
    "Notion",
    "Place",
    "WebDav",
    "is_document",
    "place",
    "sign_s3",
]

#: The files that are text already, by the end of their names.
TEXT_FILES = (".md", ".markdown", ".txt", ".html", ".htm", ".csv")
MAX_TEXT_BYTES = 1_000_000
MAX_ANSWER_BYTES = 25_000_000
#: A longer name is left out: it is kept with every passage.
MAX_NAME = 900
#: The most folders one sync looks into.
MAX_FOLDERS = 5_000
#: The longest a sync waits when a place asks it to slow down, and how often it asks.
MAX_WAIT_SECONDS = 60.0
MAX_TRIES = 4
#: So many files in a row that can't be fetched mean that the place is down.
MAX_FAILED = 3
#: The most files one sync asks for by themselves, to know whether they are gone.
MAX_GONE_CHECKS = 500


@dataclass(frozen=True)
class Item:
    """One file of a place."""

    #: What it is known by in search: its path there.
    uri: str
    #: What the place reads it by.
    ref: str
    #: Another one when the file changed; none if the place doesn't say.
    token: str | None
    size: int | None = None
    url: str | None = None
    title: str | None = None


class Place(Protocol):
    def items(self, cursor: str | None) -> tuple[list[Item], str | None]:
        """Some of its files, and what to ask with for the next ones."""
        ...

    def read(self, item: Item, max_bytes: int) -> bytes: ...


class DriveFetcher:
    """The files of a place that can be read as text, a document each."""

    def __init__(
        self, place: Place, reading: FileReading, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._place, self._reading, self._sleep = place, reading, sleep
        self._items: dict[str, Item] = {}
        self._failed = 0
        #: Only a place that can say of one file whether it is gone is asked before it goes.
        self.gone = self._gone if hasattr(place, "is_gone") else None

    @property
    def partial(self) -> bool:
        """Whether the place says itself that its list is not everything it has."""
        return bool(getattr(self._place, "partial", False))

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]:
        found, following = self._ask(lambda: self._place.items(cursor), listing=True)
        self._items = {
            item.uri: item for item in found if is_document(item.uri, scans=self._reading.scans)
        }
        return [
            ResourceRef(
                uri=uri,
                title=item.title or uri.rsplit("/", 1)[-1],
                url=item.url,
                change_token=item.token,
            )
            for uri, item in self._items.items()
        ], following

    def read_resource(self, uri: str) -> McpResourceSnapshot:
        item = self._items[uri]
        by_reader = readable(uri)
        # Known by what the place says of it, so one that was refused isn't fetched again.
        mark = f"{uri}\0{item.token}" if by_reader and item.token else None
        if mark and (reason := self._reading.refused_before(uri, mark)):
            raise LeftOutError(reason)
        limit = MAX_FILE_BYTES if by_reader else MAX_TEXT_BYTES
        if (item.size or 0) > limit:
            raise LeftOutError("too_large")
        try:
            data = self._ask(lambda: self._place.read(item, limit))
        except TooLargeError as exc:
            raise LeftOutError("too_large") from exc
        except FetchError as exc:
            if exc.status is None or exc.status == 429 or exc.status >= 500:
                self._failed += 1
                if self._failed == MAX_FAILED:
                    raise
            raise LeftOutError(str(exc)) from exc
        self._failed = 0
        title, text = self._text(uri, data, mark) if by_reader else _plain(uri, data)
        return McpResourceSnapshot(
            uri=uri,
            content=text,
            connection_slug="",
            mime_type="text/markdown",
            title=item.title or title or uri.rsplit("/", 1)[-1],
            url=item.url,
        )

    def done(self, *, complete: bool) -> None:
        """Remember what the file reader refused: of every file, or of those that were seen."""
        self._reading.done(None if complete else set(self._reading.refused))

    def _text(self, uri: str, data: bytes, mark: str | None) -> tuple[None, str]:
        text, reason = self._reading.read(uri, data, known_as=mark)
        if text is None:
            raise LeftOutError(reason or NO_FILE_READER)
        return None, text

    def _gone(self, uris: list[str]) -> list[str]:
        """Which of the files that weren't listed are gone, or not shared any more. Those above
        the limit are left to the next syncs; which ones is chance, so that none is always."""
        asked = random.sample(uris, min(len(uris), MAX_GONE_CHECKS))  # nosec B311  # no secret
        is_gone: Callable[[str], bool] = getattr(self._place, "is_gone")  # noqa: B009
        return [uri for uri in asked if self._ask(partial(is_gone, uri), listing=True)]

    def _ask[T](self, call: Callable[[], T], *, listing: bool = False) -> T:
        tries = 0
        while True:
            tries += 1
            try:
                return call()
            except FetchError as exc:
                if exc.status == 401 or (listing and exc.status == 403):
                    raise ValueError(f"access was refused: {exc}") from exc
                wait = exc.retry_after or 5.0
                slow_down = exc.status == 429 or (exc.status == 503 and exc.retry_after is not None)
                if not slow_down or tries == MAX_TRIES or wait > MAX_WAIT_SECONDS:
                    raise
                self._sleep(wait)


def is_document(uri: str, *, scans: bool = False) -> bool:
    """Whether a file of this name is read; a picture only where ``scans`` are."""
    if len(uri) > MAX_NAME:
        return False
    if is_picture(uri):
        return scans
    by_reader = readable(uri) and not is_recording(uri)  # those are only added by hand
    return by_reader or uri.lower().endswith(TEXT_FILES)


def _plain(uri: str, data: bytes) -> tuple[str | None, str]:
    """The title and the text of a file that needs no reader."""
    ending = os.path.splitext(uri)[1].lower()
    if ending in (".html", ".htm") and b"\0" not in data:
        try:
            page = read_html(data)
        except HtmlRefused as exc:
            raise LeftOutError(str(exc)) from exc
        if len(page.text.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
            raise LeftOutError("too_large")
        return page.title, page.text
    text, reason = decode_text(data)
    if text is None:
        raise LeftOutError(reason or "not_text")
    text = csv_to_markdown(text) if ending == ".csv" else text
    if len(text) > MAX_TEXT_CHARS:  # a table is larger than its rows
        raise LeftOutError("too_large")
    return None, text


def place(config: Mapping[str, Any], key: Mapping[str, str], client: WebClient) -> Place:
    """The place of a source's ``config``, asked with ``key``."""
    kind = config["connector"]
    if kind == "webdav":
        return WebDav(client, config["url"], key["user"], key["password"])
    if kind == "s3":
        return S3(
            client,
            config["url"],
            config["bucket"],
            config.get("prefix") or "",
            config["region"],
            key["access_key"],
            key["secret_key"],
        )
    if kind == "notion":
        return Notion(client, key["token"])
    return GoogleDrive(client, config["folder"], key["key"])


def _number(text: str | None) -> int | None:
    return int(text) if text and text.isascii() and text.isdigit() else None


def _xml(answer: Fetched) -> etree._Element:
    # The settings of scf_knowledge.web_sources' parse_feed: no entity, no DTD, nothing fetched.
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(answer.body, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise FetchError("the server's list of files can't be read") from exc
    if root.getroottree().docinfo.doctype:
        raise FetchError("the server's list of files has a DOCTYPE, so it is not read")
    return root


def _json(answer: Fetched) -> dict[str, Any]:
    try:
        found = json.loads(answer.body)
    except (ValueError, RecursionError) as exc:
        raise FetchError("the service gave an answer that is not JSON") from exc
    if not isinstance(found, dict):
        raise FetchError("the service gave an answer that is not a JSON object")
    return found


def _odd(path: str) -> bool:
    """Whether a client would ask for another address than the one ``path`` names."""
    return any(part in (".", "..") for part in path.split("/"))


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


# --- WebDAV ---------------------------------------------------------------- #

_PROPFIND = (
    b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop>'
    b"<d:resourcetype/><d:getetag/><d:getlastmodified/><d:getcontentlength/>"
    b"</d:prop></d:propfind>"
)


class WebDav:
    """A folder on a WebDAV server, such as Nextcloud, with the folders in it."""

    def __init__(self, client: WebClient, url: str, user: str, password: str) -> None:
        parts = urlsplit(url)
        self._client = client
        self._site = f"{parts.scheme}://{parts.netloc}"
        self._root = unquote(parts.path).rstrip("/") + "/"
        self._folders = [self._root]
        self._looked_into = 0
        self._sent = {"authorization": _basic(user, password)}

    def items(self, cursor: str | None) -> tuple[list[Item], str | None]:
        folder = self._folders[-1]
        answer = self._client.request(
            "PROPFIND",
            self._url(folder),
            max_bytes=MAX_ANSWER_BYTES,
            headers={**self._sent, "depth": "1", "content-type": "application/xml"},
            content=_PROPFIND,
        )
        self._folders.pop()  # only now: a folder that has to wait is asked for again
        self._looked_into += 1
        if self._looked_into > MAX_FOLDERS:
            raise FetchError(f"there are more than {MAX_FOLDERS:,} folders")
        found: list[Item] = []
        itself = False
        for response in _xml(answer).iter("{DAV:}response"):
            status = response.findtext("{DAV:}status")
            if status is not None and " 2" not in status:
                raise FetchError(f"The server said {status[:60]} of something in the folder")
            path = unquote(urlsplit(urljoin(answer.url, response.findtext("{DAV:}href", ""))).path)
            itself = itself or path.rstrip("/") == folder.rstrip("/")
            name = path.removeprefix(folder).rstrip("/")
            if not path.startswith(folder) or not name or "/" in name or _odd(name):
                continue  # itself, or not in this folder
            if response.find(".//{DAV:}resourcetype/{DAV:}collection") is not None:
                self._folders.append(f"{folder}{name}/")
                continue
            etag = response.findtext(".//{DAV:}getetag")
            size = response.findtext(".//{DAV:}getcontentlength")
            changed = response.findtext(".//{DAV:}getlastmodified")
            found.append(
                Item(
                    uri=path.removeprefix(self._root),
                    ref=path,
                    token=(etag or (f"{changed}|{size}" if changed else None) or "")[:300] or None,
                    size=_number(size),
                    url=self._url(path),
                )
            )
        if not itself:  # so what it lists is of something else
            raise FetchError("the server's list of files is not of the folder that was asked for")
        return found, "more" if self._folders else None

    def read(self, item: Item, max_bytes: int) -> bytes:
        url = self._url(item.ref)
        return self._client.get(url, max_bytes=max_bytes, headers=self._sent).body

    def _url(self, path: str) -> str:
        return self._site + quote(path)


# --- S3 -------------------------------------------------------------------- #


def _encoded(text: str, *, safe: str = "") -> str:
    """As Signature Version 4 wants it: every byte but the unreserved ones."""
    return quote(text, safe=f"-_.~{safe}")


def sign_s3(
    url: str,
    *,
    access_key: str,
    secret_key: str,
    region: str,
    now: datetime,
    headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The headers of a GET of ``url``, signed with AWS Signature Version 4.

    ``url`` has its path and its query encoded and the query's names in order; ``headers``
    are signed too.
    """
    parts = urlsplit(url)
    moment = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    empty = hashlib.sha256(b"").hexdigest()
    sent = {**(headers or {}), "x-amz-content-sha256": empty, "x-amz-date": moment}
    signed = {"host": parts.netloc.lower(), **sent}
    names = ";".join(sorted(signed))
    lines = "".join(f"{name}:{signed[name]}\n" for name in sorted(signed))
    request = "\n".join(["GET", parts.path or "/", parts.query, lines, names, empty])
    scope = f"{moment[:8]}/{region}/s3/aws4_request"
    hashed = hashlib.sha256(request.encode()).hexdigest()
    key = f"AWS4{secret_key}".encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    to_sign = f"AWS4-HMAC-SHA256\n{moment}\n{scope}\n{hashed}"
    signature = hmac.digest(key, to_sign.encode(), "sha256").hex()
    sent["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope},"
        f"SignedHeaders={names},Signature={signature}"
    )
    return sent


class S3:
    """The objects of a bucket under a prefix, on any service that speaks S3."""

    def __init__(
        self,
        client: WebClient,
        url: str,
        bucket: str,
        prefix: str,
        region: str,
        access_key: str,
        secret_key: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        # The bucket in the path, not in the host's name: every service takes that.
        self._base = f"{url.rstrip('/')}/{_encoded(bucket)}"
        self._client, self._prefix, self._clock = client, prefix, clock
        self._region, self._access_key, self._secret_key = region, access_key, secret_key

    def items(self, cursor: str | None) -> tuple[list[Item], str | None]:
        asked = {"encoding-type": "url", "list-type": "2", "prefix": self._prefix}
        if cursor:
            asked["continuation-token"] = cursor
        query = "&".join(f"{name}={_encoded(asked[name])}" for name in sorted(asked))
        try:
            answer = self._get(f"{self._base}?{query}", MAX_ANSWER_BYTES)
        except FetchError as exc:
            if exc.status in (301, 307, 400):  # what it says to a request for another region
                raise FetchError(f"{exc}: check the address and the region") from exc
            raise
        root = _xml(answer)
        if etree.QName(root).localname != "ListBucketResult":
            raise FetchError("the server's answer is not a list of a bucket")
        name_of = unquote_plus if root.findtext("{*}EncodingType") == "url" else str
        found = []
        for one in root.iterfind("{*}Contents"):
            key = name_of(one.findtext("{*}Key", ""))
            if key and not key.endswith("/") and not _odd(key):
                etag = one.findtext("{*}ETag") or one.findtext("{*}LastModified")
                size = _number(one.findtext("{*}Size"))
                found.append(Item(uri=key, ref=key, token=(etag or "")[:300] or None, size=size))
        following = root.findtext("{*}NextContinuationToken")
        if root.findtext("{*}IsTruncated") == "true" and not following:
            raise FetchError("the server's list of the bucket is not whole")
        return found, following

    def read(self, item: Item, max_bytes: int) -> bytes:
        return self._get(f"{self._base}/{_encoded(item.ref, safe='/')}", max_bytes).body

    def _get(self, url: str, max_bytes: int) -> Fetched:
        headers = sign_s3(
            url,
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
            now=self._clock(),
        )
        return self._client.get(url, max_bytes=max_bytes, headers=headers)


# --- Notion ---------------------------------------------------------------- #

_NOTION = "https://api.notion.com/v1"
_NOTION_VERSION = "2026-03-11"
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")


class Notion:
    """The pages that were shared with a Notion integration, each as its Markdown."""

    def __init__(self, client: WebClient, token: str, *, api: str = _NOTION) -> None:
        self._client, self._api = client, api
        self._sent = {
            "authorization": f"Bearer {token}",
            "notion-version": _NOTION_VERSION,
            "content-type": "application/json",
        }
        self.partial = False

    def items(self, cursor: str | None) -> tuple[list[Item], str | None]:
        asked: dict[str, Any] = {
            "filter": {"property": "object", "value": "page"},
            "page_size": 100,
        }
        if cursor:
            asked["start_cursor"] = cursor
        answer = _json(
            self._client.request(
                "POST",
                f"{self._api}/search",
                max_bytes=MAX_ANSWER_BYTES,
                headers=self._sent,
                content=json.dumps(asked).encode(),
            )
        )
        if (answer.get("request_status") or {}).get("type") == "incomplete":
            self.partial = True
        found = []
        for page in answer.get("results") or []:
            name = str(page.get("id") or "")
            if not _ID.fullmatch(name) or page.get("in_trash"):
                continue
            url = str(page.get("url") or "")
            found.append(
                Item(
                    uri=f"pages/{name}.md",
                    ref=name,
                    token=page.get("last_edited_time"),
                    url=url if url.startswith("https://") else None,
                    title=_notion_title(page) or None,
                )
            )
        return found, answer.get("next_cursor") if answer.get("has_more") else None

    def read(self, item: Item, max_bytes: int) -> bytes:
        page = _json(
            self._client.get(
                f"{self._api}/pages/{item.ref}/markdown",
                max_bytes=MAX_ANSWER_BYTES,
                headers=self._sent,
            )
        )
        if page.get("truncated"):
            raise TooLargeError("Notion gives only a part of it")
        text = str(page.get("markdown") or "").encode("utf-8", "replace")
        if len(text) > max_bytes:
            raise TooLargeError(f"it is larger than {max_bytes:,} bytes")
        return text

    def is_gone(self, uri: str) -> bool:
        """Its search doesn't promise to list every page, so each missing one is asked for."""
        name = uri.removeprefix("pages/").removesuffix(".md")
        url = f"{self._api}/pages/{name}"
        try:
            page = _json(self._client.get(url, max_bytes=MAX_ANSWER_BYTES, headers=self._sent))
        except FetchError as exc:
            if exc.status == 404:
                return True
            raise
        return bool(page.get("in_trash"))


def _notion_title(page: Mapping[str, Any]) -> str:
    for value in (page.get("properties") or {}).values():
        if isinstance(value, dict) and value.get("type") == "title":
            return "".join(str(part.get("plain_text") or "") for part in value["title"])[:1000]
    return ""


# --- Google Drive ---------------------------------------------------------- #

_DRIVE = "https://www.googleapis.com/drive/v3"
_GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"  # nosec B105  # an address
_READ_ONLY = "https://www.googleapis.com/auth/drive.readonly"
_GOOGLE = "application/vnd.google-apps."
_OFFICE = "application/vnd.openxmlformats-officedocument."
#: What Google's own kinds are read as: the ending, and the type to ask for.
_EXPORTS = {
    f"{_GOOGLE}document": (".md", "text/markdown"),
    f"{_GOOGLE}spreadsheet": (".xlsx", f"{_OFFICE}spreadsheetml.sheet"),
    f"{_GOOGLE}presentation": (".pptx", f"{_OFFICE}presentationml.presentation"),
}
#: A picture that a document is exported with, as text of its own.
_PICTURE = re.compile(rb"^\[[^\]\n]*\]: *<?data:image/[^\n]*$", re.MULTILINE)


class GoogleDrive:
    """A folder in Google Drive with the folders in it, read as a service account."""

    def __init__(
        self,
        client: WebClient,
        folder: str,
        key: str,
        *,
        api: str = _DRIVE,
        token_url: str = _GOOGLE_TOKEN,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client, self._root, self._api, self._token_url = client, folder, api, token_url
        self._clock = clock
        try:
            said = json.loads(key)
            self._account, self._key = str(said["client_email"]), str(said["private_key"])
        except (ValueError, KeyError, TypeError):
            raise ValueError("the key is not the JSON key of a service account") from None
        self._token, self._until = "", 0.0
        self._folders = [folder]
        self._seen = {folder}
        self._checked = False
        self.partial = False

    def items(self, cursor: str | None) -> tuple[list[Item], str | None]:
        if not self._checked:
            asked = {"fields": "mimeType,trashed", "supportsAllDrives": "true"}
            root = _json(self._get(f"files/{self._root}", asked, MAX_ANSWER_BYTES))
            if root.get("mimeType") != f"{_GOOGLE}folder" or root.get("trashed"):
                raise FetchError("this is not a folder, or it is in the bin")
            self._checked = True
        asked = {
            "q": f"'{self._folders[-1]}' in parents and trashed = false",
            "fields": "nextPageToken,incompleteSearch,"
            "files(id,name,mimeType,modifiedTime,md5Checksum,size,webViewLink)",
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if cursor and cursor != "folder":
            asked["pageToken"] = cursor
        answer = _json(self._get("files", asked, MAX_ANSWER_BYTES))
        self.partial = self.partial or bool(answer.get("incompleteSearch"))
        following = answer.get("nextPageToken")
        if not following:
            self._folders.pop()
        found = []
        for file in answer.get("files") or []:
            name, kind = str(file.get("id") or ""), str(file.get("mimeType") or "")
            if not _ID.fullmatch(name) or name in self._seen:
                continue
            if kind == f"{_GOOGLE}folder":
                self._seen.add(name)
                if len(self._seen) > MAX_FOLDERS:
                    raise FetchError(f"there are more than {MAX_FOLDERS:,} folders")
                # Below the one whose pages are still being read.
                self._folders.insert(0, name)
                continue
            ending, export = _EXPORTS.get(kind, ("", ""))
            title = str(file.get("name") or name)
            url = str(file.get("webViewLink") or "")
            found.append(
                Item(
                    # Two files of a folder may have the same name, so its id is in it.
                    uri=f"{name}/{title.replace('/', '_')}{ending}",
                    ref=f"{name}/export?mimeType={quote(export, safe='')}" if export else name,
                    token=file.get("md5Checksum") or file.get("modifiedTime"),
                    size=_number(str(file.get("size") or "")),
                    url=url if url.startswith("https://") else None,
                    title=title,
                )
            )
        return found, following or ("folder" if self._folders else None)

    def read(self, item: Item, max_bytes: int) -> bytes:
        name, _, export = item.ref.partition("/")
        if not export:
            asked = {"alt": "media", "supportsAllDrives": "true"}
            return self._get(f"files/{name}", asked, max_bytes).body
        body = self._get(f"files/{item.ref}", {}, MAX_ANSWER_BYTES).body
        body = _PICTURE.sub(b"", body) if item.uri.endswith(".md") else body
        if len(body) > max_bytes:
            raise TooLargeError(f"it is larger than {max_bytes:,} bytes")
        return body

    def _get(self, path: str, asked: Mapping[str, str], max_bytes: int) -> Fetched:
        url = f"{self._api}/{path}" + (f"?{urlencode(asked)}" if asked else "")
        sent = {"authorization": f"Bearer {self._access()}"}
        return self._client.get(url, max_bytes=max_bytes, headers=sent)

    def _access(self) -> str:
        """A token for an hour, asked for again some minutes before that."""
        now = self._clock()
        if now < self._until:
            return self._token
        claims = {
            "iss": self._account,
            "scope": _READ_ONLY,
            "aud": _GOOGLE_TOKEN,
            "iat": int(now),
            "exp": int(now) + 3600,
        }
        try:
            assertion = jwt.encode(claims, self._key, algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError):
            raise ValueError("the private key of the service account can't be used") from None
        grant = "urn:ietf:params:oauth:grant-type:jwt-bearer"
        body = urlencode({"grant_type": grant, "assertion": assertion}).encode()
        try:
            answer = self._client.request(
                "POST",
                self._token_url,
                max_bytes=MAX_TEXT_BYTES,
                headers={"content-type": "application/x-www-form-urlencoded"},
                content=body,
            )
        except FetchError as exc:
            if exc.status in (400, 403):  # how it says that the key is not valid any more
                raise ValueError(f"access was refused: {exc}") from exc
            raise
        self._token = str(_json(answer).get("access_token") or "")
        self._until = now + 3000
        return self._token
