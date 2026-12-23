"use client";

/**
 * Remove a fact's content for good (#759): what goes with it, what else says
 * the same, and what this cannot reach. Nothing goes until the admin types
 * "remove", and only what the dialog showed.
 */

import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type {
  WorldRemovalFactOut,
  WorldRemovalPreviewOut,
  WorldRemovalReason,
} from "@/lib/api/types";
import { worldKeys } from "@/lib/api/world";

import { t } from "@/lib/i18n";


import { REMOVAL_REASONS, errorDetail } from "./world-format";

const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

/** What else changes, by the table that the API counts. */
const COUNTED: Record<string, () => [one: string, many: string]> = {
  world_evidence: () => [t("quote"), t("quotes")],
  world_extraction_drop: () => [t("discarded statement"), t("discarded statements")],
  world_proposal: () => [t("suggestion"), t("suggestions")],
  world_opinion: () => [t("opinion on a suggestion"), t("opinions on suggestions")],
  world_decision: () => [t("decision"), t("decisions")],
  world_entity_merge: () => [t("merge reason"), t("merge reasons")],
  world_entity: () => [t("name||counted"), t("names||counted")],
  world_rule: () => [t("rule"), t("rules")],
  world_document: () => [t("stored document"), t("stored documents")],
  retrieval_chunk: () => [t("search passage"), t("search passages")],
  world_message: () => [t("chat message"), t("chat messages")],
  world_conversation: () => [t("chat title"), t("chat titles")],
  world_scenario: () => [t("scenario name"), t("scenario names")],
  world_scenario_change: () => [t("scenario change"), t("scenario changes")],
  world_database_question: () => [t("question to a database"), t("questions to a database")],
  retrieval_chunk_past: () => [t("earlier search passage"), t("earlier search passages")],
};

function says(fact: WorldRemovalFactOut): string {
  return `${fact.subject} ${fact.phrase} ${fact.target}`;
}

/** The new preview the API sends when what would go has changed. */
function newPreview(error: unknown): WorldRemovalPreviewOut | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const body = error.body as {
    detail?: { preview?: WorldRemovalPreviewOut };
  } | null;
  return body?.detail?.preview ?? null;
}

export function RemoveFactDialog({
  factId,
  client,
  onClose,
}: {
  factId: string;
  client: ScfApiClient;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [ticked, setTicked] = useState<string[]>([]);
  const [reason, setReason] = useState<WorldRemovalReason | "">("");
  const [typed, setTyped] = useState("");
  const key = [...worldKeys.all(), "removal", factId, ticked];
  const preview = useQuery({
    queryKey: key,
    queryFn: () => client.previewWorldRemoval(factId, ticked),
    placeholderData: keepPreviousData,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  const remove = useMutation({
    mutationFn: (body: { reason: WorldRemovalReason; digest: string }) =>
      client.removeWorldFact(factId, {
        reason_kind: body.reason,
        also_fact_ids: ticked,
        digest: body.digest,
      }),
    onSuccess: () => {
      onClose();
      void queryClient.invalidateQueries({ queryKey: worldKeys.all() });
    },
    onError: (error) => {
      setTyped("");
      const changed = newPreview(error);
      if (changed) queryClient.setQueryData(key, changed);
    },
  });
  const ready =
    reason !== "" &&
    typed === "remove" &&
    !preview.isPlaceholderData &&
    !remove.isPending;

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t("Remove this fact for good?")}</DialogTitle>
          <DialogDescription>
            {t("Its words are erased and can't be brought back. A record stays of who removed it, when, and the kind of reason.")}
          </DialogDescription>
        </DialogHeader>
        {preview.isError ? (
          <ErrorState
            title={t("What would be removed didn't load")}
            description={errorDetail(preview.error)}
            onRetry={() => void preview.refetch()}
          />
        ) : !preview.data ? (
          <Loading label={t("Finding what would be removed…")}>
            <Skeleton className="h-24 w-full" />
          </Loading>
        ) : (
          <form
            className="flex flex-col gap-4 text-sm"
            onSubmit={(event) => {
              event.preventDefault();
              if (ready) {
                remove.mutate({ reason, digest: preview.data.digest });
              }
            }}
          >
            <WhatGoes
              preview={preview.data}
              ticked={ticked}
              disabled={remove.isPending}
              onTick={(id, on) =>
                setTicked((before) =>
                  on ? [...before, id] : before.filter((one) => one !== id),
                )
              }
            />
            <section className="flex flex-col gap-1">
              <h3 className="font-semibold">
                {t("This can't be undone, and it doesn't reach")}
              </h3>
              <ul className="list-disc pl-5 text-muted-foreground">
                <li>
                  {t("older backups, which still hold the words: restoring one brings them back")}
                </li>
                <li>{t("the original document, which its owner has to change")}</li>
                <li>
                  {t("records of past agent work that used the fact (run transcripts, pull requests and logs), and what the model provider keeps")}
                </li>
              </ul>
            </section>
            <label className="flex flex-col gap-1 font-medium">
              {t("Reason")}
              <select
                required
                value={reason}
                onChange={(event) =>
                  setReason(event.target.value as WorldRemovalReason | "")
                }
                className={FIELD}
              >
                <option value="">{t("Choose a reason")}</option>
                {Object.entries(REMOVAL_REASONS).map(([kind, label]) => (
                  <option key={kind} value={kind}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 font-medium">
              {t("Type “remove” to confirm")}
              <input
                type="text"
                autoComplete="off"
                required
                value={typed}
                onChange={(event) => setTyped(event.target.value)}
                className={FIELD}
              />
            </label>
            {remove.isError ? (
              <p role="alert" className="text-danger">
                {errorDetail(remove.error)}
                {newPreview(remove.error) ? t(". Check the list again.") : null}
              </p>
            ) : null}
            <div className="flex justify-end gap-2">
              <Button type="button" variant="outline" onClick={onClose}>
                {t("Cancel")}
              </Button>
              <Button type="submit" variant="destructive" disabled={!ready}>
                {t("Remove for good")}
              </Button>
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

function WhatGoes({
  preview,
  ticked,
  disabled,
  onTick,
}: {
  preview: WorldRemovalPreviewOut;
  ticked: string[];
  disabled: boolean;
  onTick: (id: string, on: boolean) => void;
}) {
  const goes = preview.facts.filter((fact) => !ticked.includes(fact.id));
  // A ticked one goes too, and stays listed here so that it can be unticked.
  const optional = [
    ...preview.facts.filter((fact) => ticked.includes(fact.id)),
    ...preview.optional,
  ].sort((a, b) => a.id.localeCompare(b.id));
  const others = Object.entries(COUNTED)
    .filter(([table]) => preview.counts[table])
    .map(([table, names]) => {
      const [one, many] = names();
      const count = preview.counts[table];
      return `${count} ${count === 1 ? one : many}`;
    });
  return (
    <>
      <section className="flex flex-col gap-1">
        <h3 className="font-semibold">{t("What goes")}</h3>
        <ul className="max-h-40 list-disc overflow-y-auto pl-5">
          {goes.map((fact) => (
            <li key={fact.id} className="break-words">
              {says(fact)}
            </li>
          ))}
        </ul>
        {others.length > 0 ? (
          <p className="text-muted-foreground">
            {t("And its words in {others}.", { others: others.join(", ") })}
          </p>
        ) : null}
        {preview.counts.world_message || preview.counts.world_conversation ? (
          <p className="text-muted-foreground">
            {t("Chats are private, so these can include other people's messages and titles that you can't see. They lose their whole text.")}
          </p>
        ) : null}
      </section>
      {optional.length > 0 ? (
        <fieldset className="flex flex-col gap-1">
          <legend className="font-semibold">
            {t("Other facts with the same value or quote. Tick those to remove too.")}
          </legend>
          {optional.map((fact) => (
            <label key={fact.id} className="flex items-start gap-2">
              <input
                type="checkbox"
                checked={ticked.includes(fact.id)}
                disabled={disabled}
                onChange={(event) => onTick(fact.id, event.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-input"
              />
              <span className="min-w-0 break-words">{says(fact)}</span>
            </label>
          ))}
        </fieldset>
      ) : null}
    </>
  );
}
