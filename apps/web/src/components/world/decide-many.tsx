"use client";

/**
 * Deciding several suggestions at once. Each is still its own decision: one that
 * can't be made stays selected and says why, and the rest stand.
 */

import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { ProposalOut } from "@/lib/api/types";
import { useDecideWorldProposals } from "@/lib/api/world";

import { t } from "@/lib/i18n";

import { CheckField, TextField } from "./world-form";
import { errorDetail, proposalName } from "./world-format";

export interface Selection {
  ids: Set<string>;
  toggle: (id: string) => void;
  /** Why the last decision on one could not be made, by its id. */
  failed: Record<string, string>;
}

/** The box that selects one suggestion, and what went wrong with it. */
export function SelectOne({
  proposal,
  selection,
}: {
  proposal: ProposalOut;
  selection: Selection;
}) {
  const failed = selection.failed[proposal.id];
  return (
    <div className="flex flex-col gap-1 text-sm">
      <CheckField
        label={t("Select “{proposal}”", { proposal: proposalName(proposal) })}
        checked={selection.ids.has(proposal.id)}
        onChange={() => selection.toggle(proposal.id)}
      />
      {failed ? <p className="text-destructive">{failed}</p> : null}
    </div>
  );
}

/** What is selected of the suggestions shown, and the bar that decides them. */
export function useDecideMany(client: ScfApiClient, shown: ProposalOut[]) {
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [reason, setReason] = useState("");
  const [unexplained, setUnexplained] = useState(false);
  const decide = useDecideWorldProposals(client);
  // One that was decided meanwhile is no longer selected.
  const ids = shown.map((one) => one.id).filter((id) => picked.has(id));
  const failed = decide.data ?? {};
  const failures = Object.keys(failed).length;

  const send = (accept: boolean) => {
    if (!accept && !reason.trim()) {
      setUnexplained(true);
      return;
    }
    setUnexplained(false);
    decide.mutate(
      { ids, accept, reason: reason.trim() || undefined },
      {
        onSuccess: (left) => {
          setPicked(new Set(Object.keys(left)));
          setReason("");
        },
      },
    );
  };

  const selection: Selection = {
    ids: new Set(ids),
    toggle: (id) =>
      setPicked((before) => {
        const next = new Set(before);
        if (!next.delete(id)) next.add(id);
        return next;
      }),
    failed,
  };

  const bar = (
    <section
      aria-label={t("Decide several")}
      className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <CheckField
        label={t("Select all shown")}
        checked={shown.length > 0 && ids.length === shown.length}
        onChange={(all) =>
          setPicked(new Set(all ? shown.map((one) => one.id) : []))
        }
      />
      {ids.length > 0 ? (
        <>
          <TextField
            label={t("Reason for all of them (required to reject)")}
            value={reason}
            onChange={setReason}
          />
          {unexplained && !reason.trim() ? (
            <p role="alert" className="text-destructive">
              {t("Say why you reject them.")}
            </p>
          ) : null}
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              disabled={decide.isPending}
              onClick={() => send(true)}
            >
              {t("Accept {count} selected", { count: ids.length })}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => send(false)}
            >
              {t("Reject {count} selected", { count: ids.length })}
            </Button>
          </div>
        </>
      ) : null}
      {decide.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(decide.error)}
        </p>
      ) : null}
      <p role="status" className="text-muted-foreground">
        {decide.isSuccess
          ? failures ? t(
            "{count} decided, {failures} not: see why below.",
            { count: decide.variables.ids.length - failures, failures },
          ) : t("{count} decided.", { count: decide.variables.ids.length - failures })
          : null}
      </p>
    </section>
  );
  return { selection, bar };
}
