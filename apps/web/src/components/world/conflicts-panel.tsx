"use client";

/**
 * The Conflicts tab: what can't all be true at the current world time.
 * Focusing a conflict's subject jumps back to Explore with that entity centred,
 * so the competing facts can be read in place. One that is fine as it is can be
 * dismissed: it returns when its facts change.
 */

import { AlertTriangle } from "lucide-react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import type { ScfApiClient } from "@/lib/api/client";
import type { ConflictOut } from "@/lib/api/types";
import { useWorldEdit } from "@/lib/api/world";

import { t } from "@/lib/i18n";

import { errorDetail, shortId } from "./world-format";

const KINDS: Record<string, string> = {
  get functional_overlap() { return t("Two values at once"); },
  get inverse_functional_overlap() { return t("Two things at once"); },
  get unordered_succession() { return t("No order between two values"); },
  get reasoning_violation() { return t("Stated against worked out"); },
  get both_ways() { return t("Both ways at once"); },
  get self() { return t("Related to itself"); },
  get wrong_kind() { return t("The wrong kind of thing"); },
  get exclusive_kinds() { return t("Two kinds that exclude each other"); },
};

export interface ConflictsPanelProps {
  conflicts?: ConflictOut[];
  isLoading?: boolean;
  error?: unknown;
  onRetry?: () => void;
  /** Best known label for an entity id, when one has been loaded. */
  resolveLabel: (entityId: string) => string;
  onFocusEntity: (entityId: string) => void;
  /** Absent for someone who may not dismiss one. */
  editor?: ScfApiClient;
  /** The world time these are at. */
  at?: string;
}

export function ConflictsPanel({
  conflicts,
  isLoading = false,
  error,
  onRetry,
  resolveLabel,
  onFocusEntity,
  editor,
  at,
}: ConflictsPanelProps) {
  if (isLoading) {
    return (
      <Loading label={t("Loading conflicts…")}>
        <div className="flex flex-col gap-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      </Loading>
    );
  }
  if (error) {
    return (
      <ErrorState
        title={t("Conflicts didn't load")}
        description={errorDetail(error)}
        onRetry={onRetry}
      />
    );
  }
  if (!conflicts || conflicts.length === 0) {
    return (
      <EmptyState
        icon={<AlertTriangle aria-hidden />}
        title={t("No conflicts")}
        description={t("Nothing in the graph contradicts itself at this world time.")}
      />
    );
  }
  return (
    <ul className="flex flex-col gap-3">
      {conflicts.map((conflict) => {
        const subjectId = conflict.subject_id;
        const subjectLabel = subjectId ? resolveLabel(subjectId) : null;
        return (
          <li
            key={conflict.key}
            className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3"
          >
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="font-semibold text-foreground">
                {KINDS[conflict.kind] ?? conflict.kind}
              </span>
              {conflict.predicate_key ? (
                <span className="text-muted-foreground">
                  {conflict.predicate_key}
                </span>
              ) : null}
              <span className="text-muted-foreground">
                {conflict.fact_ids.length === 1 ? t("{count} fact", { count: conflict.fact_ids.length }) : t("{count} facts", { count: conflict.fact_ids.length })}
              </span>
            </div>
            <p className="text-sm text-muted-foreground">{conflict.detail}</p>
            <ul className="list-disc pl-5 text-sm text-foreground">
              {conflict.facts.map((fact) => (
                <li key={fact.fact_id}>{fact.text}</li>
              ))}
            </ul>
            <div className="flex flex-wrap gap-2">
              {subjectId ? (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => onFocusEntity(subjectId)}
                  aria-label={t("Focus subject {subjectLabel}", { subjectLabel: subjectLabel ?? shortId(subjectId) })}
                >
                  {t("Focus subject: {subjectLabel}", { subjectLabel: subjectLabel ?? shortId(subjectId) })}
                </Button>
              ) : null}
              {editor ? (
                <Dismiss conflict={conflict} client={editor} at={at} />
              ) : null}
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function Dismiss({
  conflict,
  client,
  at,
}: {
  conflict: ConflictOut;
  client: ScfApiClient;
  at?: string;
}) {
  const dismiss = useWorldEdit(client);
  return (
    <>
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={dismiss.isPending}
        aria-label={t("Dismiss: {facts}", { facts: conflict.facts.map((fact) => fact.text).join("; ") })}
        onClick={() =>
          dismiss.mutate((api) => api.dismissWorldConflict(conflict.key, { at }), {
            // Its card goes with the button that has the focus.
            onSuccess: () =>
              document.getElementById("world-tab-conflicts")?.focus(),
          })
        }
      >
        {t("Dismiss")}
      </Button>
      {dismiss.isError ? (
        <p role="alert" className="text-sm text-destructive">
          {errorDetail(dismiss.error)}
        </p>
      ) : null}
    </>
  );
}
