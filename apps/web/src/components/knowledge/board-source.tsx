"use client";

/** The issues of a connected GitLab or Jira board as a knowledge source (#780). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorDetail } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";

import { t } from "@/lib/i18n";

import { FIELD, RefreshOptions, SOURCES_KEY } from "./web-source";

const READABLE = ["gitlab", "jira"];

/** Admin only, and only where such a board is connected. */
export function BoardSourceForm({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const connections = useQuery({
    queryKey: ["knowledge", "boards"],
    queryFn: () => client.listPmConnections(),
    enabled: isAdmin,
  });
  const [chosen, setChosen] = useState("");
  const [refresh, setRefresh] = useState("1440");
  const [agreed, setAgreed] = useState(false);
  const create = useMutation({
    mutationFn: () =>
      client.createBoardKnowledgeSource(chosen, refresh ? Number(refresh) : null),
    onSuccess: () => {
      setChosen("");
      setAgreed(false);
      return queryClient.invalidateQueries({ queryKey: SOURCES_KEY });
    },
  });
  const boards = (connections.data ?? []).filter(
    ({ provider, status }) => READABLE.includes(provider) && status !== "disabled",
  );
  if (!isAdmin || boards.length === 0) return null;

  return (
    <form
      aria-labelledby="knowledge-board-source"
      onSubmit={(event) => {
        event.preventDefault();
        if (chosen && agreed) create.mutate();
      }}
      className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex w-full flex-col gap-1">
        <h3 id="knowledge-board-source" className="text-sm font-medium text-foreground">
          {t("Add a board's issues")}
        </h3>
        <p className="text-xs text-muted-foreground">
          {t("The issues and comments of a connected GitLab or Jira board, read with the key it was connected with.")}
        </p>
      </div>
      <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
        <label htmlFor="knowledge-board" className="text-sm font-medium text-foreground">
          {t("Board")}
        </label>
        <select
          id="knowledge-board"
          value={chosen}
          onChange={(event) => setChosen(event.target.value)}
          required
          className={FIELD}
        >
          <option value="">{t("Choose a board")}</option>
          {boards.map(({ id, name, external_project_key }) => (
            <option key={id} value={id}>
              {name} ({external_project_key})
            </option>
          ))}
        </select>
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor="knowledge-board-refresh" className="text-sm font-medium text-foreground">
          {t("Read the board again")}
        </label>
        <select
          id="knowledge-board-refresh"
          value={refresh}
          onChange={(event) => setRefresh(event.target.value)}
          className={FIELD}
        >
          <RefreshOptions current={null} />
        </select>
      </div>
      <EveryoneCanRead agreed={agreed} onChange={setAgreed} />
      <Button type="submit" disabled={!agreed || create.isPending} aria-busy={create.isPending}>
        {create.isPending ? t("Adding…") : t("Add board")}
      </Button>
      <div aria-live="polite" className="w-full text-xs">
        {create.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(create.error)}
          </span>
        ) : create.isSuccess ? (
          <span className="text-muted-foreground">
            {t("Added {name}. Its row shows how the first sync goes.", { name: create.data.name })}
          </span>
        ) : null}
      </div>
    </form>
  );
}

/** What a person has to agree to before a service of theirs is read. */
export function EveryoneCanRead({
  agreed,
  onChange,
}: {
  agreed: boolean;
  onChange: (agreed: boolean) => void;
}) {
  return (
    <label className="flex w-full items-start gap-2 text-sm text-foreground">
      <input
        type="checkbox"
        checked={agreed}
        onChange={(event) => onChange(event.target.checked)}
        required
        className="mt-1"
      />
      {t("Everyone in this workspace will be able to read what is synced from here. SCF doesn't copy this service's own permissions.")}
    </label>
  );
}
