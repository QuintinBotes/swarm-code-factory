"""Celery beat schedule for the SCF worker (F19 sandbox reaper).

Registers the periodic ``sandbox.reap_orphans`` beat entry on the shared
``celery_app``. The cadence comes from ``SCF_SANDBOX_REAP_INTERVAL_SECONDS``
(default 300s). Imported via the app ``include`` so the schedule is present
whenever the app is loaded for ``celery beat``.
"""

from __future__ import annotations

import os

from celery.schedules import crontab

from scf_contracts.env import getenv
from scf_worker.celery_app import celery_app

SANDBOX_REAP_TASK = "sandbox.reap_orphans"
# #778: start a sync of every knowledge source whose refresh time has come.
SOURCE_REFRESH_TASK = "scf.knowledge.refresh_sources"
# F40: minute-resolution cron dispatch for SCHEDULED automation rules.
AUTOMATION_SCHEDULED_TASK = "scf.automations.dispatch_due_scheduled"
# #415: dispatch stored triggers whose message was lost; drop old processed ones (every 5m).
AUTOMATION_SWEEP_TASK = "scf.automations.sweep_unprocessed_triggers"
# F26: daily burndown snapshot for every active sprint (workspace-naive UTC).
SPRINT_SNAPSHOT_TASK = "sprint.snapshot_burndown"
# F30: purge expired role grants every 5m (hygiene + audit; expiry is
# authoritative at resolution time, so a missed run never grants stale access).
AUTHZ_PURGE_TASK = "authz.purge_expired_grants"
# F37: revoke expired platform API keys every 15m (hygiene + audit; expiry is
# authoritative at verify time — Security "automatic expiry for agent tokens").
AUTH_PURGE_KEYS_TASK = "auth.purge_expired_keys"
# Delete cached responses to repeated requests past their expiry (daily).
IDEMPOTENCY_PURGE_TASK = "auth.purge_idempotency_keys"
# F32: hourly marketplace catalog sync + update-flag refresh across all workspaces.
MARKETPLACE_SYNC_TASK = "marketplace.sync_all_registries"
MARKETPLACE_REFRESH_TASK = "marketplace.refresh_update_flags"
# F33: 6-hourly SAML IdP metadata refresh (cert rollover) + 15-minute eviction
# of expired saml_replay rows (the no-Redis fallback replay store).
SSO_METADATA_REFRESH_TASK = "sso.refresh_all_saml_metadata"
SSO_REPLAY_CLEANUP_TASK = "sso.cleanup_saml_replay"
# F36: sweep pending approval gates past their expires_at SLA (default 60s).
APPROVAL_EXPIRE_TASK = "approvals.expire_pending"
# F38: sample the MCP freshness-lag gauge per connection (default 60s).
OBS_FRESHNESS_TASK = "obs.refresh_freshness_gauges"
#: #228: close outcome windows and decide change verdicts.
OUTCOME_SWEEP_TASK = "obs.sweep_change_verdicts"
# F39: daily re-walk of every workspace's audit hash chain (tamper detection;
# a break records a critical ``audit.chain_broken`` event).
AUDIT_VERIFY_TASK = "audit.verify_chain_all"
# #239: close out, fail or stop runs launched to a non-inline executor (default 60s).
RUN_RECONCILE_TASK = "agent.reconcile_launched_runs"
# #395: post each workspace's daily Slack digest once its local time has passed
# (default every 5m; the once-a-day key lives in the database, not the beat).
SLACK_DIGEST_TASK = "slack.post_daily_digests"
# #625: send the pages that are due (every minute).
PAGING_TASK = "paging.deliver"
# #380: re-enqueue stuck tracker deliveries; poll boards whose webhooks go quiet.
PM_REPROCESS_TASK = "scf.pm.reprocess_stuck_deliveries"
PM_POLL_TASK = "scf.pm.poll_connections"
# #514: fail inline runs left open past a staleness timeout (every 5m).
STALE_INLINE_SWEEP_TASK = "agent.sweep_stale_inline_runs"
# #208: fail runs whose external runner did not renew its lease (every minute).
EXTERNAL_RUN_SWEEP_TASK = "agent.expire_external_run_leases"
# #195: resume every automatic integration queue with an active entry (default 5m).
INTEGRATION_SWEEP_TASK = "scf.integration.sweep_queues"
# #560: fail knowledge sync runs that reported no progress past a timeout (every 5m).
SYNC_RUN_SWEEP_TASK = "knowledge.sweep_abandoned_sync_runs"
# #781: delete the past passages that are older than a workspace keeps (nightly).
FORGET_PAST_TASK = "scf.knowledge.forget_past"
# #760: queue synced documents and start reading them for facts (every minute).
WORLD_SWEEP_TASK = "scf.world.sweep"
# #612: poll every deployment that waits for its deploy, health or rollback (every 30s).
DEPLOYMENT_RESUME_TASK = "scf.deployments.resume_waiting"
# #615: judge each decided pr gate again, now that its checks have run (every 5m).
AUTONOMY_JUDGE_TASK = "scf.autonomy.judge_decided_gates"
# #624: drop a repository whose policy-approved changes went bad (every 5m), and
# propose the promotions the evidence supports (hourly).
AUTONOMY_FUSE_TASK = "scf.autonomy.check_fuses"
AUTONOMY_PROPOSE_TASK = "scf.autonomy.propose_promotions"
# #627: queue the benchmark checks now due in workspaces that have them on (hourly).
BENCHMARK_CHECK_TASK = "scf.benchmark.check"
# #949: delete what workspaces with a retention setting keep no longer (daily).
RETENTION_TASK = "scf.retention.sweep"


def reap_interval_seconds() -> float:
    return float(getenv("SCF_SANDBOX_REAP_INTERVAL_SECONDS", "300"))


def marketplace_sync_seconds() -> float:
    """Beat cadence for the F32 catalog sync (``MARKETPLACE_SYNC_INTERVAL_MINUTES``)."""
    return float(os.environ.get("MARKETPLACE_SYNC_INTERVAL_MINUTES", "60")) * 60.0


def authz_purge_seconds() -> float:
    """Beat cadence for the F30 expired-grant purge (``SCF_AUTHZ_PURGE_INTERVAL_SECONDS``)."""
    return float(getenv("SCF_AUTHZ_PURGE_INTERVAL_SECONDS", "300"))


def auth_purge_keys_seconds() -> float:
    """Beat cadence for the F37 expired-platform-key purge (default 15m)."""
    return float(getenv("SCF_AUTH_PURGE_KEYS_INTERVAL_SECONDS", "900"))


def mcp_index_poll_seconds() -> float:
    """Beat cadence for the source refresh (``MCP_INDEX_POLL_SECONDS``, from when it was F20's)."""
    return float(os.environ.get("MCP_INDEX_POLL_SECONDS", "300"))


def sso_metadata_refresh_seconds() -> float:
    """Beat cadence for the F33 IdP metadata refresh (default 6h)."""
    return float(getenv("SCF_SSO_METADATA_REFRESH_SECONDS", str(6 * 3600)))


def sso_replay_cleanup_seconds() -> float:
    """Beat cadence for the F33 saml_replay eviction (default 15m)."""
    return float(getenv("SCF_SSO_REPLAY_CLEANUP_SECONDS", "900"))


def approval_expire_seconds() -> float:
    """Beat cadence for the F36 approval-SLA sweep (default 60s)."""
    return float(getenv("SCF_APPROVAL_EXPIRE_INTERVAL_SECONDS", "60"))


def obs_freshness_seconds() -> float:
    """Beat cadence for the F38 MCP freshness-lag gauge sample (default 60s)."""
    return float(getenv("SCF_OBS_FRESHNESS_INTERVAL_SECONDS", "60"))


def outcome_sweep_seconds() -> float:
    """Beat cadence for the change-verdict sweep (default hourly)."""
    return float(getenv("SCF_OUTCOME_SWEEP_INTERVAL_SECONDS", "3600"))


def audit_verify_seconds() -> float:
    """Beat cadence for the F39 audit chain verifier (default daily)."""
    return float(getenv("SCF_AUDIT_VERIFY_INTERVAL_SECONDS", str(24 * 3600)))


def run_reconcile_seconds() -> float:
    """Beat cadence for the launched-run reconciler (default 60s)."""
    return float(getenv("SCF_RUN_RECONCILE_INTERVAL_SECONDS", "60"))


def slack_digest_seconds() -> float:
    """Beat cadence for the #395 daily-digest check (default 5m)."""
    return float(getenv("SCF_SLACK_DIGEST_INTERVAL_SECONDS", "300"))


def pm_reprocess_seconds() -> float:
    """Beat cadence for the stuck tracker delivery sweep (default 5m)."""
    return float(getenv("SCF_PM_REPROCESS_INTERVAL_SECONDS", "300"))


def pm_poll_seconds() -> float:
    """Beat cadence for the tracker board poll (default 15m)."""
    return float(getenv("SCF_PM_POLL_INTERVAL_SECONDS", "900"))


def configure_beat(app: object) -> dict[str, object]:
    """Install the periodic beat entries on ``app`` and return the schedule."""
    schedule = {
        "sandbox-reap-orphans": {
            "task": SANDBOX_REAP_TASK,
            "schedule": reap_interval_seconds(),
        },
        "knowledge-refresh-sources": {
            "task": SOURCE_REFRESH_TASK,
            "schedule": mcp_index_poll_seconds(),
        },
        # F40: dispatch SCHEDULED (cron) automation rules due this minute.
        "automation-dispatch-due-scheduled": {
            "task": AUTOMATION_SCHEDULED_TASK,
            "schedule": crontab(minute="*"),
        },
        "automation-sweep-unprocessed-triggers": {
            "task": AUTOMATION_SWEEP_TASK,
            "schedule": 300.0,
        },
        # F26: snapshot every active sprint's burndown daily at 23:55 UTC.
        "sprint-snapshot-burndown": {
            "task": SPRINT_SNAPSHOT_TASK,
            "schedule": crontab(hour=23, minute=55),
        },
        # F30: purge expired role grants on a fixed cadence (default 5m).
        "authz-purge-expired-grants": {
            "task": AUTHZ_PURGE_TASK,
            "schedule": authz_purge_seconds(),
        },
        # F37: revoke expired platform API keys (agent tokens) on a fixed cadence.
        "auth-purge-expired-keys": {
            "task": AUTH_PURGE_KEYS_TASK,
            "schedule": auth_purge_keys_seconds(),
        },
        # F32: hourly marketplace catalog sync, then recompute update/yank flags.
        "marketplace-sync-all-registries": {
            "task": MARKETPLACE_SYNC_TASK,
            "schedule": marketplace_sync_seconds(),
        },
        "marketplace-refresh-update-flags": {
            "task": MARKETPLACE_REFRESH_TASK,
            "schedule": marketplace_sync_seconds(),
        },
        # F33: refresh SAML IdP metadata (cert rollover) + evict expired replay ids.
        "sso-refresh-saml-metadata": {
            "task": SSO_METADATA_REFRESH_TASK,
            "schedule": sso_metadata_refresh_seconds(),
        },
        "sso-cleanup-saml-replay": {
            "task": SSO_REPLAY_CLEANUP_TASK,
            "schedule": sso_replay_cleanup_seconds(),
        },
        # F36: mark pending approval gates past expires_at as expired.
        "approvals-expire-pending": {
            "task": APPROVAL_EXPIRE_TASK,
            "schedule": approval_expire_seconds(),
        },
        # F38: sample scf_mcp_freshness_lag_seconds per MCP connection.
        "obs-refresh-freshness-gauges": {
            "task": OBS_FRESHNESS_TASK,
            "schedule": obs_freshness_seconds(),
        },
        "obs-sweep-change-verdicts": {
            "task": OUTCOME_SWEEP_TASK,
            "schedule": outcome_sweep_seconds(),
        },
        # F39: daily audit hash-chain integrity re-walk (tamper detection).
        "audit-verify-chain-all": {
            "task": AUDIT_VERIFY_TASK,
            "schedule": audit_verify_seconds(),
        },
        "agent-reconcile-launched-runs": {
            "task": RUN_RECONCILE_TASK,
            "schedule": run_reconcile_seconds(),
        },
        "slack-post-daily-digests": {
            "task": SLACK_DIGEST_TASK,
            "schedule": slack_digest_seconds(),
        },
        "paging-deliver": {
            "task": PAGING_TASK,
            "schedule": 60.0,
        },
        "pm-reprocess-stuck-deliveries": {
            "task": PM_REPROCESS_TASK,
            "schedule": pm_reprocess_seconds(),
        },
        "pm-poll-connections": {
            "task": PM_POLL_TASK,
            "schedule": pm_poll_seconds(),
        },
        "agent-sweep-stale-inline-runs": {
            "task": STALE_INLINE_SWEEP_TASK,
            "schedule": 300.0,
        },
        "agent-expire-external-run-leases": {
            "task": EXTERNAL_RUN_SWEEP_TASK,
            "schedule": 60.0,
        },
        "integration-sweep-queues": {
            "task": INTEGRATION_SWEEP_TASK,
            "schedule": 300.0,
        },
        "deployments-resume-waiting": {
            "task": DEPLOYMENT_RESUME_TASK,
            "schedule": 30.0,
        },
        "autonomy-judge-decided-gates": {
            "task": AUTONOMY_JUDGE_TASK,
            "schedule": 300.0,
        },
        "pm-sweep-intake": {
            "task": "scf.pm.sweep_intake",
            "schedule": 300.0,
        },
        "autonomy-check-fuses": {
            "task": AUTONOMY_FUSE_TASK,
            "schedule": 300.0,
        },
        "autonomy-propose-promotions": {
            "task": AUTONOMY_PROPOSE_TASK,
            "schedule": 3600.0,
        },
        "benchmark-check": {
            "task": BENCHMARK_CHECK_TASK,
            "schedule": 3600.0,
        },
        # At a fixed hour: an interval would start over each time the beat restarts.
        "retention-sweep": {
            "task": RETENTION_TASK,
            "schedule": crontab(hour=3, minute=30),
        },
        "auth-purge-idempotency-keys": {
            "task": IDEMPOTENCY_PURGE_TASK,
            "schedule": crontab(hour=3, minute=15),
        },
        "knowledge-sweep-abandoned-sync-runs": {
            "task": SYNC_RUN_SWEEP_TASK,
            "schedule": 300.0,
        },
        "knowledge-forget-past": {
            "task": FORGET_PAST_TASK,
            "schedule": crontab(hour=3, minute=20),
        },
        "world-sweep": {
            "task": WORLD_SWEEP_TASK,
            "schedule": 60.0,
        },
    }
    existing = dict(getattr(app.conf, "beat_schedule", {}) or {})  # type: ignore[attr-defined]
    existing.update(schedule)
    app.conf.beat_schedule = existing  # type: ignore[attr-defined]
    return existing


BEAT_SCHEDULE = configure_beat(celery_app)

__all__ = [
    "APPROVAL_EXPIRE_TASK",
    "AUDIT_VERIFY_TASK",
    "AUTHZ_PURGE_TASK",
    "AUTH_PURGE_KEYS_TASK",
    "AUTOMATION_SCHEDULED_TASK",
    "AUTOMATION_SWEEP_TASK",
    "AUTONOMY_FUSE_TASK",
    "AUTONOMY_JUDGE_TASK",
    "AUTONOMY_PROPOSE_TASK",
    "BEAT_SCHEDULE",
    "BENCHMARK_CHECK_TASK",
    "DEPLOYMENT_RESUME_TASK",
    "EXTERNAL_RUN_SWEEP_TASK",
    "FORGET_PAST_TASK",
    "IDEMPOTENCY_PURGE_TASK",
    "INTEGRATION_SWEEP_TASK",
    "MARKETPLACE_REFRESH_TASK",
    "MARKETPLACE_SYNC_TASK",
    "OBS_FRESHNESS_TASK",
    "OUTCOME_SWEEP_TASK",
    "PAGING_TASK",
    "PM_POLL_TASK",
    "PM_REPROCESS_TASK",
    "RETENTION_TASK",
    "RUN_RECONCILE_TASK",
    "SANDBOX_REAP_TASK",
    "SLACK_DIGEST_TASK",
    "SOURCE_REFRESH_TASK",
    "SPRINT_SNAPSHOT_TASK",
    "SSO_METADATA_REFRESH_TASK",
    "SSO_REPLAY_CLEANUP_TASK",
    "STALE_INLINE_SWEEP_TASK",
    "SYNC_RUN_SWEEP_TASK",
    "WORLD_SWEEP_TASK",
    "approval_expire_seconds",
    "audit_verify_seconds",
    "auth_purge_keys_seconds",
    "authz_purge_seconds",
    "configure_beat",
    "marketplace_sync_seconds",
    "mcp_index_poll_seconds",
    "obs_freshness_seconds",
    "outcome_sweep_seconds",
    "pm_poll_seconds",
    "pm_reprocess_seconds",
    "reap_interval_seconds",
    "run_reconcile_seconds",
    "slack_digest_seconds",
    "sso_metadata_refresh_seconds",
    "sso_replay_cleanup_seconds",
]
