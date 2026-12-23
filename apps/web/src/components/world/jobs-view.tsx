"use client";

/**
 * The jobs page (`/knowledge/jobs`): the readings, upkeep and syncs of the world
 * model that run, failed or wait, with the reason and the cost. An admin can start
 * one again or cancel it.
 */

import { ListChecks } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/ui/confirm-button";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { WorldJobOut } from "@/lib/api/types";
import { useWorldEdit, useWorldJobs } from "@/lib/api/world";

import { t } from "@/lib/i18n";


import { Paged } from "./paged";
import { errorDetail, formatTimestamp } from "./world-format";

const KINDS: Record<WorldJobOut["kind"], string> = {
  get document() { return t("Reading"); },
  get upkeep() { return t("Upkeep"); },
  get sync() { return t("Sync"); },
};
const STATES: Record<WorldJobOut["state"], string> = {
  get running() { return t("Running"); },
  get failed() { return t("Failed"); },
  get waiting() { return t("Waiting"); },
  get cancelled() { return t("Cancelled"); },
};

/** Retry or cancel, for an admin only. */
export function ChangeJob({
  job,
  change,
  client,
}: {
  job: Pick<WorldJobOut, "kind" | "id" | "name">;
  change: "retry" | "cancel";
  client: ScfApiClient;
}) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const edit = useWorldEdit(client);
  if (!isAdmin) return null;
  const send = () => edit.mutate((api) => api.changeWorldJob(job, change));
  return (
    <div className="flex flex-col items-start gap-1">
      {change === "retry" ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={edit.isPending}
          onClick={send}
        >
          {t("Retry")}{" "}<span className="sr-only">{job.name}</span>
        </Button>
      ) : (
        <ConfirmButton
          label={t("Cancel job")}
          name={job.name}
          pending={edit.isPending}
          onConfirm={send}
        />
      )}
      {edit.isError ? (
        <p role="alert" className="text-sm text-destructive">
          {errorDetail(edit.error)}
        </p>
      ) : null}
    </div>
  );
}

export function JobsView({ client = apiClient }: { client?: ScfApiClient }) {
  const jobs = useWorldJobs(client);
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          {t("Knowledge jobs")}
        </h1>
        <p className="text-sm text-muted-foreground">
          {t("What SCF is reading and keeping up in the background. A cancelled reading leaves nothing behind.")}
        </p>
      </div>
      <Paged
        query={jobs}
        name={t("Jobs")}
        icon={<ListChecks aria-hidden />}
        emptyTitle={t("No background work")}
        emptyText={t("Nothing runs, waits or failed.")}
      >
        {(items: WorldJobOut[]) => (
          <div className="overflow-x-auto rounded-lg border border-border bg-card">
            <table className="w-full text-left text-sm">
              <thead className="text-muted-foreground">
                <tr>
                  {[t("Job"), t("State"), t("Reason"), t("Cost"), t("Since"), t("Actions")].map(
                    (title) => (
                      <th key={title} scope="col" className="px-4 py-2 font-medium">
                        {title}
                      </th>
                    ),
                  )}
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {items.map((job) => (
                  <tr key={`${job.kind}:${job.id}`}>
                    <th scope="row" className="px-4 py-2 font-medium">
                      {job.name}
                      <span className="block font-normal text-muted-foreground">
                        {KINDS[job.kind]}
                      </span>
                    </th>
                    <td className="px-4 py-2">{STATES[job.state]}</td>
                    <td className="px-4 py-2 text-muted-foreground">
                      {job.reason ?? t("None")}
                      {job.next_attempt_at ? (
                        <span className="block">
                          {t("Next try {next_attempt_at}", { next_attempt_at: formatTimestamp(job.next_attempt_at) })}
                        </span>
                      ) : null}
                    </td>
                    <td className="px-4 py-2">
                      {job.cost_usd === null
                        ? t("Not measured")
                        : `$${job.cost_usd.toFixed(4)}`}
                    </td>
                    <td className="px-4 py-2">{formatTimestamp(job.since)}</td>
                    <td className="px-4 py-2">
                      {job.can_retry ? (
                        <ChangeJob job={job} change="retry" client={client} />
                      ) : null}
                      {job.can_cancel ? (
                        <ChangeJob job={job} change="cancel" client={client} />
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Paged>
    </div>
  );
}
