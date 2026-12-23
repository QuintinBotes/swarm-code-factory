"use client";

import Link from "next/link";

import { relativeTime } from "@/components/approvals/format";
import { LifecycleBadge, SeverityBadge } from "@/components/incidents/incident-badges";
import { isResolvedState } from "@/components/incidents/incident-meta";
import {
  formatDuration,
  formatPct,
  formatUsd,
} from "@/components/observability/observability-metrics";
import { useChanges, useFactoryMetrics } from "@/lib/api/changes";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useIncidents } from "@/lib/api/incidents";
import type { Change, FactoryMetric, FactoryMetricsReport } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { Panel } from "./panel";

const VERDICTS: Record<NonNullable<Change["verdict"]>, { label: string; className?: string }> = {
  worked: { get label() { return t("Worked"); }, className: "text-success" },
  failed: { get label() { return t("Failed"); }, className: "text-danger" },
  pending: { get label() { return t("Pending"); } },
  unmeasured: { get label() { return t("Unmeasured"); } },
};

/** The Shipped screen (#622): the factory's numbers, what landed and what is broken. */
export function ShippedScreen({ client = apiClient }: { client?: ScfApiClient }) {
  const metrics = useFactoryMetrics(client);
  const changes = useChanges(client);
  const incidents = useIncidents(undefined, client);
  return (
    <div className="flex flex-col gap-6">
      <div>
        <h1 className="text-xl font-semibold">{t("Shipped")}</h1>
        <p className="text-sm text-muted-foreground">{t("The last 30 days.")}</p>
      </div>
      <Panel title={t("Factory numbers")} query={metrics}>
        {(report) => (
          <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
            {numbers(report).map((number) => (
              <FactoryNumber key={number.name} {...number} />
            ))}
          </dl>
        )}
      </Panel>
      <Panel title={t("Open incidents")} query={incidents}>
        {(all) => {
          const open = all.filter(
            ({ lifecycle_state: state }) => !isResolvedState(state) && state !== "cancelled",
          );
          return open.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("No open incidents.")}</p>
          ) : (
            <ul className="divide-y rounded-md border bg-card">
              {open.map((incident) => (
                <li key={incident.id} className="flex flex-wrap items-center gap-2 p-3 text-sm">
                  <SeverityBadge severity={incident.severity} />
                  <Link href="/incidents" className="font-medium hover:underline">
                    {incident.key} {incident.title}
                  </Link>
                  <LifecycleBadge state={incident.lifecycle_state} />
                  <span className="ml-auto text-xs text-muted-foreground">
                    {relativeTime(incident.created_at)}
                  </span>
                </li>
              ))}
            </ul>
          );
        }}
      </Panel>
      <Panel title={t("Landed changes")} query={changes}>
        {({ items, landed }) => {
          const shown = items.filter(({ outcome }) => outcome === "landed");
          return shown.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("No landed changes.")}</p>
          ) : (
            <>
              <ul className="divide-y rounded-md border bg-card">
                {shown.map((change) => (
                  <ChangeRow key={change.id} change={change} />
                ))}
              </ul>
              {shown.length < landed ? (
                <p className="text-xs text-muted-foreground">
                  {t("The newest {count} of {landed}.", { count: shown.length, landed })}
                </p>
              ) : null}
            </>
          );
        }}
      </Panel>
    </div>
  );
}

interface FactoryNumberProps {
  name: string;
  metric: FactoryMetric;
  value: string;
  /** What the sample counts. */
  of: string;
  note?: string | false;
}

function numbers(report: FactoryMetricsReport): FactoryNumberProps[] {
  const merged = report.autonomous_merge_rate;
  const cost = report.cost_per_merged_change;
  const revert = report.revert_rate;
  const people = report.human_intervention_rate;
  const time = report.cycle_time;
  return [
    {
      name: t("Autonomous merge rate"),
      metric: merged,
      value: formatPct(merged.value),
      of: t("settled attempts"),
    },
    {
      name: t("Cost per merged change"),
      metric: cost,
      value: formatUsd(cost.value),
      of: t("settled attempts"),
      note: cost.unpriced_cost_events > 0 && t(
        "unpriced costs: {unpriced_cost_events}",
        { unpriced_cost_events: cost.unpriced_cost_events },
      ),
    },
    {
      name: t("Revert rate"),
      metric: revert,
      value: formatPct(revert.value),
      of: t("landed changes"),
      note: revert.provisional && t("provisional"),
    },
    {
      name: t("Human intervention rate"),
      metric: people,
      value: formatPct(people.value),
      of: t("settled attempts"),
    },
    {
      name: t("Median cycle time"),
      metric: time,
      value: formatDuration(time.value),
      of: t("landed changes"),
    },
  ];
}

function FactoryNumber({ name, metric, value, of, note }: FactoryNumberProps) {
  return (
    <div className="rounded-md border bg-card p-3">
      <dt className="text-xs text-muted-foreground">{name}</dt>
      <dd className="text-lg font-semibold">{metric.available ? value : t("Not available")}</dd>
      <dd className="text-xs text-muted-foreground">
        {metric.sample_size} {of}
        {note ? `, ${note}` : null}
      </dd>
    </div>
  );
}

function ChangeRow({ change }: { change: Change }) {
  const verdict = change.verdict && VERDICTS[change.verdict];
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1 p-3 text-sm">
      <Link
        href={`/runs/${encodeURIComponent(change.agent_run_id)}`}
        className="break-all font-medium hover:underline"
      >
        {change.repository} #{change.pr_number}
      </Link>
      {verdict ? (
        <span className={cn("text-muted-foreground", verdict.className)}>{verdict.label}</span>
      ) : null}
      {change.reverted ? (
        <span className="text-danger">
          {t("Reverted")}{change.reverted_by_pr_number ? t(" by #{reverted_by_pr_number}", { reverted_by_pr_number: change.reverted_by_pr_number }) : null}
        </span>
      ) : null}
      {change.incidents.map(({ id, title }) => (
        <span key={id} className="text-danger">
          {t("Incident: {title}", { title })}
        </span>
      ))}
      <span className="ml-auto text-xs text-muted-foreground">
        {relativeTime(change.outcome_at)}
      </span>
    </li>
  );
}
