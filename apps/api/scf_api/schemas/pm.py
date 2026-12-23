"""Request/response models for the PM-adapter router (F18).

These are the API-boundary DTOs. Secrets (API tokens, OAuth bundles, webhook
secrets) are **never** included in any response — only redaction-safe booleans
(``has_credential`` / ``has_webhook_secret``) and the connected account label.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from scf_contracts.legacy_names import LEGACY_RUN_LABEL, RUN_LABEL, warn_once
from scf_contracts.pm import GenericAdapterConfig, StatusCategory
from scf_db.models.enums import (
    PMAuthType,
    PMConflictPolicy,
    PMConnectionStatus,
    PMProvider,
    PMSyncDirection,
    PMSyncState,
)

#: Trackers whose label-added updates may start a run (#378).
LABEL_TRIGGER_PROVIDERS = frozenset(
    {PMProvider.GITHUB_ISSUES, PMProvider.JIRA, PMProvider.LINEAR, PMProvider.GITLAB}
)

#: The provider's stable user id an ``allowed_senders`` entry must be (#378):
#: never a display name or an email. GitHub Issues keeps matching logins.
_SENDER_ID_FORMATS = {
    PMProvider.JIRA: re.compile(r"[A-Za-z0-9:_-]{1,128}"),  # Atlassian accountId
    PMProvider.LINEAR: re.compile(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    ),
    PMProvider.GITLAB: re.compile(r"[1-9][0-9]{0,18}"),  # numeric user id
}


def check_sender_ids(provider: PMProvider | str, dispatch: PMDispatchConfig) -> None:
    """Raise ``ValueError`` when an allowed sender is not ``provider``'s user id format."""
    pattern = _SENDER_ID_FORMATS.get(PMProvider(provider))
    bad = [s for s in dispatch.allowed_senders if pattern and not pattern.fullmatch(s)]
    if bad:
        raise ValueError(
            f"allowed_senders must be {PMProvider(provider).value} user ids, not {bad[0]!r}"
        )


class PMTriageConfig(BaseModel):
    """Duplicate and already-fixed checks on newly opened issues (#398).

    ``threshold`` is the cosine similarity a passage must reach in the
    knowledge vector leg; the default is set by the evaluation in
    ``apps/worker/tests/test_triage.py``.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    label: str = Field(default="scf:possible-duplicate", min_length=1, max_length=100)
    threshold: float = Field(default=0.65, gt=0, le=1)


class PMDispatchConfig(BaseModel):
    """Issue-driven dispatch config (spec M, M3).

    Persisted at ``PMConnection.config["dispatch"]`` and validated here at the
    API boundary (create + patch); the worker re-validates the stored copy and
    fails closed on anything invalid (ADR-0007). ``enabled`` alone is not
    enough to start a run: the board's routes must give the issue one connected
    repository (``/integration/routes``, #374), and the webhook sender must be
    listed in ``allowed_senders``. On GitHub Issues the sender must also hold at
    least ``min_sender_permission`` on that repository, as GitHub reports it at
    dispatch time, and an empty ``allowed_senders`` lets that permission alone
    decide (#391). For other trackers an empty list allows nobody.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    label: str = Field(default=RUN_LABEL, min_length=1, max_length=100)
    allowed_senders: list[str] = Field(
        default_factory=list,
        description=(
            "Who may start a run with the label. On GitHub Issues an empty list lets "
            "min_sender_permission alone decide; on other trackers it allows nobody."
        ),
    )
    min_sender_permission: Literal["write", "maintain", "admin"] = Field(
        default="write",
        description=(
            "GitHub Issues: the least the label's sender must hold on the run's "
            "repository, as GitHub reports it when the label is added."
        ),
    )
    max_active_runs: int = Field(default=2, ge=1, le=10)
    #: An issue labelled ``<prefix><n>`` waits in the dispatch queue at priority
    #: ``n`` (lower first); an issue without one waits behind every prioritised one.
    priority_label_prefix: str = Field(default="priority:", min_length=1, max_length=50)
    # Spec M (M2): the one tracker status SCF may set on its own — the SCF
    # status *category* mapped through the connection's status map when a run
    # opens a pull request; ``None`` means SCF never transitions the issue.
    status_on_pr_opened: StatusCategory | None = None
    triage: PMTriageConfig = Field(default_factory=PMTriageConfig)

    @model_validator(mode="before")
    @classmethod
    def _no_repository(cls, data: object) -> object:
        if isinstance(data, dict) and "repository" in data:
            raise ValueError(
                "dispatch.repository was replaced by board routes: "
                "add a route with POST /integration/routes"
            )
        return data

    @property
    def labels(self) -> frozenset[str]:
        """The labels that start a run: ``label``, and while it is the default (old or
        new spelling), both ``scf:run`` and the old ``forge:run`` until 0.2.0."""
        if self.label in (RUN_LABEL, LEGACY_RUN_LABEL):
            return frozenset({RUN_LABEL, LEGACY_RUN_LABEL})
        return frozenset({self.label})

    def label_in(self, labels: Iterable[str]) -> bool:
        """Whether ``labels`` carries a run label (case-insensitive)."""
        given = {label.lower() for label in labels}
        if RUN_LABEL in given & self.labels:
            return True
        if self.label.lower() in given and self.label != LEGACY_RUN_LABEL:
            return True
        if LEGACY_RUN_LABEL in given & self.labels:
            warn_once(LEGACY_RUN_LABEL, RUN_LABEL)
            return True
        return False

    def sender_allowed(self, sender_login: str | None, *, empty_allows: bool = False) -> bool:
        """Case-insensitive allow-list check; an empty list allows nobody unless
        ``empty_allows`` (GitHub Issues, where repository permission decides)."""
        if not sender_login:
            return False
        if not self.allowed_senders:
            return empty_allows
        return sender_login.lower() in {s.lower() for s in self.allowed_senders}


class PMConnectionResponse(BaseModel):
    """Redaction-safe view of a ``pm_connection`` row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: PMProvider
    name: str
    project_id: uuid.UUID
    external_base_url: str | None = None
    external_project_key: str
    external_project_id: str
    auth_type: PMAuthType
    account_label: str | None = None
    granted_scopes: list[str] = []
    sync_direction: PMSyncDirection
    conflict_policy: PMConflictPolicy
    status_map: dict = {}
    priority_map: dict = {}
    field_map: dict = {}
    status: PMConnectionStatus
    dispatch: PMDispatchConfig = Field(default_factory=PMDispatchConfig)
    last_health_at: datetime | None = None
    last_full_sync_at: datetime | None = None
    has_credential: bool = False
    has_webhook_secret: bool = False
    #: Where the provider sends events, from ``SCF_PUBLIC_URL``.
    webhook_url: str = ""
    #: Until when SCF answers the provider's request to set a webhook up.
    webhook_setup_until: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PMConnectionWithSecret(PMConnectionResponse):
    """The answer to the admin who just made a webhook secret; no other answer has it."""

    webhook_secret: str


class PMWebhookSecretIn(BaseModel):
    """The webhook secret that the provider made."""

    model_config = ConfigDict(extra="forbid")

    secret: SecretStr = Field(min_length=1, max_length=512)


class PMConnectionDetail(PMConnectionResponse):
    link_counts: dict[str, int] = {}
    # #380 connection health: when the latest webhook arrived and the board
    # was last polled; degraded when no webhook came within the window.
    last_webhook_at: datetime | None = None
    last_polled_at: datetime | None = None
    webhook_degraded: bool = False
    webhook_window_minutes: int
    # Trigger labels polling found that no delivery or run answered. Shown to
    # a person, never acted on.
    missed_triggers: list[dict] = []


class PMConnectionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    status_map: dict | None = None
    priority_map: dict | None = None
    field_map: dict | None = None
    sync_direction: PMSyncDirection | None = None
    conflict_policy: PMConflictPolicy | None = None
    dispatch: PMDispatchConfig | None = None
    enabled: bool | None = None
    webhook_window_minutes: int | None = Field(default=None, ge=5, le=60 * 24 * 30)
    generic_config: GenericAdapterConfig | None = None


class PMLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    scf_task_id: uuid.UUID
    provider: PMProvider
    external_id: str
    external_key: str
    external_url: str
    sync_state: PMSyncState
    last_synced_at: datetime | None = None
    conflict_detail: dict | None = None


class PMQueueEntryResponse(BaseModel):
    """One labelled issue waiting for a dispatch slot, with why it waits."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    external_id: str
    priority: int | None = None
    labelled_at: datetime
    delivery_id: str
    reason: str


class PMDispatchState(BaseModel):
    """Whether issue dispatch runs for the workspace, and who or what paused it (#393)."""

    paused: bool
    reason: str | None = None
    paused_by: str | None = None
    paused_at: datetime | None = None
    run_id: uuid.UUID | None = None


class ResolveConflictRequest(BaseModel):
    winner: Literal["forge", "external"]


class WebhookAck(BaseModel):
    status: str
    delivery_id: str | None = None
