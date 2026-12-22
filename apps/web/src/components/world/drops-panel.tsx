"use client";

/**
 * The Thrown out tab: what was read in documents and not kept, newest first,
 * with the words it came from, why it was thrown out and the document.
 */

import { Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useWorldDrops } from "@/lib/api/world";

import { errorDetail, formatTimestamp } from "./world-format";

const REASONS: Record<string, string> = {
  quote_not_in_chunk: "The document doesn't have these words.",
  name_not_in_text: "The document doesn't have one of the names.",
  time_not_in_quote: "These words don't have the date.",
  malformed_item: "SCF couldn't make a statement of it.",
  truncated_reply: "The model's reply was cut off.",
  chunk_unextracted: "The model couldn't read this part.",
};

export function DropsPanel({ client = apiClient }: { client?: ScfApiClient }) {
  const drops = useWorldDrops(client);

  if (drops.isLoading) {
    return (
      <Loading label="Loading what was thrown out…">
        <div className="flex flex-col gap-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      </Loading>
    );
  }
  if (!drops.data) {
    return (
      <ErrorState
        title="What was thrown out didn't load"
        description={errorDetail(drops.error)}
        onRetry={() => void drops.refetch()}
      />
    );
  }
  const items = drops.data.pages.flatMap((page) => page.items);
  if (items.length === 0) {
    return (
      <EmptyState
        icon={<Trash2 aria-hidden />}
        title="Nothing thrown out"
        description="What SCF reads in a document but can't check against it shows here."
      />
    );
  }
  return (
    <div className="flex flex-col gap-3">
      <ul className="flex flex-col gap-3">
        {items.map((drop) => (
          <li
            key={drop.id}
            className="flex flex-col gap-1 rounded-lg border border-border bg-card px-4 py-3 text-sm"
          >
            {drop.statement ? (
              <p className="font-medium text-foreground">{drop.statement}</p>
            ) : null}
            {drop.text ? (
              <blockquote className="text-foreground">“{drop.text}”</blockquote>
            ) : null}
            <p className="text-muted-foreground">
              {REASONS[drop.reason] ?? drop.reason}
            </p>
            <p className="text-xs text-muted-foreground">
              <span className="font-mono">{drop.source_ref}</span> ·{" "}
              {formatTimestamp(drop.created_at)}
            </p>
          </li>
        ))}
      </ul>
      {drops.hasNextPage ? (
        <Button
          type="button"
          variant="outline"
          className="self-center"
          onClick={() => void drops.fetchNextPage()}
          disabled={drops.isFetchingNextPage}
        >
          {drops.isFetchingNextPage ? "Loading…" : "Load more"}
        </Button>
      ) : null}
    </div>
  );
}
