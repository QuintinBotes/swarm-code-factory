"use client";

/**
 * Web pages and feeds as knowledge sources, and how often any source is read
 * again (#778). The server checks the address and does the reading.
 */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorDetail, formatTimestamp } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { KnowledgeSourceSummary, WebFormat } from "@/lib/api/types";
import { t } from "@/lib/i18n";

export const SOURCES_KEY = ["knowledge", "sources"] as const;

export const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const FORMATS: { value: WebFormat; label: string }[] = [
  { value: "page", get label() { return t("Web page"); } },
  { value: "feed", get label() { return t("Feed (RSS or Atom)"); } },
  { value: "json_feed", get label() { return t("Custom feed (JSON)"); } },
];

export function RefreshOptions({ current }: { current: number | null }) {
  const choices = [
    { minutes: 60, label: t("Hourly") },
    { minutes: 1440, label: t("Daily") },
    { minutes: 10080, label: t("Weekly") },
  ];
  return (
    <>
      <option value="">{t("By hand")}</option>
      {choices.map(({ minutes, label }) => (
        <option key={minutes} value={minutes}>
          {label}
        </option>
      ))}
      {/* What a connected MCP server was set to. */}
      {current !== null && !choices.some(({ minutes }) => minutes === current) ? (
        <option value={current} disabled>
          {t("Every {current} minutes", { current })}
        </option>
      ) : null}
    </>
  );
}

/** Admin only: a source for one public address; its first sync starts at once. */
export function WebSourceForm({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const [url, setUrl] = useState("");
  const [format, setFormat] = useState<WebFormat>("page");
  const [refresh, setRefresh] = useState("1440");
  const create = useMutation({
    mutationFn: () =>
      client.createWebKnowledgeSource(url.trim(), format, refresh ? Number(refresh) : null),
    onSuccess: () => {
      setUrl("");
      return queryClient.invalidateQueries({ queryKey: SOURCES_KEY });
    },
  });
  if (!isAdmin) return null;

  return (
    <form
      aria-labelledby="knowledge-web-source"
      onSubmit={(event) => {
        event.preventDefault();
        if (url.trim()) create.mutate();
      }}
      className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex w-full flex-col gap-1">
        <h3 id="knowledge-web-source" className="text-sm font-medium text-foreground">
          {t("Add a web page or feed")}
        </h3>
        <p className="text-xs text-muted-foreground">
          {t("One public address. Links on a page are not followed; each entry of a feed becomes a document.")}
        </p>
      </div>
      <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
        <label htmlFor="knowledge-web-url" className="text-sm font-medium text-foreground">
          {t("Web address")}
        </label>
        <input
          id="knowledge-web-url"
          type="url"
          value={url}
          onChange={(event) => setUrl(event.target.value)}
          placeholder={t("https://")}
          required
          className={FIELD}
        />
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor="knowledge-web-format" className="text-sm font-medium text-foreground">
          {t("What is there")}
        </label>
        <select
          id="knowledge-web-format"
          value={format}
          onChange={(event) => setFormat(event.target.value as WebFormat)}
          className={FIELD}
        >
          {FORMATS.map(({ value, label }) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor="knowledge-web-refresh" className="text-sm font-medium text-foreground">
          {t("Read again")}
        </label>
        <select
          id="knowledge-web-refresh"
          value={refresh}
          onChange={(event) => setRefresh(event.target.value)}
          className={FIELD}
        >
          <RefreshOptions current={null} />
        </select>
      </div>
      <Button type="submit" disabled={create.isPending} aria-busy={create.isPending}>
        {create.isPending ? t("Adding…") : t("Add address")}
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

/** When a source is read next, and for an admin how often. */
export function SourceRefresh({
  source,
  client,
  isAdmin,
}: {
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
  isAdmin: boolean;
}) {
  const queryClient = useQueryClient();
  const change = useMutation({
    mutationFn: (minutes: number | null) => client.updateKnowledgeSource(source.id, minutes),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: SOURCES_KEY }),
  });
  return (
    <div className="mt-1 whitespace-normal text-xs text-muted-foreground">
      {isAdmin && (source.syncable || source.kind === "mcp") ? (
        <label className="flex items-center gap-1">
          {t("Read again")}{" "}<span className="sr-only">{source.name}</span>
          <select
            value={source.refresh_minutes ?? ""}
            disabled={change.isPending}
            onChange={(event) =>
              change.mutate(event.target.value ? Number(event.target.value) : null)
            }
            className="rounded-md border border-input bg-background px-1 py-0.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <RefreshOptions current={source.refresh_minutes} />
          </select>
        </label>
      ) : null}
      {source.next_refresh_at ? (
        <p>
          {source.failures > 0 ? t(
              "Failed {value}. Next try {next_refresh_at}",
              {
                value: source.failures === 1 ? t("once") : t("{failures} times in a row", { failures: source.failures }),
                next_refresh_at: formatTimestamp(source.next_refresh_at),
              },
            ) : t("Next {next_refresh_at}", { next_refresh_at: formatTimestamp(source.next_refresh_at) })}
        </p>
      ) : null}
      {change.isError ? (
        <p role="alert" className="text-danger">
          {errorDetail(change.error)}
        </p>
      ) : null}
    </div>
  );
}
