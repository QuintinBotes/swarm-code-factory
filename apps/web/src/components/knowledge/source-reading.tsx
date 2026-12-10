"use client";

/**
 * Reading one source's documents for facts (#760): an admin's switch with its
 * daily limit beside it, what today has used, and the cost so far.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";

import { SsoSwitch } from "@/components/sso/sso-switch";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import type { ScfApiClient } from "@/lib/api/client";
import type { KnowledgeReading, KnowledgeSourceSummary } from "@/lib/api/types";

const SUGGESTED_PAGES = 100;
const MAX_PAGES = 10_000;

export function SourceReading({
  source,
  client,
  isAdmin,
}: {
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
  isAdmin: boolean;
}) {
  const key = ["knowledge", "reading", source.id];
  const queryClient = useQueryClient();
  const limitId = useId();
  const [typed, setTyped] = useState<string | null>(null);
  const reading = useQuery({ queryKey: key, queryFn: () => client.getSourceReading(source.id) });
  const save = useMutation({
    mutationFn: (pages: number) => client.setSourceReading(source.id, pages),
    onSuccess: (saved) => {
      queryClient.setQueryData(key, saved);
      setTyped(null);
    },
  });

  if (reading.isError) {
    return (
      <span role="alert" className="text-xs text-danger">
        {errorDetail(reading.error)}
      </span>
    );
  }
  if (!reading.data) return <Skeleton className="h-5 w-32" />;

  const saved = reading.data.pages_per_day;
  const on = saved > 0;
  const limit = typed ?? String(on ? saved : SUGGESTED_PAGES);
  const pages = Number(limit);
  const valid = Number.isInteger(pages) && pages >= 1 && pages <= MAX_PAGES;

  return (
    <div className="flex min-w-48 flex-col gap-2">
      {isAdmin ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (valid) save.mutate(pages);
          }}
          className="flex flex-col gap-2"
        >
          <SsoSwitch
            label={`Read ${source.name} for facts`}
            checked={on}
            disabled={save.isPending || (!on && !valid)}
            onCheckedChange={(next) => save.mutate(next ? pages : 0)}
            tone="success"
          />
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <input
              id={limitId}
              type="number"
              min={1}
              max={MAX_PAGES}
              required
              value={limit}
              onChange={(event) => setTyped(event.target.value)}
              className="w-20 rounded-md border border-input bg-background px-2 py-1 text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <label htmlFor={limitId}>
              pages a day <span className="sr-only">for {source.name}</span>
            </label>
            {on && pages !== saved ? (
              <Button type="submit" size="sm" variant="outline" disabled={!valid || save.isPending}>
                Save
              </Button>
            ) : null}
          </div>
        </form>
      ) : null}
      <Progress reading={reading.data} />
      <Failures reading={reading.data} source={source} client={client} />
      <div aria-live="polite" className="text-xs">
        {save.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(save.error)}
          </span>
        ) : null}
      </div>
    </div>
  );
}

function Progress({ reading }: { reading: KnowledgeReading }) {
  const { pages_per_day: limit, pages_today: used, documents } = reading;
  const left = (documents.pending ?? 0) + (documents.running ?? 0) + (documents.waiting ?? 0);
  const stopped = used >= limit || (documents.waiting ?? 0) > 0;
  return (
    <div className="text-xs text-muted-foreground">
      {limit === 0 ? (
        <p>Not read for facts</p>
      ) : (
        <>
          <p>
            {used} of {limit} pages read today
          </p>
          {left > 0 ? <p>Documents left to read: {left}</p> : null}
          {!reading.model_configured ? (
            <p className="text-warning">No model is configured, so nothing is read.</p>
          ) : stopped ? (
            <p className="text-warning">The daily limit is reached. Reading goes on tomorrow (UTC).</p>
          ) : null}
        </>
      )}
      {reading.cost_usd > 0 ? <p>${reading.cost_usd.toFixed(4)} so far</p> : null}
    </div>
  );
}

/** The documents that could not be read, each with the reason. */
function Failures({
  reading,
  source,
  client,
}: {
  reading: KnowledgeReading;
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
}) {
  const count = reading.documents.failed ?? 0;
  const [open, setOpen] = useState(false);
  const failed = useQuery({
    queryKey: ["knowledge", "reading", source.id, "failed", count],
    queryFn: () => client.listWorldDocuments({ source: source.id, status: "failed" }),
    enabled: open,
  });
  if (count === 0) return null;
  return (
    <details className="text-xs" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-danger">{count} could not be read</summary>
      {failed.isError ? <p role="alert">{errorDetail(failed.error)}</p> : null}
      <ul className="mt-1 flex flex-col gap-1 text-muted-foreground">
        {failed.data?.items.map((document) => (
          <li key={document.id}>
            <span className="break-all font-mono text-foreground">{document.path}</span>:{" "}
            {document.error}
          </li>
        ))}
      </ul>
    </details>
  );
}
