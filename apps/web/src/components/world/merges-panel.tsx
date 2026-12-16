"use client";

/**
 * The Merges tab: what was merged into what, by whom, when and why, newest
 * first. Someone with write access can undo one.
 */

import { Combine } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { WorldMergeOut } from "@/lib/api/types";
import { useCanEditWorld, useWorldMerges } from "@/lib/api/world";

import { EditDialog, EntryForm, TextField, type FormProps } from "./world-form";
import { errorDetail, formatTimestamp } from "./world-format";

export function MergesPanel({ client = apiClient }: { client?: ScfApiClient }) {
  const merges = useWorldMerges(client);
  const canEdit = useCanEditWorld(client);

  if (merges.isLoading) {
    return (
      <Loading label="Loading merges…">
        <div className="flex flex-col gap-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      </Loading>
    );
  }
  if (!merges.data) {
    return (
      <ErrorState
        title="Merges didn't load"
        description={errorDetail(merges.error)}
        onRetry={() => void merges.refetch()}
      />
    );
  }
  const items = merges.data.pages.flatMap((page) => page.items);
  if (items.length === 0) {
    return (
      <EmptyState
        icon={<Combine aria-hidden />}
        title="No merges"
        description="When two things are the same, merge them on either one's page."
      />
    );
  }
  return (
    <div className="flex flex-col gap-3">
      <ul className="flex flex-col gap-3">
        {items.map((merge) => (
          <li
            key={merge.id}
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
          >
            <div className="flex min-w-0 flex-col gap-1">
              <p className="font-medium text-foreground">
                {merge.merged_label} became part of {merge.survivor_label}
              </p>
              <p className="text-muted-foreground">
                {merge.actor_name ?? merge.actor} ·{" "}
                {formatTimestamp(merge.created_at)}
                {merge.reason ? ` · ${merge.reason}` : null}
              </p>
              {merge.reverted_at ? (
                <p className="text-muted-foreground">
                  Undone by {merge.reverted_by_name ?? merge.reverted_by} ·{" "}
                  {formatTimestamp(merge.reverted_at)}
                  {merge.revert_reason ? ` · ${merge.revert_reason}` : null}
                </p>
              ) : null}
            </div>
            {canEdit && !merge.reverted_at ? (
              <EditDialog
                button="Undo"
                ariaLabel={`Undo: ${merge.merged_label} became part of ${merge.survivor_label}`}
                client={client}
                focusAfter="world-tab-merges"
              >
                {(form) => <UndoForm {...form} merge={merge} />}
              </EditDialog>
            ) : null}
          </li>
        ))}
      </ul>
      {merges.hasNextPage ? (
        <Button
          type="button"
          variant="outline"
          className="self-center"
          onClick={() => void merges.fetchNextPage()}
          disabled={merges.isFetchingNextPage}
        >
          {merges.isFetchingNextPage ? "Loading…" : "Load more"}
        </Button>
      ) : null}
    </div>
  );
}

function UndoForm({
  merge,
  onSubmit,
  ...form
}: FormProps & { merge: WorldMergeOut }) {
  const [reason, setReason] = useState("");
  return (
    <EntryForm
      {...form}
      title="Undo a merge"
      description={`${merge.merged_label} and ${merge.survivor_label} become two things again, each with its own facts.`}
      submitLabel="Undo"
      onSubmit={() =>
        onSubmit((api) =>
          api.undoWorldMerge(merge.id, { reason: reason || null }),
        )
      }
    >
      <TextField label="Why (optional)" value={reason} onChange={setReason} />
    </EntryForm>
  );
}
