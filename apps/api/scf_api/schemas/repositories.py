"""Request and response bodies of the repository-connection routes (#372)."""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from scf_contracts.enums import RepoProvider

_HOST = r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:[0-9]{1,5})?$"
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")


def _token(value: SecretStr) -> SecretStr:
    # It becomes a header: checked here, as httpx names a header it refuses with its value.
    if not re.fullmatch(r"[!-~]{1,1024}", value.get_secret_value()):
        raise ValueError("a token has no spaces and only plain characters")
    return value


AccessToken = Annotated[SecretStr, AfterValidator(_token)]


class RepositoryCreate(BaseModel):
    """A repository to register. The host's ids come from the host, never from here."""

    provider: RepoProvider = RepoProvider.GITHUB
    host: str = Field(default="github.com", max_length=255, pattern=_HOST)
    path: str = Field(max_length=255, description="The repository's path, e.g. owner/name")
    default_branch: str | None = Field(default=None, min_length=1, max_length=255)
    #: GitLab only: the access token, kept in the vault.
    token: AccessToken | None = None
    #: GitLab only: a self-managed server's address; gitlab.com without one.
    base_url: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _credentials(self) -> Self:
        if self.provider is RepoProvider.GITLAB:
            if self.token is None:
                raise ValueError("a GitLab project needs an access token")
            if "host" in self.model_fields_set:
                raise ValueError("give a GitLab server's address as base_url, not host")
        elif self.token is not None or self.base_url is not None:
            raise ValueError("token and base_url are for a GitLab project")
        return self

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        segments = value.split("/")
        if len(segments) < 2 or any(
            s in {".", ".."} or not _SEGMENT.fullmatch(s) for s in segments
        ):
            raise ValueError("path must look like owner/name")
        return value


class RepositoryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_branch: str | None = Field(default=None, min_length=1, max_length=255)
    policy_profile_id: uuid.UUID | None = None
    is_active: bool | None = None
    #: Let its runs read documents that belong to the whole workspace.
    workspace_documents: bool | None = None
    #: Replaces a GitLab connection's access token.
    token: AccessToken | None = None


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: RepoProvider
    host: str
    path: str = Field(validation_alias="name")
    repo_id: str
    installation_id: str | None
    default_branch: str
    policy_profile_id: uuid.UUID | None
    is_active: bool
    workspace_documents: bool
