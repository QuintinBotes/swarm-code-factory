"use client";

/** One queue of the world page: its first page, more of it, or why there is nothing. */

import type { InfiniteData, UseInfiniteQueryResult } from "@tanstack/react-query";
import type { ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";

import { t } from "@/lib/i18n";

import { errorDetail } from "./world-format";

export function LoadMore({
  query,
}: {
  query: Pick<
    UseInfiniteQueryResult,
    "hasNextPage" | "isFetchingNextPage" | "fetchNextPage"
  >;
}) {
  return query.hasNextPage ? (
    <Button
      type="button"
      variant="outline"
      className="self-center"
      onClick={() => void query.fetchNextPage()}
      disabled={query.isFetchingNextPage}
    >
      {query.isFetchingNextPage ? t("Loading…") : t("Load more")}
    </Button>
  ) : null;
}

export function Paged<P extends { items: unknown[] }>({
  query,
  name,
  icon,
  emptyTitle,
  emptyText,
  children,
}: {
  query: UseInfiniteQueryResult<InfiniteData<P>>;
  /** What it lists, such as "Failed readings". */
  name: string;
  icon: ReactNode;
  emptyTitle: string;
  emptyText: string;
  children: (items: P["items"], pages: P[]) => ReactNode;
}) {
  if (query.isLoading) {
    return (
      <Loading label={t("Loading {name}…", { name: name.toLowerCase() })}>
        <div className="flex flex-col gap-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      </Loading>
    );
  }
  if (!query.data) {
    return (
      <ErrorState
        title={t("{name} didn't load", { name })}
        description={errorDetail(query.error)}
        onRetry={() => void query.refetch()}
      />
    );
  }
  const items = query.data.pages.flatMap((page) => page.items) as P["items"];
  if (items.length === 0) {
    return <EmptyState icon={icon} title={emptyTitle} description={emptyText} />;
  }
  return (
    <div className="flex flex-col gap-3">
      {children(items, query.data.pages)}
      <LoadMore query={query} />
    </div>
  );
}
