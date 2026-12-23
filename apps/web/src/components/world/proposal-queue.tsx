"use client";

/** A queue of suggestions, oldest first: decided one by one, or several at once. */

import { Inbox } from "lucide-react";
import { useState } from "react";

import type { ScfApiClient } from "@/lib/api/client";
import type { ProposalOut } from "@/lib/api/types";
import {
  useCanEditWorld,
  useDecideWorldProposal,
  useWorldProposals,
} from "@/lib/api/world";

import { t } from "@/lib/i18n";

import { useDecideMany } from "./decide-many";
import { OpinionOnDecided } from "./opinion";
import { Paged } from "./paged";
import { ProposalsPanel } from "./proposals-panel";

const EMPTY = {
  get proposals() {
    return [
      t("No pending proposals"),
      t("Proposed facts from ingest, agents and the world_propose MCP tool land here for a person to decide."),
    ];
  },
  get duplicates() {
    return [
      t("No duplicates to decide"),
      t("Two things that may be one land here for a person to decide."),
    ];
  },
};

export function ProposalQueue({
  name,
  kinds,
  client,
}: {
  name: keyof typeof EMPTY;
  kinds: string[];
  client: ScfApiClient;
}) {
  const title = name === "proposals" ? t("Proposals") : t("Duplicates");
  const queue = useWorldProposals(kinds, "oldest", client);
  const decide = useDecideWorldProposal(client);
  const canEdit = useCanEditWorld(client);
  const [failed, setFailed] = useState<{
    proposalId: string;
    error: unknown;
  } | null>(null);
  const shown = queue.data?.pages.flatMap((page) => page.items) ?? [];
  const many = useDecideMany(client, shown);

  const onDecide = (proposalId: string, accept: boolean, reason?: string) => {
    setFailed(null);
    decide.mutate(
      { proposalId, accept, reason },
      { onError: (error) => setFailed({ proposalId, error }) },
    );
  };

  return (
    <div className="flex flex-col gap-3">
      <OpinionOnDecided decided={decide.data?.proposal} />
      {canEdit && shown.length > 0 ? many.bar : null}
      <Paged
        query={queue}
        name={title}
        icon={<Inbox aria-hidden />}
        emptyTitle={EMPTY[name][0]}
        emptyText={EMPTY[name][1]}
      >
        {(proposals: ProposalOut[]) => (
          <ProposalsPanel
            proposals={proposals}
            decidingId={
              decide.isPending ? (decide.variables?.proposalId ?? null) : null
            }
            decisionError={failed}
            onDecide={canEdit ? onDecide : undefined}
            selection={canEdit ? many.selection : undefined}
          />
        )}
      </Paged>
    </div>
  );
}
