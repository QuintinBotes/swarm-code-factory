import type { ReactNode } from "react";

import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import { ApiError } from "@/lib/api/client";
import { t } from "@/lib/i18n";

/** One titled part of a screen, from one read; a route the API lacks reads "Not available". */
export function Panel<T>({
  title,
  query,
  children,
}: {
  title: string;
  query: {
    isPending: boolean;
    isError: boolean;
    error: Error | null;
    data: T | undefined;
    refetch: () => unknown;
  };
  children: (data: T) => ReactNode;
}) {
  const missing =
    query.error instanceof ApiError &&
    (query.error.status === 404 || query.error.notImplemented);
  return (
    <section aria-label={title} className="flex flex-col gap-2">
      <h2 className="text-sm font-semibold">{title}</h2>
      {query.isPending ? (
        <Skeleton className="h-16 w-full" />
      ) : missing ? (
        <p className="text-sm text-muted-foreground">{t("Not available")}</p>
      ) : query.isError ? (
        <ErrorState
          title={t("Could not load this")}
          description={errorDetail(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : (
        children(query.data as T)
      )}
    </section>
  );
}
