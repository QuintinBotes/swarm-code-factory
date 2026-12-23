"use client";

/** Admin only: how far back documents can be searched at a past date (#781). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorDetail } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import { t } from "@/lib/i18n";

const HISTORY_KEY = ["knowledge", "history"] as const;

export function HistoryDays({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState<string | null>(null);
  const kept = useQuery({
    queryKey: HISTORY_KEY,
    queryFn: () => client.getKnowledgeHistory(),
    enabled: isAdmin,
  });
  const save = useMutation({
    mutationFn: (days: number) => client.setKnowledgeHistory(days),
    onSuccess: (saved) => {
      queryClient.setQueryData(HISTORY_KEY, saved);
      setTyped(null);
    },
  });
  if (!isAdmin || !kept.data) return null;

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (typed) save.mutate(Number(typed));
      }}
      className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground"
    >
      <label htmlFor="knowledge-history-days">{t("Days of history kept")}</label>
      <input
        id="knowledge-history-days"
        type="number"
        min={1}
        max={3650}
        required
        value={typed ?? String(kept.data.days)}
        onChange={(event) => setTyped(event.target.value)}
        aria-describedby="knowledge-history-hint"
        className="w-24 rounded-md border border-input bg-background px-2 py-1 text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <Button type="submit" size="sm" variant="outline" disabled={!typed || save.isPending}>
        {t("Save history")}
      </Button>
      <span id="knowledge-history-hint" className="text-xs">
        {t("Earlier text is deleted the next night and can't be brought back.")}
      </span>
      {save.isError ? (
        <span role="alert" className="text-xs text-danger">
          {errorDetail(save.error)}
        </span>
      ) : null}
    </form>
  );
}
