"""Connecting shared drives and cloud storage as knowledge sources (#780).

What a person fills in is split in two: the place, which the source's ``config`` holds, and
its key, which only the vault holds. No answer, log line or audit entry has the key.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from scf_api.auth.vault import SecretNotFoundError, SecretVault
from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.settings import Settings
from scf_contracts.enums import APIKeyKind
from scf_db.models import KnowledgeSource
from scf_knowledge.drives import Place, is_document, place
from scf_knowledge.fetch import WebClient
from scf_knowledge.web_sources import drive_kind

__all__ = [
    "NOT_PUBLIC",
    "Drive",
    "check_address",
    "first_names",
    "forget_key",
    "keep_key",
    "open_place",
    "open_source",
    "service_client",
    "with_key",
]

#: How many names a person is shown before saving, and how often the place is asked for them.
FIRST_NAMES = 10
MAX_LOOKS = 20
#: What is said of the host of an address that is refused.
NOT_PUBLIC = (
    "is not a public address, which only the operator can allow "
    "(SCF_OUTBOUND_ALLOWLIST or SCF_SSRF_ALLOW_PRIVATE)"
)
#: What of a drive's ``config`` is its place.
_PLACE = {"connector", "url", "bucket", "prefix", "region", "folder"}

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=900)]
Key = Annotated[SecretStr, Field(min_length=1, max_length=10_000)]


class _Drive(BaseModel):
    # A refused body may hold a key: its values are left out of what is raised.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    def config(self) -> dict[str, Any]:
        """The place, without its key."""
        return {k: v for k, v in self if not isinstance(v, SecretStr)}

    def key(self) -> str:
        """The key, as the vault holds it."""
        return json.dumps({k: v.get_secret_value() for k, v in self if isinstance(v, SecretStr)})


class WebDavDrive(_Drive):
    connector: Literal["webdav"]
    #: The address of the folder.
    url: Text
    user: Key
    password: Key

    @property
    def uri(self) -> str:
        return self.url


class S3Drive(_Drive):
    connector: Literal["s3"]
    #: The address of the service, such as ``https://s3.eu-west-1.amazonaws.com``.
    url: Text
    bucket: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,255}$")]
    #: Only what begins with this is read, such as ``docs/``.
    prefix: str = Field(default="", max_length=900)
    region: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")] = "us-east-1"
    access_key: Key
    secret_key: Key

    @property
    def uri(self) -> str:
        return f"{self.url.rstrip('/')}/{self.bucket}/{self.prefix}"


class NotionDrive(_Drive):
    connector: Literal["notion"]
    token: Key

    @property
    def uri(self) -> str:
        return "https://www.notion.so"


class GoogleDriveDrive(_Drive):
    connector: Literal["gdrive"]
    #: The folder's id: what follows ``/folders/`` in its address.
    folder: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,200}$")]
    key_json: Key = Field(alias="key")

    @property
    def uri(self) -> str:
        return f"https://drive.google.com/drive/folders/{self.folder}"

    def key(self) -> str:
        return json.dumps({"key": self.key_json.get_secret_value()})


Drive = Annotated[
    WebDavDrive | S3Drive | NotionDrive | GoogleDriveDrive, Field(discriminator="connector")
]


_DRIVE: TypeAdapter[Drive] = TypeAdapter(Drive)


def with_key(source: KnowledgeSource, key: dict[str, SecretStr]) -> Drive:
    """The place of ``source`` with another key; raises ``ValueError`` when it doesn't fit."""
    place = {k: v for k, v in (source.config or {}).items() if k in _PLACE}
    if key.keys() & _PLACE:
        raise ValueError("only the key can be changed; add another source for another place")
    try:
        return _DRIVE.validate_python({**place, **key})
    except ValidationError as exc:
        wrong = sorted({str(error["loc"][-1]) for error in exc.errors(include_input=False)})
        raise ValueError(f"the key doesn't fit this source: see {', '.join(wrong)}") from None


def check_address(url: str, settings: Settings) -> None:
    """Raise ``ValueError`` for an address that a key is not to be sent to."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host:
        raise ValueError("give an address that begins with https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("give the user name and the password in their own fields")
    if parts.query or parts.fragment:
        raise ValueError("give an address without '?' or '#'")
    known = settings.ssrf_allow_private or host in {h.lower() for h in settings.outbound_allowlist}
    if parts.scheme == "http" and not known:
        raise ValueError(
            "http:// would send the key unencrypted; only the operator can allow it "
            "(SCF_OUTBOUND_ALLOWLIST or SCF_SSRF_ALLOW_PRIVATE)"
        )


def service_client(settings: Settings, **limits: float) -> WebClient:
    """For a service someone connected: a private address only if the operator allows it."""
    return WebClient(
        lambda inner: SsrfPinnedTransport(
            inner=inner,
            allow_private=settings.ssrf_allow_private,
            allowlist=settings.outbound_allowlist,
        ),
        any_port=settings.outbound_allowlist,
        refused=NOT_PUBLIC,
        **limits,
    )


def open_place(drive: Drive, client: WebClient) -> Place:
    """The place that ``drive`` describes; raises ``ValueError`` when its key can't be used."""
    return place(drive.config(), json.loads(drive.key()), client)


def open_source(source: KnowledgeSource, vault: SecretVault, client: WebClient) -> Place:
    """The place of a source that is there, asked with the key in the vault."""
    config = source.config or {}
    try:
        key = vault.get_secret(source.workspace_id, uuid.UUID(str(config.get("secret_ref"))))
    except (SecretNotFoundError, ValueError) as exc:
        raise ValueError("the key of this source could not be read; give it again") from exc
    return place(config, json.loads(key), client)


def first_names(found: Place) -> list[str]:
    """The names of the first files that would be read."""
    names: list[str] = []
    cursor = None
    for _ in range(MAX_LOOKS):
        items, cursor = found.items(cursor)
        names += [item.title or item.uri for item in items if is_document(item.uri)]
        if cursor is None or len(names) >= FIRST_NAMES:
            break
    return names[:FIRST_NAMES]


def keep_key(source: KnowledgeSource, drive: Drive, vault: SecretVault) -> None:
    """Put the key of ``source`` in the vault: a new one, or in the place of the one it has."""
    ref = (source.config or {}).get("secret_ref")
    if ref is not None:
        try:
            vault.rotate_secret(
                workspace_id=source.workspace_id,
                secret_id=uuid.UUID(str(ref)),
                new_secret=drive.key(),
            )
            return
        except SecretNotFoundError:
            pass  # it was deleted: a new one then
    info = vault.put_secret(
        workspace_id=source.workspace_id,
        name=f"knowledge:{drive.connector}:{source.name}"[:255],
        secret=drive.key(),
        kind=APIKeyKind.INTEGRATION_TOKEN,
        provider=drive.connector,
    )
    source.config = {**(source.config or {}), "secret_ref": str(info.id)}


def forget_key(source: KnowledgeSource, vault: SecretVault) -> None:
    """Delete the key of ``source``, if it has one."""
    ref = (source.config or {}).get("secret_ref")
    if drive_kind(source) is None or ref is None:
        return
    with contextlib.suppress(SecretNotFoundError):  # it is gone already
        vault.delete_secret(source.workspace_id, uuid.UUID(str(ref)))
