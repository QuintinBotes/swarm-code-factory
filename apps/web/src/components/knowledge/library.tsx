"use client";

/**
 * The library (#777): every document that was added by hand or is read for
 * facts, found by its source, kind, state or name, and a form to add one.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { documentName, errorDetail, formatTimestamp } from "@/components/world/world-format";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { KnowledgeSourceSummary, WorldDocumentOut } from "@/lib/api/types";

export const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const LABEL = "text-sm font-medium text-foreground";
const LIBRARY_KEY = ["knowledge", "library"] as const;
const PAGE = 50;
/** How often the list is read again while a document waits for search. */
const INDEXING_POLL_MS = 3000;

/** What a document's state means, in words. */
const STATES: Record<string, string> = {
  pending: "Waiting to be read",
  waiting: "Waiting for tomorrow's limit",
  running: "Being read",
  done: "Read for facts",
  failed: "Could not be read",
  cancelled: "Replaced before it was read",
  unread: "Reading is off",
};

/** Members and admins: a file, or pasted text. */
export function AddDocument({ client }: { client: ScfApiClient }) {
  const role = useCurrentUser(client).data?.role;
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const [title, setTitle] = useState("");
  const [file, setFile] = useState<File | null>(null);
  // A file input keeps its choice until it is made anew.
  const [added, setAdded] = useState(0);
  const add = useMutation({
    mutationFn: () =>
      file ? client.addDocumentFile(file) : client.addDocumentText(text, title.trim() || undefined),
    onSuccess: () => {
      setText("");
      setTitle("");
      setFile(null);
      setAdded(added + 1);
      return queryClient.invalidateQueries({ queryKey: ["knowledge"] });
    },
  });
  if (role !== "admin" && role !== "member") return null;
  const ready = file !== null || text.trim() !== "";

  return (
    <form
      aria-labelledby="knowledge-add"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready) add.mutate();
      }}
      className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex flex-col gap-1">
        <h3 id="knowledge-add" className={LABEL}>
          Add a document
        </h3>
        <p className="text-xs text-muted-foreground">
          A text, Markdown, HTML, CSV, PDF, Word, PowerPoint or Excel file, or pasted text. Everyone
          in this workspace can find it. Only the text of a file is kept.
        </p>
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor="knowledge-add-file" className={LABEL}>
          File
        </label>
        <input
          key={added}
          id="knowledge-add-file"
          type="file"
          accept=".md,.markdown,.txt,.html,.htm,.csv,.pdf,.docx,.pptx,.xlsx"
          onChange={(event) => setFile(event.target.files?.[0] ?? null)}
          className={FIELD}
        />
      </div>
      {file ? null : (
        <>
          <div className="flex flex-col gap-1">
            <label htmlFor="knowledge-add-text" className={LABEL}>
              Or text
            </label>
            <textarea
              id="knowledge-add-text"
              rows={4}
              value={text}
              onChange={(event) => setText(event.target.value)}
              className={FIELD}
            />
          </div>
          <div className="flex flex-col gap-1">
            <label htmlFor="knowledge-add-title" className={LABEL}>
              Title (optional)
            </label>
            <input
              id="knowledge-add-title"
              maxLength={255}
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              className={FIELD}
            />
          </div>
        </>
      )}
      <Button
        type="submit"
        className="self-start"
        disabled={!ready || add.isPending}
        aria-busy={add.isPending}
      >
        {add.isPending ? "Adding…" : "Add document"}
      </Button>
      <div aria-live="polite" className="text-xs">
        {add.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(add.error)}
          </span>
        ) : add.isSuccess ? (
          <span className="text-muted-foreground">
            {documentName(add.data.document)}{" "}
            {add.data.created ? "is added. Search finds it in a moment." : "is here already."}
          </span>
        ) : null}
      </div>
    </form>
  );
}

export function Library({
  client,
  sources = [],
}: {
  client: ScfApiClient;
  sources?: KnowledgeSourceSummary[];
}) {
  const [filters, setFilters] = useState({ source: "", kind: "", status: "", q: "" });
  const [offset, setOffset] = useState(0);
  const query = {
    ...Object.fromEntries(Object.entries(filters).filter(([, value]) => value.trim() !== "")),
    latest: true,
    limit: PAGE,
    offset,
  };
  const documents = useQuery({
    queryKey: [...LIBRARY_KEY, query],
    queryFn: () => client.listWorldDocuments(query),
    refetchInterval: (state) =>
      state.state.data?.items.some((one) => one.index_state === "pending" && !one.deleted_at)
        ? INDEXING_POLL_MS
        : false,
  });
  const change = (name: keyof typeof filters, value: string) => {
    setFilters({ ...filters, [name]: value });
    setOffset(0);
  };
  const items = documents.data?.items ?? [];
  const next = documents.data?.next_cursor ?? null;
  const kinds = [...new Set(sources.map((source) => source.kind))].sort();

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap gap-3">
        <Choice
          label="Source"
          value={filters.source}
          options={sources.map((source) => [source.id, source.name])}
          onChange={(value) => change("source", value)}
        />
        <Choice
          label="Kind"
          value={filters.kind}
          options={kinds.map((kind) => [kind, kind])}
          onChange={(value) => change("kind", value)}
        />
        <Choice
          label="State"
          value={filters.status}
          options={Object.entries(STATES)}
          onChange={(value) => change("status", value)}
        />
        <label className={`flex flex-col gap-1 ${LABEL}`}>
          Name
          <input
            type="search"
            value={filters.q}
            onChange={(event) => change("q", event.target.value)}
            className={FIELD}
          />
        </label>
      </div>
      <p className="text-xs text-muted-foreground">
        Files of a source are listed once reading it for facts is switched on. Search finds them
        either way.
      </p>
      {documents.isError ? (
        <p role="alert" className="text-sm text-danger">
          {errorDetail(documents.error)}
        </p>
      ) : documents.isSuccess && items.length === 0 ? (
        <p className="text-sm text-muted-foreground">No documents here.</p>
      ) : (
        <ul className="flex flex-col rounded-lg border border-border bg-card">
          {items.map((document) => (
            <Row key={document.id} document={document} />
          ))}
        </ul>
      )}
      {offset > 0 || next !== null ? (
        <div className="flex gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - PAGE))}
          >
            Newer
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={next === null}
            onClick={() => setOffset(next ?? 0)}
          >
            Older
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function Choice({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: [string, string][];
  onChange: (value: string) => void;
}) {
  return (
    <label className={`flex flex-col gap-1 ${LABEL}`}>
      {label}
      <select value={value} onChange={(event) => onChange(event.target.value)} className={FIELD}>
        <option value="">All</option>
        {options.map(([key, name]) => (
          <option key={key} value={key}>
            {name}
          </option>
        ))}
      </select>
    </label>
  );
}

function Row({ document }: { document: WorldDocumentOut }) {
  const state = document.deleted_at
    ? "Deleted"
    : document.index_state === "failed"
      ? `Could not be read: ${document.index_error}`
      : (STATES[document.status] ?? document.status);
  return (
    <li className="flex flex-wrap items-baseline justify-between gap-x-4 border-b border-border px-3 py-2 text-sm last:border-0">
      <Link
        href={`/world/documents/${document.id}`}
        className="break-all text-primary underline-offset-4 hover:underline"
      >
        {documentName(document)}
      </Link>
      <span className="text-xs text-muted-foreground">
        {document.index_state === "pending" && !document.deleted_at
          ? document.index_error
            ? `Not in search yet (${document.index_error}), tried again soon · `
            : "Not in search yet · "
          : null}
        {state} · {formatTimestamp(document.created_at)}
      </span>
    </li>
  );
}

/** Admin only: how many model calls a day `world_remember` may make. */
export function UpkeepLimit({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const key = ["world", "settings", "upkeep"];
  const [typed, setTyped] = useState<string | null>(null);
  const settings = useQuery({
    queryKey: key,
    queryFn: () => client.getUpkeepSettings(),
    enabled: isAdmin,
  });
  const save = useMutation({
    mutationFn: (calls: number) => client.setUpkeepSettings({ calls_per_day: calls }),
    onSuccess: (saved) => {
      queryClient.setQueryData(key, saved);
      setTyped(null);
    },
  });
  if (!isAdmin || !settings.data) return null;
  const value = typed ?? String(settings.data.calls_per_day);
  const calls = Number(value);
  const valid = value !== "" && Number.isInteger(calls) && calls >= 0 && calls <= 10_000;

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (valid) save.mutate(calls);
      }}
      className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground"
    >
      <label htmlFor="world-upkeep">
        Model calls a day for remembering what agents say over MCP (0 is off)
      </label>
      <input
        id="world-upkeep"
        type="number"
        min={0}
        max={10_000}
        required
        value={value}
        onChange={(event) => setTyped(event.target.value)}
        className={`w-24 ${FIELD}`}
      />
      <Button type="submit" size="sm" variant="outline" disabled={!valid || save.isPending}>
        Save limit
      </Button>
      {save.isError ? (
        <span role="alert" className="text-danger">
          {errorDetail(save.error)}
        </span>
      ) : null}
    </form>
  );
}
