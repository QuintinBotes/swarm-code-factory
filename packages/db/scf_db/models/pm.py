"""F18 external PM-adapter models: connections, task links, webhook deliveries.

These extend the integration surface (alongside ``RepositoryConnection`` /
``MCPConnection``) with the durable state F18's bidirectional sync engine needs:

* :class:`PMConnection` — one row per (SCF project <-> external project/team).
* :class:`PMTaskLink`   — durable SCF-task <-> external-issue mapping plus the
  watermarks/hashes that drive loop suppression and conflict detection.
* :class:`PMWebhookDelivery` — inbound idempotency + audit dedup.
* :class:`PMDispatchQueueEntry` — a labelled issue waiting for a dispatch slot.
* :class:`PMDispatchPause` — issue dispatch paused for a workspace.

Secrets are **never** stored here: ``credential_ref`` / ``webhook_secret_ref``
reference the F37 vault only.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import ScfModel, WorkspaceScopedModel, enum_type, json_type
from scf_db.models.enums import (
    PMAuthType,
    PMConflictPolicy,
    PMConnectionStatus,
    PMDeliveryStatus,
    PMProvider,
    PMSyncDirection,
    PMSyncState,
)


class PMConnection(WorkspaceScopedModel):
    """A connected external PM project/team synced to an SCF project.

    A project may hold several connections of one provider (several boards);
    one board (provider + external key) connects once per workspace.
    """

    __tablename__ = "pm_connection"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "external_project_key",
            name="uq_pm_connection_workspace_provider_extkey",
        ),
        Index("ix_pm_connection_workspace_status", "workspace_id", "status"),
    )

    provider: Mapped[PMProvider] = mapped_column(enum_type(PMProvider), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    external_base_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    jira_cloud_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_project_key: Mapped[str] = mapped_column(String(255), nullable=False)
    external_project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    auth_type: Mapped[PMAuthType] = mapped_column(
        enum_type(PMAuthType), default=PMAuthType.OAUTH, nullable=False
    )
    credential_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    account_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    granted_scopes: Mapped[list[str]] = mapped_column(json_type(), default=list, nullable=False)
    sync_direction: Mapped[PMSyncDirection] = mapped_column(
        enum_type(PMSyncDirection), default=PMSyncDirection.BIDIRECTIONAL, nullable=False
    )
    conflict_policy: Mapped[PMConflictPolicy] = mapped_column(
        enum_type(PMConflictPolicy), default=PMConflictPolicy.EXTERNAL_WINS, nullable=False
    )
    status_map: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    priority_map: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    field_map: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    webhook_secret_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_webhook_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    outbound_cursor_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    outbound_cursor_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    status: Mapped[PMConnectionStatus] = mapped_column(
        enum_type(PMConnectionStatus), default=PMConnectionStatus.PENDING, nullable=False
    )
    last_health_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_health_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_full_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    config: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    # #380 polling: when the board was last polled, the provider ``updated_at``
    # it has been polled up to, when a rate limit lets it be polled again, and
    # trigger labels polling found that no delivery or run ever answered.
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    poll_cursor_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    poll_blocked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    missed_triggers: Mapped[list[dict[str, Any]] | None] = mapped_column(json_type(), nullable=True)


class PMTaskLink(WorkspaceScopedModel):
    """Durable SCF-task <-> external-issue mapping + sync watermarks."""

    __tablename__ = "pm_task_link"
    __table_args__ = (
        UniqueConstraint("connection_id", "external_id", name="uq_pm_task_link_conn_extid"),
        UniqueConstraint("connection_id", "scf_task_id", name="uq_pm_task_link_conn_task"),
        Index("ix_pm_task_link_workspace_state", "workspace_id", "sync_state"),
        Index("ix_pm_task_link_conn_state", "connection_id", "sync_state"),
        Index("ix_pm_task_link_scf_task_id", "scf_task_id"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("pm_connection.id", ondelete="CASCADE"),
        nullable=False,
    )
    scf_task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("task.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[PMProvider] = mapped_column(enum_type(PMProvider), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_key: Mapped[str] = mapped_column(String(255), nullable=False)
    external_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scf_version_at_sync: Mapped[int | None] = mapped_column(Integer, nullable=True)
    external_updated_at_at_sync: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_outbound_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_inbound_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sync_state: Mapped[PMSyncState] = mapped_column(
        enum_type(PMSyncState), default=PMSyncState.SYNCED, nullable=False
    )
    conflict_detail: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class PMWebhookDelivery(ScfModel):
    """Inbound webhook idempotency + audit dedup (not workspace-scoped; survives
    connection deletion via ``ON DELETE SET NULL``)."""

    __tablename__ = "pm_webhook_delivery"
    __table_args__ = (
        UniqueConstraint("delivery_id", name="uq_pm_webhook_delivery_delivery_id"),
        Index("ix_pm_webhook_delivery_conn_received", "connection_id", "received_at"),
        # #380: the reprocess sweep finds old ``received`` rows through this.
        Index("ix_pm_webhook_delivery_status_received", "status", "received_at"),
    )

    provider: Mapped[PMProvider] = mapped_column(enum_type(PMProvider), nullable=False)
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("pm_connection.id", ondelete="SET NULL"),
        nullable=True,
    )
    delivery_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    signature_valid: Mapped[bool] = mapped_column(default=False, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[PMDeliveryStatus] = mapped_column(
        enum_type(PMDeliveryStatus), default=PMDeliveryStatus.RECEIVED, nullable=False
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # #380: the parsed, secret-free webhook hint (label / sender / repository),
    # so a reprocessed row can still dispatch; and when a worker claimed it.
    hint: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PMDispatchQueueEntry(WorkspaceScopedModel):
    """A labelled issue that found its connection at the run cap (#386).

    Picked by ``priority`` (lower first, unprioritised last), then ``labelled_at``.
    ``reason`` says why it waits; a dropped entry keeps its drop reason and
    ``dropped_at``. A started entry is deleted: its run records the delivery.
    """

    __tablename__ = "pm_dispatch_queue_entry"
    __table_args__ = (
        UniqueConstraint("connection_id", "delivery_id", name="uq_pm_dispatch_queue_conn_delivery"),
        Index("ix_pm_dispatch_queue_conn_pick", "connection_id", "priority", "labelled_at"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("pm_connection.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    labelled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(255), nullable=False)
    #: The delivery's dispatch hints, so a later start re-runs every guard.
    payload: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    dropped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PMDispatchPause(WorkspaceScopedModel):
    """Issue dispatch is paused for every PM connection of the workspace (#393).

    Set when a run finds the model provider out of credit or quota; while it
    exists labelled issues are queued, not started. Deleted when a person resumes.
    """

    __tablename__ = "pm_dispatch_pause"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_pm_dispatch_pause_workspace"),)

    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    paused_by: Mapped[str] = mapped_column(String(255), nullable=False)
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)


#: The order the worker picks queued entries in, and the queue API lists them in.
QUEUE_PICK_ORDER = (
    PMDispatchQueueEntry.priority.asc().nulls_last(),
    PMDispatchQueueEntry.labelled_at.asc(),
    PMDispatchQueueEntry.id.asc(),
)


__all__ = [
    "QUEUE_PICK_ORDER",
    "PMConnection",
    "PMDispatchPause",
    "PMDispatchQueueEntry",
    "PMTaskLink",
    "PMWebhookDelivery",
]
