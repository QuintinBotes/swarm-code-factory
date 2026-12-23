"use client";

/** The Recent changes tab: what changed in the world model and who did it. */

import { History } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { WorldActivityOut } from "@/lib/api/types";
import { useWorldActivity } from "@/lib/api/world";

import { Paged } from "./paged";
import { formatTimestamp } from "./world-format";

const ACTIONS: Record<string, string> = {
  class_created: "added a kind of thing",
  class_updated: "changed a kind of thing",
  class_deleted: "removed a kind of thing",
  relation_created: "added a relation",
  relation_updated: "changed a relation",
  relation_deleted: "removed a relation",
  conflict_dismissed: "dismissed a contradiction",
  decision_recorded: "recorded a decision",
  derived: "worked out what follows from the facts",
  document_ingested: "added a document",
  document_queued: "handed in a document to read",
  document_read: "read a document",
  document_deleted: "deleted a document",
  document_restored: "restored a document",
  entities_merged: "merged two things",
  merge_reverted: "undid a merge",
  entity_changed: "changed a thing",
  fact_asserted: "added a fact",
  fact_confirmed: "confirmed a fact",
  fact_superseded: "corrected a fact",
  fact_retracted: "withdrew a fact",
  fact_removed: "removed a fact for good",
  job_retried: "started a job again",
  job_cancelled: "cancelled a job",
  link_undone: "undid a link",
  proposal_created: "made a suggestion",
  proposal_decided: "decided a suggestion",
  rule_created: "wrote a rule",
  rule_updated: "changed a rule",
  rule_deleted: "removed a rule",
  upkeep_settings_updated: "changed the daily limit for suggestions",
  run_lessons_settings_updated: "changed whether runs suggest lessons",
};

function inWords(action: string): string {
  const name = action.replace(/^world\./, "");
  return ACTIONS[name] ?? name.replaceAll("_", " ");
}

export function ActivityPanel({
  client,
  onFocusEntity,
}: {
  client: ScfApiClient;
  onFocusEntity: (entityId: string) => void;
}) {
  const activity = useWorldActivity(client);
  return (
    <Paged
      query={activity}
      name="Recent changes"
      icon={<History aria-hidden />}
      emptyTitle="No changes yet"
      emptyText="What people and SCF change in the graph shows here."
    >
      {(items: WorldActivityOut[]) => (
        <ul className="flex flex-col divide-y divide-border rounded-lg border border-border bg-card">
          {items.map((change) => {
            const thingId = change.thing_id;
            return (
              <li
                key={change.id}
                className="flex flex-wrap items-center gap-x-2 px-4 py-2 text-sm"
              >
                <span className="text-foreground">
                  {change.actor ?? "SCF"} {inWords(change.action)}
                </span>
                {thingId ? (
                  <Button
                    type="button"
                    variant="link"
                    size="sm"
                    onClick={() => onFocusEntity(thingId)}
                  >
                    {change.thing}
                  </Button>
                ) : null}
                <span className="text-muted-foreground">
                  {formatTimestamp(change.created_at)}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </Paged>
  );
}
