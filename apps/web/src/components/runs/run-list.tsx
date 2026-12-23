"use client";

import { ListTree, Play } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import {
  TONE_BADGE_CLASS,
  runStatusMeta,
} from "@/components/run-trace/step-meta";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useAgentRuns, useCurrentUser } from "@/lib/api/hooks";
import { canRunAgents } from "@/lib/api/rbac";
import { locale, t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { StartRunDialog } from "./start-run-dialog";

/** The workspace's runs, newest first, and the "Start run" action for those allowed to. */
export function RunList({ client = apiClient }: { client?: ScfApiClient }) {
  const router = useRouter();
  const runs = useAgentRuns(client);
  const canStart = canRunAgents(useCurrentUser(client).data?.role);
  const [open, setOpen] = useState(false);

  const startButton = canStart ? (
    <Button type="button" onClick={() => setOpen(true)}>
      <Play className="h-4 w-4" />
      {t("Start run")}
    </Button>
  ) : null;

  return (
    <div className="flex h-full flex-col gap-5">
      <header className="flex items-center justify-between gap-4">
        <h1 className="font-display text-xl font-semibold tracking-tight">{t("Runs")}</h1>
        {startButton}
      </header>

      {runs.isLoading ? (
        <Loading label={t("Loading runs…")}>
          <Skeleton className="h-32 rounded-lg" />
        </Loading>
      ) : runs.isError ? (
        <ErrorState
          title={t("Couldn't load runs")}
          description={t("The run list is temporarily unavailable.")}
          onRetry={() => void runs.refetch()}
        />
      ) : (runs.data ?? []).length === 0 ? (
        <EmptyState
          data-testid="runs-empty"
          icon={<ListTree />}
          title={t("No runs yet")}
          description={t("Use Start run to have an agent work on an issue from a connected tracker.")}
          action={startButton}
        />
      ) : (
        <table className="w-full text-sm">
          <thead className="text-left text-xs uppercase tracking-wide text-muted-foreground">
            <tr>
              <th className="px-3 py-2 font-medium">{t("Status")}</th>
              <th className="px-3 py-2 font-medium">{t("Issue")}</th>
              <th className="px-3 py-2 font-medium">{t("Started")}</th>
            </tr>
          </thead>
          <tbody>
            {(runs.data ?? []).map((run) => {
              const status = runStatusMeta(run.status);
              return (
                <tr key={run.id} className="border-t border-border hover:bg-accent/40">
                  <td className="px-3 py-2">
                    <span
                      className={cn(
                        "rounded-full border px-2 py-0.5 text-[11px] font-medium uppercase tracking-wide",
                        TONE_BADGE_CLASS[status.tone],
                      )}
                    >
                      {status.label}
                    </span>
                  </td>
                  <td className="px-3 py-2 font-mono text-xs">
                    <Link
                      href={`/runs/${encodeURIComponent(run.id)}`}
                      className="underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {run.tracker_ref ?? t("Run {id}", { id: run.id.slice(0, 8) })}
                    </Link>
                  </td>
                  <td className="px-3 py-2 text-muted-foreground">
                    <time dateTime={run.created_at}>
                      {new Date(run.created_at).toLocaleString(locale())}
                    </time>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      {canStart ? (
        <StartRunDialog
          open={open}
          onOpenChange={setOpen}
          client={client}
          onStarted={(runId) => {
            setOpen(false);
            router.push(`/runs/${encodeURIComponent(runId)}`);
          }}
        />
      ) : null}
    </div>
  );
}
