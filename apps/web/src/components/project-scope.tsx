"use client";

import { FolderKanban } from "lucide-react";
import type { ReactNode } from "react";

import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentProject } from "@/lib/api/projects";
import { t } from "@/lib/i18n";

/** Renders a project's screen, with a picker when the workspace has several projects. */
export function ProjectScope({
  client = apiClient,
  children,
}: {
  client?: ScfApiClient;
  children: (projectId: string) => ReactNode;
}) {
  const { query, project, choose } = useCurrentProject(client);

  if (query.isLoading) {
    return (
      <Loading label={t("Loading project…")}>
        <Skeleton className="h-12 w-full" />
      </Loading>
    );
  }
  if (!project && query.isError) {
    return (
      <ErrorState
        title={t("Your projects didn't load")}
        description={t("Check your connection and try again.")}
        onRetry={() => void query.refetch()}
      />
    );
  }
  if (!project) {
    return (
      <EmptyState
        icon={<FolderKanban aria-hidden />}
        title={t("No project yet")}
        description={t("This screen shows one project's work, and this workspace has no project you can see.")}
      />
    );
  }

  const projects = query.data ?? [];
  return (
    <div className="flex h-full flex-col gap-4">
      {projects.length > 1 ? (
        <label className="flex w-fit items-center gap-2 text-sm text-muted-foreground">
          {t("Project")}
          <select
            value={project.id}
            onChange={(e) => choose(e.target.value)}
            className="h-9 rounded-md border border-border bg-card px-2.5 text-sm font-medium text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      {/* Keyed so one project's selection and notices don't carry over to the next. */}
      <div key={project.id} className="min-h-0 flex-1">
        {children(project.id)}
      </div>
    </div>
  );
}
