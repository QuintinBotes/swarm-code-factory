"use client";

import { Factory } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { humanizeKey, relativeTime } from "@/components/approvals/format";
import { formatDuration, formatUsd } from "@/components/observability/observability-metrics";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { WorkflowRunSummary } from "@/lib/api/types";
import { ENDED_RUNS, useWorkflowRuns } from "@/lib/api/workflow-runs";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { changeHref } from "./change-drawer";

const STATIONS = ["spec", "plan", "build", "verify", "review", "done"];

const ENDED = ["succeeded", "failed", "cancelled"];

function isProblem(run: WorkflowRunSummary): boolean {
  return run.status === "failed" || run.waiting_on_person;
}

/** The Factory screen (#621): every governed run in a column for its station. */
export function FactoryScreen({ client = apiClient }: { client?: ScfApiClient }) {
  const query = useWorkflowRuns(client);
  const [chosen, setChosen] = useState("");
  const [problemsOnly, setProblemsOnly] = useState(false);

  if (query.isPending) {
    return <Skeleton className="h-40 w-full" />;
  }
  if (query.isError) {
    return (
      <ErrorState
        title={t("Could not load the runs")}
        description={query.error.message}
        onRetry={() => void query.refetch()}
      />
    );
  }
  const repositories = [...new Set(query.data.map((run) => run.repository ?? ""))]
    .filter(Boolean)
    .sort();
  // A repository with no run left has no option to turn off, so it no longer filters.
  const repository = repositories.includes(chosen) ? chosen : "";
  const shown = query.data.filter(
    (run) =>
      (!repository || run.repository === repository) && (!problemsOnly || isProblem(run)),
  );
  // A line run's own stations, and a stopped run whose station was not recorded.
  const elsewhere = shown.filter((run) => !STATIONS.includes(run.station ?? ""));
  const columns = STATIONS.map((station) => ({
    name: humanizeKey(station),
    runs: shown.filter((run) => run.station === station),
  }));
  if (elsewhere.length > 0) {
    columns.push({ name: t("Elsewhere"), runs: elsewhere });
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">{t("Factory")}</h1>
          <p className="text-sm text-muted-foreground">
            {t("Every run in flight, and the last {count} that ended.", { count: ENDED_RUNS })}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-4 text-sm">
          <label className="flex items-center gap-2">
            {t("Repository")}
            <select
              value={repository}
              onChange={(event) => setChosen(event.target.value)}
              className="h-9 rounded-md border border-input bg-background px-2"
            >
              <option value="">{t("All")}</option>
              {repositories.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={problemsOnly}
              onChange={(event) => setProblemsOnly(event.target.checked)}
            />
            {t("Show only problems")}
          </label>
        </div>
      </div>
      {query.data.length === 0 ? (
        <EmptyState icon={<Factory aria-hidden />} title={t("No runs yet")} />
      ) : (
        <div className="grid items-start gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
          {columns.map(({ name, runs }) => (
            <section key={name} aria-label={name} className="flex min-w-0 flex-col gap-2">
              <h2 className="text-sm font-semibold">
                {name} <span className="text-muted-foreground">({runs.length})</span>
              </h2>
              <ul className="flex flex-col gap-2">
                {runs.map((run) => (
                  <RunCard key={run.id} run={run} />
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}

function RunCard({ run }: { run: WorkflowRunSummary }) {
  const failed = run.status === "failed";
  const ended = ENDED.includes(run.status);
  const label = failed
    ? t("Failed")
    : run.waiting_on_person
      ? t("Needs you")
      : run.status === "cancelled"
        ? t("Cancelled")
        : null;
  const repairs = Math.max(run.attempts - 1, 0);
  return (
    <li
      className={cn(
        "relative flex flex-col gap-1 rounded-md border bg-card p-3 text-xs text-muted-foreground hover:bg-accent",
        failed && "border-danger",
        run.waiting_on_person && "border-needs-you",
      )}
    >
      <Link
        href={changeHref(run.id)}
        scroll={false}
        // Over the whole card, so any of it opens the change.
        className="break-words text-sm font-medium text-foreground after:absolute after:inset-0 after:rounded-md focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-ring"
      >
        {run.title}
      </Link>
      {label ? (
        <span
          className={cn(
            "self-start rounded px-1.5 py-0.5 font-medium",
            failed
              ? "bg-danger text-danger-foreground"
              : run.waiting_on_person
                ? "bg-needs-you text-needs-you-foreground"
                : "bg-muted",
          )}
        >
          {label}
        </span>
      ) : null}
      <span className="break-words">{run.repository ?? t("No repository")}</span>
      {STATIONS.includes(run.station ?? "") ? null : (
        <span>{run.station ? humanizeKey(run.station) : t("Station not recorded")}</span>
      )}
      <span>
        {ended ? t("Ended {updated_at}", { updated_at: relativeTime(run.updated_at) }) : t("Here {station_since}", { station_since: timeSince(run.station_since) })}
      </span>
      <span>
        {repairs === 1 ? t("{repairs} repair · {run}", { repairs, run: cost(run) }) : t("{repairs} repairs · {run}", { repairs, run: cost(run) })}
      </span>
    </li>
  );
}

function timeSince(at: string | null): string {
  return at === null
    ? t("since a time not recorded")
    : t(
      "for {duration}",
      { duration: formatDuration(Math.max(Date.now() - Date.parse(at), 0) / 1000) },
    );
}

function cost(run: WorkflowRunSummary): string {
  if (run.cost_usd === null) {
    return run.unpriced_calls > 0 ? t("cost unknown") : t("no cost yet");
  }
  const known = formatUsd(run.cost_usd);
  return run.unpriced_calls > 0 ? t("{cost} or more", { cost: known }) : known;
}
