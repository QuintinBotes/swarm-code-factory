"use client";

/**
 * The knowledge base page (`/knowledge`): what SCF has indexed — each
 * source's freshness and how much of it is embedded — and a search over it
 * that states which retrieval legs ran (ADR-0018) and opens whole documents
 * as plain text (ADR-0014: indexed text is untrusted, so it is never
 * rendered as HTML or markdown).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Library, RefreshCw } from "lucide-react";
import { useState } from "react";

import { formatTimestamp, errorDetail } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/ui/confirm-button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { KnowledgeSourceSummary } from "@/lib/api/types";

import { KnowledgeSearch } from "./knowledge-search";
import { SourceReading } from "./source-reading";
import { BoardSourceForm } from "./board-source";
import { SourceRefresh, WebSourceForm } from "./web-source";

const SOURCES_KEY = ["knowledge", "sources"] as const;

export interface KnowledgeViewProps {
  client?: ScfApiClient;
}

export function KnowledgeView({ client = apiClient }: KnowledgeViewProps) {
  const sources = useQuery({
    queryKey: SOURCES_KEY,
    queryFn: () => client.listKnowledgeSources(),
    // A sync runs in the worker: read the list until its outcome is known.
    refetchInterval: (query) => (query.state.data?.some(isSyncing) ? WORKER_POLL_MS : false),
  });

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          Knowledge base
        </h1>
        <p className="text-sm text-muted-foreground">
          What SCF has indexed for retrieval, how fresh it is, and a search
          that says which retrieval legs ran.
        </p>
      </div>

      <section aria-labelledby="knowledge-sources" className="flex flex-col gap-2">
        <h2
          id="knowledge-sources"
          className="text-sm font-semibold text-foreground"
        >
          Sources
        </h2>
        {sources.isLoading ? (
          <Loading label="Loading sources…">
            <div className="flex flex-col gap-2">
              <Skeleton className="h-12 w-full" />
              <Skeleton className="h-12 w-full" />
            </div>
          </Loading>
        ) : sources.isError ? (
          <ErrorState
            title="Sources didn't load"
            description={errorDetail(sources.error)}
            onRetry={() => void sources.refetch()}
          />
        ) : !sources.data || sources.data.length === 0 ? (
          <EmptyState
            icon={<Library aria-hidden />}
            title="No knowledge sources yet"
            description="Connect a repository, tracker or MCP server and sync it; its chunks appear here."
          />
        ) : (
          <SourcesTable sources={sources.data} client={client} />
        )}
        <LocalSourceForm client={client} />
        <WebSourceForm client={client} />
        <BoardSourceForm client={client} />
      </section>

      <KnowledgeSearch client={client} sources={sources.data} />
    </div>
  );
}

const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

/**
 * Admin only: a source for a checkout under the workspace's sync directory,
 * with no repository connection (#592). The server checks the path; once
 * made, the row's Sync now reads it.
 */
function LocalSourceForm({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const [root, setRoot] = useState("");
  const [name, setName] = useState("");
  const create = useMutation({
    mutationFn: () => client.createLocalKnowledgeSource(root.trim(), name.trim() || undefined),
    onSuccess: () => {
      setRoot("");
      setName("");
      return queryClient.invalidateQueries({ queryKey: SOURCES_KEY });
    },
  });
  if (!isAdmin) return null;

  return (
    <form
      aria-labelledby="knowledge-local-source"
      onSubmit={(event) => {
        event.preventDefault();
        if (root.trim()) create.mutate();
      }}
      className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex w-full flex-col gap-1">
        <h3 id="knowledge-local-source" className="text-sm font-medium text-foreground">
          Add a local checkout
        </h3>
        <p className="text-xs text-muted-foreground">
          A directory in this workspace&apos;s knowledge sync directory on the server. No
          repository connection or GitHub App is needed.
        </p>
      </div>
      <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
        <label htmlFor="knowledge-root" className="text-sm font-medium text-foreground">
          Checkout path
        </label>
        <input
          id="knowledge-root"
          value={root}
          onChange={(event) => setRoot(event.target.value)}
          placeholder="e.g. example-app"
          required
          className={FIELD}
        />
      </div>
      <div className="flex min-w-0 basis-40 flex-col gap-1">
        <label htmlFor="knowledge-root-name" className="text-sm font-medium text-foreground">
          Name (optional)
        </label>
        <input
          id="knowledge-root-name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          className={FIELD}
        />
      </div>
      <Button type="submit" disabled={create.isPending} aria-busy={create.isPending}>
        {create.isPending ? "Adding…" : "Add source"}
      </Button>
      <div aria-live="polite" className="w-full text-xs">
        {create.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(create.error)}
          </span>
        ) : create.isSuccess ? (
          <span className="text-muted-foreground">
            Added {create.data.name}. Use Sync now on its row to index it.
          </span>
        ) : null}
      </div>
    </form>
  );
}

function SourcesTable({
  sources,
  client,
}: {
  sources: KnowledgeSourceSummary[];
  client: ScfApiClient;
}) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";

  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card">
      <table className="w-full text-left text-sm">
        <thead className="border-b border-border text-xs text-muted-foreground">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Source</th>
            <th scope="col" className="px-3 py-2 font-medium">Last synced</th>
            <th scope="col" className="px-3 py-2 font-medium">Newest chunk, next read</th>
            <th scope="col" className="px-3 py-2 font-medium">Embedded</th>
            <th scope="col" className="px-3 py-2 font-medium">Facts</th>
            {isAdmin ? (
              <th scope="col" className="px-3 py-2 font-medium">
                <span className="sr-only">Actions</span>
              </th>
            ) : null}
          </tr>
        </thead>
        <tbody>
          {sources.map((source) => (
            <SourceRow key={source.id} source={source} client={client} isAdmin={isAdmin} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** How often the list is read again while the worker syncs or deletes a source. */
const WORKER_POLL_MS = 3000;

function isSyncing(source: KnowledgeSourceSummary): boolean {
  return source.sync_status === "pending" || source.sync_status === "running";
}

/** One source; its own mutations, so a sync on one row never touches another. */
function SourceRow({
  source,
  client,
  isAdmin,
}: {
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
  isAdmin: boolean;
}) {
  const queryClient = useQueryClient();
  const sync = useMutation({
    mutationFn: () => client.syncKnowledgeSource(source.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: SOURCES_KEY }),
  });
  const remove = useMutation({
    mutationFn: () => client.deleteKnowledgeSource(source.id),
  });
  // The worker deletes it: read the list until this row, and its polling, are gone.
  useQuery({
    queryKey: SOURCES_KEY,
    queryFn: () => client.listKnowledgeSources(),
    enabled: remove.isSuccess,
    refetchInterval: WORKER_POLL_MS,
  });
  const pct =
    source.chunk_count === 0
      ? 0
      : Math.round((source.embedded_chunk_count / source.chunk_count) * 100);

  return (
    <tr className="border-b border-border last:border-0 align-top">
      <th scope="row" className="px-3 py-2 font-normal">
        <div className="font-medium text-foreground">{source.name}</div>
        <div className="break-all text-xs text-muted-foreground">
          {source.kind}
          {source.tracker ? ` · ${source.tracker} tracker` : ""} · {source.uri}
        </div>
        <div className="text-xs text-muted-foreground">Sync mode: {source.sync_mode}</div>
      </th>
      <td className="px-3 py-2">
        <div className="whitespace-nowrap text-foreground">
          {source.last_synced_at ? formatTimestamp(source.last_synced_at) : "Never"}
        </div>
        {source.stale ? (
          <span className="mt-1 inline-block rounded-full border border-warning/40 bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning">
            Stale
          </span>
        ) : null}
        <div className="text-xs text-muted-foreground">
          {source.freshness_sla_minutes === null
            ? "No freshness SLA"
            : `SLA ${source.freshness_sla_minutes} min`}
        </div>
        {source.sync_status === "failed" ? (
          <p className="mt-1 max-w-xs break-words text-xs text-danger">
            Last sync failed: {source.sync_error ?? "no reason was recorded"}
          </p>
        ) : isSyncing(source) ? (
          <p className="mt-1 text-xs text-muted-foreground">Sync {source.sync_status}…</p>
        ) : null}
      </td>
      <td className="whitespace-nowrap px-3 py-2 text-foreground">
        {source.newest_chunk_at ? formatTimestamp(source.newest_chunk_at) : "—"}
        <SourceRefresh source={source} client={client} isAdmin={isAdmin} />
      </td>
      <td className="min-w-40 px-3 py-2">
        <div
          role="meter"
          aria-valuenow={pct}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-label={`Embedding coverage for ${source.name}`}
          className="h-2 overflow-hidden rounded-full bg-muted"
        >
          <div className="h-full rounded-full bg-primary" style={{ width: `${pct}%` }} />
        </div>
        <div className="mt-1 text-xs text-muted-foreground">
          {source.embedded_chunk_count} of {source.chunk_count} embedded
        </div>
      </td>
      <td className="px-3 py-2">
        <SourceReading source={source} client={client} isAdmin={isAdmin} />
      </td>
      {isAdmin ? (
        <td className="px-3 py-2">
          {source.syncable ? (
            <>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={sync.isPending}
                aria-busy={sync.isPending}
                onClick={() => sync.mutate()}
              >
                <RefreshCw aria-hidden />
                {sync.isPending ? "Syncing…" : "Sync now"}{" "}
                <span className="sr-only">{source.name}</span>
              </Button>
              <div aria-live="polite" className="mt-1 text-xs">
                {sync.isError ? (
                  <span role="alert" className="text-danger">
                    {errorDetail(sync.error)}
                  </span>
                ) : sync.isSuccess ? (
                  <span className="text-muted-foreground">Sync requested</span>
                ) : null}
              </div>
            </>
          ) : null}
          {remove.isSuccess ? null : (
            <ConfirmButton
              label="Delete"
              name={source.name}
              pending={remove.isPending}
              onConfirm={() => remove.mutate()}
            />
          )}
          <div aria-live="polite" className="text-xs">
            {remove.isError ? (
              <span role="alert" className="text-danger">
                {errorDetail(remove.error)}
              </span>
            ) : remove.isSuccess ? (
              <span className="text-muted-foreground">Deleting…</span>
            ) : null}
          </div>
        </td>
      ) : null}
    </tr>
  );
}
