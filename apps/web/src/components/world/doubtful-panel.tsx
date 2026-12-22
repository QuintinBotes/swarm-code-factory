"use client";

/**
 * The Low confidence tab: stated facts that were recorded with little confidence,
 * oldest first. One leaves when a person corrects or withdraws it, on its thing.
 */

import { CircleHelp } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { FactOut } from "@/lib/api/types";
import { useWorldDoubtful } from "@/lib/api/world";

import { Paged } from "./paged";
import { factPhrase, formatConfidence, shortId } from "./world-format";

export function DoubtfulPanel({
  client,
  onFocusEntity,
}: {
  client: ScfApiClient;
  onFocusEntity: (entityId: string) => void;
}) {
  const facts = useWorldDoubtful(client);
  return (
    <Paged
      query={facts}
      name="Low-confidence facts"
      icon={<CircleHelp aria-hidden />}
      emptyTitle="No low-confidence facts"
      emptyText="Facts recorded with a confidence under 60% show here, to correct or withdraw."
    >
      {(items: FactOut[], pages) => {
        const label = (id: string) =>
          pages.map((page) => page.things[id]).find(Boolean)?.label ??
          shortId(id);
        return (
          <ul className="flex flex-col gap-3">
            {items.map((fact) => {
              const subject = label(fact.subject_id);
              return (
                <li
                  key={fact.id}
                  className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
                >
                  <p className="font-medium text-foreground">
                    {subject} {factPhrase(fact)}{" "}
                    {fact.object_id ? label(fact.object_id) : fact.value}
                  </p>
                  {fact.evidence.map((said) => (
                    <blockquote
                      key={said.id}
                      className="border-l-2 border-border pl-3 text-muted-foreground"
                    >
                      {said.quote}
                    </blockquote>
                  ))}
                  <div className="flex flex-wrap items-center gap-3">
                    <span className="text-muted-foreground">
                      {formatConfidence(fact.confidence)} sure
                    </span>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => onFocusEntity(fact.subject_id)}
                    >
                      Open {subject}
                    </Button>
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
