/**
 * Pure, unit-testable helpers for the PM integrations screen: display labels,
 * semantic tones (mapped to design tokens by the view), the sync-health rollup,
 * and the status-map ↔ editor-rows conversion. No React, no styling here.
 */

import type {
  PmConflictPolicy,
  PmConnectionStatus,
  PmProvider,
  PmStatusCategory,
  PmSyncDirection,
  PmSyncState,
} from "@/lib/api/types";
import { t } from "@/lib/i18n";

/** Semantic tone keys; the view maps these to token-based classes. */
export type Tone = "success" | "warning" | "danger" | "info" | "muted";

const PROVIDER_LABELS: Record<PmProvider, string> = {
  jira: "Jira",
  linear: "Linear",
  asana: "Asana",
  monday: "monday.com",
  get github_projects() { return t("GitHub Projects"); },
  get github_issues() { return t("GitHub Issues"); },
  clickup: "ClickUp",
  trello: "Trello",
  gitlab: "GitLab",
  get generic() { return t("Custom (generic)"); },
};

export function providerLabel(provider: PmProvider): string {
  return PROVIDER_LABELS[provider];
}

const SYNC_DIRECTION_LABELS: Record<PmSyncDirection, string> = {
  get bidirectional() { return t("Issues in, run updates out"); },
  get inbound_only() { return t("Inbound only"); },
  get outbound_only() { return t("Outbound only"); },
};

export function syncDirectionLabel(direction: PmSyncDirection): string {
  return SYNC_DIRECTION_LABELS[direction];
}

const SYNC_DIRECTION_HINTS: Record<PmSyncDirection, string> = {
  get bidirectional() {
    return t("Issues come in, and SCF comments on them about its runs. Your edits on the SCF board stay here, unless they win a conflict.");
  },
  get inbound_only() { return t("Issues come in. SCF writes nothing back."); },
  get outbound_only() { return t("SCF comments on issues about its runs. Provider changes are ignored."); },
};

export function syncDirectionHint(direction: PmSyncDirection): string {
  return SYNC_DIRECTION_HINTS[direction];
}

const CONFLICT_POLICY_LABELS: Record<PmConflictPolicy, string> = {
  get forge_wins() { return t("SCF wins"); },
  get external_wins() { return t("Provider wins"); },
  get newest_wins() { return t("Newest wins"); },
  get manual() { return t("Resolve manually"); },
};

export function conflictPolicyLabel(policy: PmConflictPolicy): string {
  return CONFLICT_POLICY_LABELS[policy];
}

const CONFLICT_POLICY_HINTS: Record<PmConflictPolicy, string> = {
  get forge_wins() { return t("SCF's value overwrites the provider on a clash."); },
  get external_wins() { return t("The provider's value overwrites SCF on a clash."); },
  get newest_wins() { return t("The most recently edited side wins automatically."); },
  get manual() { return t("Clashes pause in the conflict inbox for a human call."); },
};

export function conflictPolicyHint(policy: PmConflictPolicy): string {
  return CONFLICT_POLICY_HINTS[policy];
}

const STATUS_CATEGORY_LABELS: Record<PmStatusCategory, string> = {
  get backlog() { return t("Backlog"); },
  get unstarted() { return t("Todo"); },
  get started() { return t("In progress"); },
  get completed() { return t("Done"); },
  get canceled() { return t("Canceled"); },
};

export function statusCategoryLabel(category: PmStatusCategory): string {
  return STATUS_CATEGORY_LABELS[category];
}

interface StatusMeta {
  label: string;
  tone: Tone;
}

const CONNECTION_STATUS_META: Record<PmConnectionStatus, StatusMeta> = {
  connected: { get label() { return t("Connected"); }, tone: "success" },
  pending: { get label() { return t("Pending"); }, tone: "warning" },
  error: { get label() { return t("Error"); }, tone: "danger" },
  disabled: { get label() { return t("Disabled"); }, tone: "muted" },
};

export function connectionStatusMeta(status: PmConnectionStatus): StatusMeta {
  return CONNECTION_STATUS_META[status];
}

const SYNC_STATE_META: Record<PmSyncState, StatusMeta> = {
  synced: { get label() { return t("Synced"); }, tone: "success" },
  pending_out: { get label() { return t("Pending out"); }, tone: "info" },
  pending_in: { get label() { return t("Pending in"); }, tone: "info" },
  conflict: { get label() { return t("Conflict"); }, tone: "warning" },
  error: { get label() { return t("Error"); }, tone: "danger" },
};

export function syncStateMeta(state: PmSyncState): StatusMeta {
  return SYNC_STATE_META[state];
}

/** True once the connection is disabled (its sync is paused). */
export function isConnectionEnabled(status: PmConnectionStatus): boolean {
  return status !== "disabled";
}

export interface LinkRollup {
  total: number;
  synced: number;
  pending: number;
  conflicts: number;
  errors: number;
  /** Fraction (0–1) of links in the healthy `synced` state. */
  healthyFraction: number;
}

/** Roll a `link_counts` map up into the numbers the health strip reports. */
export function summarizeLinks(
  counts: Partial<Record<PmSyncState, number>> | undefined,
): LinkRollup {
  const c = counts ?? {};
  const synced = c.synced ?? 0;
  const pending = (c.pending_out ?? 0) + (c.pending_in ?? 0);
  const conflicts = c.conflict ?? 0;
  const errors = c.error ?? 0;
  const total = synced + pending + conflicts + errors;
  return {
    total,
    synced,
    pending,
    conflicts,
    errors,
    healthyFraction: total === 0 ? 1 : synced / total,
  };
}

export interface StatusMapRow {
  /** The external workflow-state / status name (e.g. "In Review"). */
  external: string;
  /** The normalized SCF category it maps onto. */
  category: string;
}

/** Explode a `status_map` object into editor rows (stable, alphabetical). */
export function statusMapToRows(
  map: Record<string, string> | undefined,
): StatusMapRow[] {
  return Object.entries(map ?? {})
    .map(([external, category]) => ({ external, category }))
    .sort((a, b) => a.external.localeCompare(b.external));
}

/**
 * Collapse editor rows back into a `status_map` object. Rows with a blank
 * external name are dropped; on a duplicate name the last row wins.
 */
export function rowsToStatusMap(rows: StatusMapRow[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    const key = row.external.trim();
    if (key) {
      out[key] = row.category;
    }
  }
  return out;
}

/** Compact, human "time ago" for an ISO timestamp (null → em dash). */
export function relativeTime(
  iso: string | null | undefined,
  now: number = Date.now(),
): string {
  if (!iso) {
    return "—";
  }
  const then = Date.parse(iso);
  if (Number.isNaN(then)) {
    return "—";
  }
  const seconds = Math.round((now - then) / 1000);
  if (seconds < 45) {
    return t("just now");
  }
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) {
    return t("{count}m ago", { count: minutes });
  }
  const hours = Math.round(minutes / 60);
  if (hours < 24) {
    return t("{count}h ago", { count: hours });
  }
  const days = Math.round(hours / 24);
  if (days < 30) {
    return t("{count}d ago", { count: days });
  }
  const months = Math.round(days / 30);
  if (months < 12) {
    return t("{count}mo ago", { count: months });
  }
  return t("{count}y ago", { count: Math.round(months / 12) });
}
