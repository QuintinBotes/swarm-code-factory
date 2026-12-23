"use client";

/** The Recent changes tab: what changed in the world model and who did it. */

import { History } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { WorldActivityOut } from "@/lib/api/types";
import { useWorldActivity } from "@/lib/api/world";

import { t } from "@/lib/i18n";
import { codeWords } from "@/lib/i18n/codes";


import { Paged } from "./paged";
import { formatTimestamp } from "./world-format";

const ACTIONS: Record<string, string> = {
  get class_created() { return t("added a kind of thing"); },
  get class_updated() { return t("changed a kind of thing"); },
  get class_deleted() { return t("removed a kind of thing"); },
  get relation_created() { return t("added a relation"); },
  get relation_updated() { return t("changed a relation"); },
  get relation_deleted() { return t("removed a relation"); },
  get conflict_dismissed() { return t("dismissed a contradiction"); },
  get decision_recorded() { return t("recorded a decision"); },
  get derived() { return t("worked out what follows from the facts"); },
  get document_ingested() { return t("added a document"); },
  get document_queued() { return t("handed in a document to read"); },
  get document_read() { return t("read a document"); },
  get document_deleted() { return t("deleted a document"); },
  get document_restored() { return t("restored a document"); },
  get entities_merged() { return t("merged two things"); },
  get merge_reverted() { return t("undid a merge"); },
  get entity_changed() { return t("changed a thing"); },
  get fact_asserted() { return t("added a fact"); },
  get fact_confirmed() { return t("confirmed a fact"); },
  get fact_superseded() { return t("corrected a fact"); },
  get fact_retracted() { return t("withdrew a fact"); },
  get fact_removed() { return t("removed a fact for good"); },
  get job_retried() { return t("started a job again"); },
  get job_cancelled() { return t("cancelled a job"); },
  get link_undone() { return t("undid a link"); },
  get proposal_created() { return t("made a suggestion"); },
  get proposal_decided() { return t("decided a suggestion"); },
  get rule_created() { return t("wrote a rule"); },
  get rule_updated() { return t("changed a rule"); },
  get rule_deleted() { return t("removed a rule"); },
  get auto_accept_updated() { return t("changed whether SCF accepts easy suggestions"); },
  get auto_accept_stopped() { return t("stopped accepting easy suggestions by itself"); },
  get upkeep_settings_updated() { return t("changed the daily limit for suggestions"); },
  get run_lessons_settings_updated() { return t("changed whether runs suggest lessons"); },
};

function inWords(action: string): string {
  const name = action.replace(/^world\./, "");
  return ACTIONS[name] ?? codeWords(name.replaceAll("_", " "));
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
      name={t("Recent changes")}
      icon={<History aria-hidden />}
      emptyTitle={t("No changes yet")}
      emptyText={t("What people and SCF change in the graph shows here.")}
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
