"""The daily Slack digest of runs, pull requests and waiting approvals (#395).

* :class:`DigestSettingIn` / :class:`DigestSettingOut` — the workspace setting that
  ``GET`` / ``PUT /integration/slack/digest`` read and write.
* :func:`collect_snapshot` — one workspace's last 24 hours, read through the
  existing readers: :class:`SqlFactoryMetricsReader` for spend and the approval
  repository for pending approvals, plus the change outcomes and runs it names,
  and the inbox's sources for what else waits on a person.
* :func:`build_digest` — the pure function that turns a snapshot into the message.
  Every title goes through the redactor here, and nothing but titles, links,
  statuses and run error reasons is ever read, so issue and pull request bodies
  cannot reach Slack.

The scheduled post (once per workspace and local day) is the worker's
``slack.post_daily_digests`` task.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, BaseModel, Field, field_validator
from sqlalchemy import select

from scf_api.observability.redaction import redact_text
from scf_api.services.approval_repository_db import SqlAlchemyApprovalRepository
from scf_api.services.factory_pause import recent
from scf_api.services.inbox import factory_items, run_items
from scf_api.services.inbox_sources import workspace_source_items
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_approval.models import GateStatus
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    FactoryPause,
    FactoryStop,
    Task,
    WorkflowRun,
)
from scf_db.models.enums import RunStatus
from scf_db.models.factory_metrics import CHANGE_LANDED
from scf_obs.analytics.factory import PRIMARY_ROLE, SqlFactoryMetricsReader

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = [
    "DIGEST_WINDOW",
    "DigestChange",
    "DigestPendingApproval",
    "DigestRun",
    "DigestSettingIn",
    "DigestSettingOut",
    "DigestSnapshot",
    "PagingSettingIn",
    "PagingSettingOut",
    "build_digest",
    "collect_snapshot",
    "due_local_date",
]

DIGEST_WINDOW = timedelta(hours=24)
EMPTY_DAY = "SCF daily digest: nothing happened in the last 24 hours."
_TITLE_MAX = 120
_REASON_MAX = 200
_HH_MM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _one_word(value: str) -> str:
    value = value.strip()
    if not value or any(c.isspace() for c in value):
        raise ValueError("a Slack channel name or id without spaces")
    return value


SlackChannel = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_one_word)]


class DigestSettingIn(BaseModel):
    """What a workspace admin sets: on or off, where, and after what local time."""

    enabled: bool
    channel: SlackChannel
    local_time: str = Field(description="HH:MM on a 24-hour clock, in `timezone`.")
    timezone: str = Field(description="An IANA time zone name, such as Europe/Amsterdam.")

    @field_validator("local_time")
    @classmethod
    def _local_time(cls, value: str) -> str:
        if not _HH_MM.fullmatch(value):
            raise ValueError("local_time must be HH:MM on a 24-hour clock")
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class DigestSettingOut(DigestSettingIn):
    workspace_id: uuid.UUID


class PagingSettingIn(BaseModel):
    """What a workspace admin sets: whether urgent things page, and where (#625)."""

    enabled: bool
    channel: SlackChannel


class PagingSettingOut(PagingSettingIn):
    workspace_id: uuid.UUID


def due_local_date(*, local_time: str, timezone: str, now: datetime) -> date | None:
    """The local day whose digest is due at ``now``, or ``None`` before the set time."""
    local = now.astimezone(ZoneInfo(timezone))
    hour, minute = (int(part) for part in local_time.split(":"))
    return local.date() if local.time() >= time(hour, minute) else None


# --------------------------------------------------------------------------- #
# Snapshot and the pure builder                                               #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DigestChange:
    title: str
    url: str | None = None


@dataclass(frozen=True)
class DigestRun:
    title: str
    #: ``failed`` or ``parked`` (an escalated run waiting on a person).
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class DigestPendingApproval:
    title: str
    requested_at: datetime


@dataclass(frozen=True)
class DigestSnapshot:
    """One workspace's 24 hours ending at ``until``."""

    workspace_id: uuid.UUID
    until: datetime
    merged: list[DigestChange] = field(default_factory=list)
    opened: list[DigestChange] = field(default_factory=list)
    stopped: list[DigestRun] = field(default_factory=list)
    approvals: list[DigestPendingApproval] = field(default_factory=list)
    #: What else waits on a person: how many, by reason (#625).
    waiting: dict[str, int] = field(default_factory=dict)
    #: Each factory pause in force or lifted in the window, as one line (#610).
    pauses: list[str] = field(default_factory=list)
    spend_usd: Decimal = Decimal(0)
    unpriced_cost_events: int = 0


def _clean(text: str, limit: int) -> str:
    """Redacted, one line, at most ``limit`` characters; Slack's link markup escaped."""
    one_line = " ".join(redact_text(text).split())
    if len(one_line) > limit:
        one_line = one_line[: limit - 1] + "…"
    return one_line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _change_line(change: DigestChange) -> str:
    title = _clean(change.title, _TITLE_MAX)
    return f"• <{change.url}|{title}>" if change.url else f"• {title}"


def _waited(since: datetime, until: datetime) -> str:
    minutes = max(0, int((until - since).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h" if hours < 48 else f"{hours // 24}d"


def build_digest(snapshot: DigestSnapshot) -> str:
    """The digest message: one section per non-empty kind, or one line for an empty day."""
    sections: list[str] = []
    if snapshot.pauses:
        lines = [f"• {_clean(line, _REASON_MAX)}" for line in snapshot.pauses]
        sections.append("*Factory pauses*\n" + "\n".join(lines))
    if snapshot.merged:
        lines = [_change_line(c) for c in snapshot.merged]
        sections.append(f"*Merged ({len(lines)})*\n" + "\n".join(lines))
    if snapshot.opened:
        lines = [_change_line(c) for c in snapshot.opened]
        sections.append(
            f"*Pull requests opened and still open ({len(lines)})*\n" + "\n".join(lines)
        )
    if snapshot.stopped:
        lines = []
        for run in snapshot.stopped:
            line = f"• {_clean(run.title, _TITLE_MAX)}: {run.status}"
            if run.reason:
                line += f" ({_clean(run.reason, _REASON_MAX)})"
            lines.append(line)
        sections.append(f"*Runs failed or parked ({len(lines)})*\n" + "\n".join(lines))
    if snapshot.approvals:
        oldest_first = sorted(snapshot.approvals, key=lambda a: a.requested_at)
        lines = [
            f"• {_clean(a.title, _TITLE_MAX)}: waiting {_waited(a.requested_at, snapshot.until)}"
            for a in oldest_first
        ]
        sections.append(f"*Approvals waiting ({len(lines)})*\n" + "\n".join(lines))
    if snapshot.waiting:
        lines = [
            f"• {reason.replace('_', ' ')}: {n}"
            for reason, n in sorted(snapshot.waiting.items(), key=lambda r: (-r[1], r[0]))
        ]
        total = sum(snapshot.waiting.values())
        sections.append(f"*Waiting on a person ({total})*\n" + "\n".join(lines))
    if snapshot.spend_usd or snapshot.unpriced_cost_events:
        spend = f"*Spend:* ${snapshot.spend_usd.quantize(Decimal('0.01'), ROUND_HALF_UP)}"
        if snapshot.unpriced_cost_events:
            spend += f", plus {snapshot.unpriced_cost_events} unpriced usage events not counted"
        sections.append(spend)
    if not sections:
        return EMPTY_DAY
    return "*SCF daily digest: the last 24 hours*\n\n" + "\n\n".join(sections)


# --------------------------------------------------------------------------- #
# Collecting one workspace's snapshot                                         #
# --------------------------------------------------------------------------- #


def _pull_request(holder: Any) -> dict[str, Any] | None:
    pr = holder.get("pull_request") if isinstance(holder, dict) else None
    return pr if isinstance(pr, dict) and pr.get("number") is not None else None


def _url(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def _pause_line(row: FactoryPause | FactoryStop, covers: str) -> str:
    by = f"{row.reason} ({row.paused_by})"
    if row.resumed_at is None:
        return f"paused for {covers}: {by}"
    why = f": {row.resume_reason}" if row.resume_reason else ""
    return f"paused for {covers}: {by}, resumed by {row.resumed_by}{why}"


def collect_snapshot(
    session_factory: sessionmaker[Session], *, workspace_id: uuid.UUID, until: datetime
) -> DigestSnapshot:
    """``workspace_id``'s last 24 hours. Every query is scoped to that workspace."""
    since = until - DIGEST_WINDOW
    cost = (
        SqlFactoryMetricsReader(session_factory)
        .report(workspace_id=workspace_id, since=since, until=until, now=until)
        .cost_per_merged_change
    )
    pending = asyncio.run(
        SqlAlchemyApprovalRepository(session_factory).list(
            workspace_id=workspace_id, status=GateStatus.PENDING
        )
    )
    analytics = build_analytics_service(session_factory)
    with session_factory() as session:
        waiting = Counter(
            item.exception.value
            for item in [
                *run_items(session, workspace_id),
                *factory_items(session, workspace_id),
                *workspace_source_items(session, workspace_id=workspace_id, analytics=analytics),
            ]
            # A run that failed long ago holds nothing up: it is not repeated every day.
            if item.urgency == "blocking" or item.waiting_since >= since
        )
        tasks: dict[uuid.UUID, str] = {}

        def title(task_id: uuid.UUID | None, fallback: str) -> str:
            if task_id is None:
                return fallback
            if task_id not in tasks:
                tasks[task_id] = (
                    session.scalar(
                        select(Task.title).where(
                            Task.id == task_id, Task.workspace_id == workspace_id
                        )
                    )
                    or fallback
                )
            return tasks[task_id]

        merged = [
            DigestChange(
                title=title(run.task_id, f"{outcome.repo_full_name}#{outcome.pr_number}"),
                # shortcut: links assume github.com; read the stored PR url once outcomes keep one.
                url=f"https://github.com/{outcome.repo_full_name}/pull/{outcome.pr_number}",
            )
            for outcome, run in session.execute(
                select(ChangeOutcome, AgentRun)
                .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
                .where(
                    ChangeOutcome.workspace_id == workspace_id,
                    ChangeOutcome.outcome == CHANGE_LANDED,
                    ChangeOutcome.outcome_at >= since,
                    ChangeOutcome.outcome_at < until,
                )
                .order_by(ChangeOutcome.outcome_at)
            )
        ]

        # shortcut: "opened in the window" is the run's or workflow run's last update;
        # store the pull request's opening time if a long-running run is reported twice.
        runs = session.scalars(
            select(AgentRun)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.role == PRIMARY_ROLE,
                AgentRun.updated_at >= since,
                AgentRun.updated_at < until,
            )
            .order_by(AgentRun.updated_at)
        ).all()
        flows = [
            flow
            for flow in session.scalars(
                select(WorkflowRun)
                .where(
                    WorkflowRun.workspace_id == workspace_id,
                    WorkflowRun.updated_at >= since,
                    WorkflowRun.updated_at < until,
                )
                .order_by(WorkflowRun.updated_at)
            )
            if _pull_request(flow.context) is not None
        ]
        members = {
            run_id: flow_id
            for run_id, flow_id in session.execute(
                select(AgentRun.id, AgentRun.workflow_run_id).where(
                    AgentRun.workflow_run_id.in_([f.id for f in flows])
                )
            )
            if flow_id is not None
        }
        # A pull request with an outcome (landed or closed) is no longer open.
        settled = set(
            session.scalars(
                select(ChangeOutcome.agent_run_id).where(
                    ChangeOutcome.agent_run_id.in_([r.id for r in runs] + list(members))
                )
            )
        )
        settled_flows = {members[run_id] for run_id in settled if run_id in members}

        opened: list[DigestChange] = []
        stopped: list[DigestRun] = []
        for run in runs:
            output = run.output or {}
            if run.status in (RunStatus.FAILED, RunStatus.ESCALATED):
                reason = output.get("error")
                stopped.append(
                    DigestRun(
                        title=title(run.task_id, f"Run {str(run.id)[:8]}"),
                        status="failed" if run.status == RunStatus.FAILED else "parked",
                        reason=reason if isinstance(reason, str) and reason else None,
                    )
                )
            pr = _pull_request(output.get("artifacts"))
            if pr is not None and run.workflow_run_id is None and run.id not in settled:
                fallback = f"Pull request #{pr['number']}"
                opened.append(DigestChange(title(run.task_id, fallback), _url(pr.get("url"))))
        for flow in flows:
            pr = _pull_request(flow.context) or {}
            # Nor is one whose run completed, whether or not the host's word came (#614).
            if flow.id not in settled_flows and flow.current_state not in ("merged", "closed"):
                fallback = f"Pull request #{pr['number']}"
                opened.append(DigestChange(title(flow.task_id, fallback), _url(pr.get("url"))))

        pauses = [
            _pause_line(row, covers) for row, covers in recent(session, workspace_id, since=since)
        ]

    return DigestSnapshot(
        workspace_id=workspace_id,
        until=until,
        pauses=pauses,
        merged=merged,
        opened=opened,
        stopped=stopped,
        approvals=[
            DigestPendingApproval(title=a.title or str(a.gate_type), requested_at=a.requested_at)
            for a in pending
            if a.requested_at is not None
        ],
        waiting=dict(waiting),
        spend_usd=Decimal(str(cost.numerator or 0)),
        unpriced_cost_events=cost.unpriced_cost_events,
    )
