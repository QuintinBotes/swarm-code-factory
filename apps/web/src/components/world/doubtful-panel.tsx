"use client";

/**
 * The Low confidence tab: stated facts that were recorded with little confidence,
 * oldest first. One leaves when a person says it is right here, or corrects or
 * withdraws it on its thing.
 */

import { CircleHelp } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { FactOut } from "@/lib/api/types";
import { useCanEditWorld, useWorldDoubtful, useWorldEdit } from "@/lib/api/world";

import { t } from "@/lib/i18n";

import { Paged } from "./paged";
import {
  errorDetail,
  factPhrase,
  formatConfidence,
  shortId,
} from "./world-format";

export function DoubtfulPanel({
  client,
  onFocusEntity,
}: {
  client: ScfApiClient;
  onFocusEntity: (entityId: string) => void;
}) {
  const facts = useWorldDoubtful(client);
  const canEdit = useCanEditWorld(client);
  return (
    <Paged
      query={facts}
      name={t("Low-confidence facts")}
      icon={<CircleHelp aria-hidden />}
      emptyTitle={t("No low-confidence facts")}
      emptyText={t("Facts recorded with a confidence under 60% show here, to confirm, correct or withdraw.")}
    >
      {(items: FactOut[], pages) => {
        const label = (id: string) =>
          pages.map((page) => page.things[id]).find(Boolean)?.label ??
          shortId(id);
        return (
          <ul className="flex flex-col gap-3">
            {items.map((fact) => {
              const subject = label(fact.subject_id);
              const said = `${subject} ${factPhrase(fact)} ${
                fact.object_id ? label(fact.object_id) : fact.value
              }`;
              return (
                <li
                  key={fact.id}
                  className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
                >
                  <p className="font-medium text-foreground">
                    {said}
                  </p>
                  {fact.evidence.map((source) => (
                    <blockquote
                      key={source.id}
                      className="border-l-2 border-border pl-3 text-muted-foreground"
                    >
                      {source.quote}
                    </blockquote>
                  ))}
                  <div className="flex flex-wrap items-center gap-3">
                    <span className="text-muted-foreground">
                      {t("{confidence} sure", { confidence: formatConfidence(fact.confidence) })}
                    </span>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => onFocusEntity(fact.subject_id)}
                    >
                      {t("Open {subject}", { subject })}
                    </Button>
                    {canEdit ? (
                      <Confirm id={fact.id} said={said} client={client} />
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        );
      }}
    </Paged>
  );
}

function Confirm({
  id,
  said,
  client,
}: {
  id: string;
  said: string;
  client: ScfApiClient;
}) {
  const confirm = useWorldEdit(client);
  return (
    <>
      <Button
        type="button"
        size="sm"
        aria-label={t("This is right: {said}", { said })}
        disabled={confirm.isPending}
        onClick={() =>
          confirm.mutate((api) => api.confirmWorldFact(id), {
            // The card goes with its button: the focus stays on the queue.
            onSuccess: () =>
              document.getElementById("world-tab-doubtful")?.focus(),
          })
        }
      >
        {t("This is right")}
      </Button>
      {confirm.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(confirm.error)}
        </p>
      ) : null}
    </>
  );
}
