"""Request and response bodies of the repository-connection routes (#372)."""

from __future__ import annotations

import re
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from scf_contracts.enums import RepoProvider

_HOST = r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:[0-9]{1,5})?$"
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")


class RepositoryCreate(BaseModel):
    """A repository to register. The host's ids come from the host, never from here."""

    provider: RepoProvider = RepoProvider.GITHUB
    host: str = Field(default="github.com", max_length=255, pattern=_HOST)
    path: str = Field(max_length=255, description="The repository's path, e.g. owner/name")
    default_branch: str | None = Field(default=None, min_length=1, max_length=255)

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
