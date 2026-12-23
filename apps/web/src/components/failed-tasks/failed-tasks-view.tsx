"use client";

/**
 * Failed tasks (`/settings/failed-tasks`, #950): background tasks with no retry
 * left. Only admins read them; the API refuses anyone else.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CircleCheck } from "lucide-react";

import { relativeTime } from "@/components/approvals/format";
import { ConfirmButton } from "@/components/ui/confirm-button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { FailedTask } from "@/lib/api/types";
import { t } from "@/lib/i18n";

const KEY = ["failed-tasks"] as const;

export function FailedTasksView({ client = apiClient }: { client?: ScfApiClient }) {
  const tasks = useQuery({ queryKey: KEY, queryFn: () => client.listFailedTasks() });
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          {t("Failed tasks")}
        </h1>
        <p className="text-sm text-muted-foreground">
          {t("Background work that failed and is not tried again by itself. A task may have done part of its work before it failed: a retry does that part again.")}
        </p>
      </div>
      {tasks.isLoading ? (
        <Loading label={t("Loading failed tasks…")}>
          <Skeleton className="h-12 w-full" />
        </Loading>
      ) : tasks.isError || !tasks.data ? (
        <ErrorState
          title={t("Failed tasks didn't load")}
          description={errorDetail(tasks.error)}
          onRetry={() => void tasks.refetch()}
        />
      ) : tasks.data.length === 0 ? (
        <EmptyState icon={<CircleCheck aria-hidden />} title={t("No failed tasks")} />
      ) : (
        <ul className="flex flex-col gap-3">
          {tasks.data.map((task) => (
            <FailedTaskCard key={task.id} task={task} client={client} />
          ))}
        </ul>
      )}
    </div>
  );
}

function FailedTaskCard({ task, client }: { task: FailedTask; client: ScfApiClient }) {
  const queryClient = useQueryClient();
  // A refused action also reloads: another admin may have closed the task.
  const onSettled = () => queryClient.invalidateQueries({ queryKey: KEY });
  const retry = useMutation({ mutationFn: () => client.retryFailedTask(task.id), onSettled });
  const discard = useMutation({ mutationFn: () => client.discardFailedTask(task.id), onSettled });
  const pending = retry.isPending || discard.isPending;
  const error = retry.error ?? discard.error;
  return (
    <li className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="font-mono text-xs text-foreground">{task.task_name}</h2>
        <span className="text-xs text-muted-foreground">
          {task.failures > 1 ? t(
            "Failed {failures} times, last {last_failed_at}",
            { failures: task.failures, last_failed_at: relativeTime(task.last_failed_at) },
          ) : t("Failed {last_failed_at}", { last_failed_at: relativeTime(task.last_failed_at) })}
        </span>
      </div>
      <p className="break-words font-mono text-xs text-danger">{task.error}</p>
      {task.arguments ? (
        <details>
          <summary className="cursor-pointer text-xs text-muted-foreground">{t("Arguments")}</summary>
          <pre className="mt-1 max-h-64 overflow-auto rounded-md bg-muted/40 p-2 text-xs">
            {JSON.stringify(task.arguments, null, 2)}
          </pre>
        </details>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {task.retry_refused ? (
          <p className="text-xs text-muted-foreground">{t("Can't be retried. {retry_refused}", { retry_refused: task.retry_refused })}</p>
        ) : (
          <ConfirmButton
            label={t("Retry")}
            name={task.task_name}
            pending={pending}
            onConfirm={() => retry.mutate()}
          />
        )}
        <ConfirmButton
          label={t("Discard")}
          name={task.task_name}
          pending={pending}
          onConfirm={() => discard.mutate()}
        />
      </div>
      {error ? (
        <p role="alert" className="text-xs text-danger">
          {errorDetail(error)}
        </p>
      ) : null}
    </li>
  );
}
