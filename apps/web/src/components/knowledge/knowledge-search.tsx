"use client";

/**
 * Knowledge search and the document view. The envelope's retrieval legs are
 * shown exactly as returned, `unconfigured` and `fallback` included
 * (ADR-0018). Passage and document text is rendered only as text, never as
 * HTML or markdown, and tracker items, commit messages and MCP resources are
 * labelled as external content (ADR-0014): they are untrusted text.
 */

import { useInfiniteQuery, type UseInfiniteQueryResult } from "@tanstack/react-query";
import { SearchX } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";

import { errorDetail, passagePlace } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import type { ScfApiClient } from "@/lib/api/client";
import type {
  KnowledgePassage,
  KnowledgeScope,
  KnowledgeSearchResponse,
  KnowledgeSourceSummary,
} from "@/lib/api/types";
import { locale, rich, t } from "@/lib/i18n";

/** Source kinds `scope.source_types` filters on. */
const SOURCE_KINDS = ["repo", "url", "document", "mcp"] as const;

/** A GitHub or GitLab number, or a Jira key. */
const TRACKER_ITEM = /^(issues|pulls)\/(\d+|[A-Z][A-Z0-9_]*-\d+)$/;
const WEB_ADDRESS = /^https?:\/\//i;
const COMMIT = /^commits\/[0-9a-f]+$/;

/** What kind of external (untrusted) content a passage is, else null. */
export function externalContent(passage: KnowledgePassage): string | null {
  const kind = passage.metadata?.source_kind;
  const path = passage.path ?? "";
  if (kind === "mcp") {
    return t("MCP resource");
  }
  if (kind === "url" && TRACKER_ITEM.test(path)) {
    return t("tracker item");
  }
  if (kind === "url" && WEB_ADDRESS.test(path)) {
    return t("web page");
  }
  if (kind === "repo" && COMMIT.test(path)) {
    return t("commit message");
  }
  return null;
}

function ExternalBadge({ passage }: { passage: KnowledgePassage }) {
  const external = externalContent(passage);
  if (!external) {
    return null;
  }
  return (
    <span className="rounded-full border border-warning/40 bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning">
      {t("External content ({external})", { external })}
    </span>
  );
}

function PlainText({ text }: { text: string }) {
  return (
    <pre className="whitespace-pre-wrap break-words rounded-md bg-muted/50 p-3 font-mono text-xs text-foreground">
      {text}
    </pre>
  );
}

/** Loads the next page or part, and says so when it fails; nothing after the last. */
function NextPage({
  query,
  label,
}: {
  query: Pick<
    UseInfiniteQueryResult,
    "hasNextPage" | "isFetchingNextPage" | "isFetchNextPageError" | "error" | "fetchNextPage"
  >;
  label: string;
}) {
  if (!query.hasNextPage) {
    return null;
  }
  return (
    <div className="flex flex-col items-start gap-1">
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={query.isFetchingNextPage}
        aria-busy={query.isFetchingNextPage}
        onClick={() => void query.fetchNextPage()}
      >
        {query.isFetchingNextPage ? t("Loading…") : label}
      </Button>
      {query.isFetchNextPageError ? (
        <span role="alert" className="text-xs text-danger">
          {errorDetail(query.error)}
        </span>
      ) : null}
    </div>
  );
}

function LegsLine({ data }: { data: KnowledgeSearchResponse }) {
  return (
    <p data-testid="knowledge-legs" className="text-sm text-muted-foreground">
      {data.vector_leg === "unconfigured" ? data.rerank === "fallback" ? rich(
        "Legs that ran: {legs} · vector leg: {vector_leg} (no embedder: keyword search only) · reranker: {rerank} (the reranker failed on this call: fused order shown)",
        {
          legs: <span className="font-medium text-foreground">
        {data.legs.length > 0 ? data.legs.join(" + ") : t("none")}
      </span>,
          vector_leg: <span className="font-medium text-foreground">{data.vector_leg}</span>,
          rerank: <span className="font-medium text-foreground">{data.rerank}</span>,
        },
      ) : rich(
        "Legs that ran: {legs} · vector leg: {vector_leg} (no embedder: keyword search only) · reranker: {rerank}",
        {
          legs: <span className="font-medium text-foreground">
        {data.legs.length > 0 ? data.legs.join(" + ") : t("none")}
      </span>,
          vector_leg: <span className="font-medium text-foreground">{data.vector_leg}</span>,
          rerank: <span className="font-medium text-foreground">{data.rerank}</span>,
        },
      ) : data.rerank === "fallback" ? rich(
        "Legs that ran: {legs} · vector leg: {vector_leg} · reranker: {rerank} (the reranker failed on this call: fused order shown)",
        {
          legs: <span className="font-medium text-foreground">
        {data.legs.length > 0 ? data.legs.join(" + ") : t("none")}
      </span>,
          vector_leg: <span className="font-medium text-foreground">{data.vector_leg}</span>,
          rerank: <span className="font-medium text-foreground">{data.rerank}</span>,
        },
      ) : rich(
        "Legs that ran: {legs} · vector leg: {vector_leg} · reranker: {rerank}",
        {
          legs: <span className="font-medium text-foreground">
        {data.legs.length > 0 ? data.legs.join(" + ") : t("none")}
      </span>,
          vector_leg: <span className="font-medium text-foreground">{data.vector_leg}</span>,
          rerank: <span className="font-medium text-foreground">{data.rerank}</span>,
        },
      )}
    </p>
  );
}

/** The last moment of a day, in the reader's own time zone. */
function endOf(day: string): string {
  return new Date(`${day}T23:59:59.999`).toISOString();
}

function formatDay(iso: string): string {
  return new Date(iso).toLocaleDateString(locale(), { dateStyle: "long" });
}

/** Stays above the results while a date is set, so that old text is never taken for today's. */
function PastNotice({ at, data }: { at: string; data: KnowledgeSearchResponse }) {
  return (
    <div
      role="status"
      className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-foreground"
    >
      <p>
        {t(
          "This is what the documents said at the end of {at}, not what they say now. Code that changed since is not found: git has it.",
          { at: formatDay(at) },
        )}
      </p>
      {(data.history_starts ?? []).map((source) => (
        <p key={source.source_id}>
          {t(
            "History for {name} starts on {starts_at}.",
            { name: source.name, starts_at: formatDay(source.starts_at) },
          )}
        </p>
      ))}
    </div>
  );
}

const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

/** The search form's filters; an empty one narrows nothing. */
const NO_FILTERS = { kind: "", source: "", path: "", from: "", to: "" };

/** The filters as the API's scope. A date is a whole day in the reader's own time zone. */
function toScope({ kind, source, path, from, to }: typeof NO_FILTERS): KnowledgeScope | undefined {
  const scope: KnowledgeScope = {};
  if (kind) scope.source_types = [kind];
  if (source) scope.source_ids = [source];
  if (path.trim()) scope.path_globs = [path.trim()];
  if (from) scope.indexed_after = new Date(`${from}T00:00`).toISOString();
  if (to) {
    const next = new Date(`${to}T00:00`);
    next.setDate(next.getDate() + 1);
    scope.indexed_before = next.toISOString();
  }
  return Object.keys(scope).length > 0 ? scope : undefined;
}

export interface KnowledgeSearchProps {
  client: ScfApiClient;
  sources?: KnowledgeSourceSummary[];
}

/** What a document that was added by hand is called, else where it is. */
function nameOf(passage: KnowledgePassage): string {
  const title = passage.metadata?.title;
  return typeof title === "string" ? title : (passage.path ?? "");
}

/** "page 12", for a passage of a file that isn't text itself. */
function Place({ passage }: { passage: KnowledgePassage }) {
  const place = passagePlace(passage.metadata);
  return place === null ? null : <span className="text-muted-foreground">{place}</span>;
}

/** Where a page, a feed entry or an MCP resource opens. Its address is untrusted: only http(s). */
function OriginalLink({ passage }: { passage: KnowledgePassage }) {
  const url = passage.metadata?.url;
  if (typeof url !== "string" || !WEB_ADDRESS.test(url)) return null;
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      className="text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {t("Open original")}{" "}<span className="sr-only">{passage.path}</span>
    </a>
  );
}

export function KnowledgeSearch({ client, sources }: KnowledgeSearchProps) {
  const [text, setText] = useState("");
  const [filters, setFilters] = useState(NO_FILTERS);
  const [day, setDay] = useState("");
  const [submitted, setSubmitted] = useState<{
    query: string;
    scope?: KnowledgeScope;
    at?: string;
  } | null>(null);
  const [open, setOpen] = useState<KnowledgePassage | null>(null);
  const opener = useRef<HTMLElement | null>(null);

  const names = useMemo(
    () => new Map((sources ?? []).map((source) => [source.id, source.name])),
    [sources],
  );
  const sourceName = (passage: KnowledgePassage) =>
    names.get(passage.source_id ?? "") ?? passage.source_uri ?? passage.source;

  const search = useInfiniteQuery({
    queryKey: ["knowledge", "search", submitted],
    queryFn: ({ pageParam }) =>
      client.searchKnowledge({
        query: submitted?.query ?? "",
        scope: submitted?.scope,
        at: submitted?.at,
        offset: pageParam,
      }),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (page) => page.next_offset ?? undefined,
    enabled: submitted !== null,
  });
  const found = search.data?.pages.flatMap((page) => page.results) ?? [];

  const doc = useInfiniteQuery({
    queryKey: ["knowledge", "document", open?.source_id, open?.path, submitted?.at],
    queryFn: ({ pageParam }) =>
      client.getKnowledgeDocument(open?.source_id ?? "", open?.path ?? "", {
        cursor: pageParam,
        at: submitted?.at,
      }),
    initialPageParam: undefined as string | undefined,
    // A part without passages would be asked for again and again.
    getNextPageParam: (part) =>
      part.passages.length > 0 ? (part.next_cursor ?? undefined) : undefined,
    enabled: Boolean(open?.source_id && open.path),
  });
  const read = doc.data?.pages.flatMap((part) => part.passages) ?? [];
  const lastPart = doc.data?.pages.at(-1);

  // A result from a page or a time opens there, however many parts come before it.
  const opened = useRef<HTMLDivElement | null>(null);
  const isLoaded = read.some((passage) => passage.id != null && passage.id === open?.id);
  const isAhead =
    !isLoaded && open?.id != null && passagePlace(open.metadata) !== null && doc.hasNextPage;
  const { fetchNextPage, isFetching, isError } = doc;
  useEffect(() => {
    if (isAhead && !isFetching && !isError) void fetchNextPage();
  }, [isAhead, isFetching, isError, fetchNextPage]);
  useEffect(() => {
    if (isLoaded && passagePlace(open?.metadata) !== null) {
      opened.current?.scrollIntoView?.({ block: "start" });
    }
  }, [isLoaded, open]);

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    const query = text.trim();
    if (query !== "") {
      setSubmitted({ query, scope: toScope(filters), at: day ? endOf(day) : undefined });
    }
  };

  let results;
  if (submitted === null) {
    results = (
      <p className="text-sm text-muted-foreground">
        {t("Search the indexed sources: files, specs, tracker items and commits.")}
      </p>
    );
  } else if (search.isLoading) {
    results = (
      <Loading label={t("Searching…")}>
        <div className="flex flex-col gap-2">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      </Loading>
    );
  } else if (search.isError && !search.data) {
    results = (
      <ErrorState
        title={t("Search failed")}
        description={errorDetail(search.error)}
        onRetry={() => void search.refetch()}
      />
    );
  } else if (search.data) {
    results = (
      <div className="flex flex-col gap-3">
        {submitted.at ? <PastNotice at={submitted.at} data={search.data.pages[0]} /> : null}
        <LegsLine data={search.data.pages[0]} />
        {found.length === 0 ? (
          <EmptyState
            icon={<SearchX aria-hidden />}
            title={t("No passages match")}
            description={t("Try other words, or fewer filters.")}
          />
        ) : (
          <ol className="flex flex-col gap-3" aria-label={t("Search results")}>
            {found.map((passage, index) => (
              <li
                key={passage.id ?? `${passage.source}:${index}`}
                className="flex min-w-0 flex-col gap-2 rounded-lg border border-border bg-card p-3"
              >
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                  {passage.source_id && passage.path ? (
                    <button
                      type="button"
                      onClick={(event) => {
                        opener.current = event.currentTarget;
                        setOpen(passage);
                      }}
                      className="break-all text-left text-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {nameOf(passage)}
                    </button>
                  ) : (
                    <span className="break-all text-sm font-medium text-foreground">
                      {passage.path ?? t("(no path)")}
                    </span>
                  )}
                  <Place passage={passage} />
                  <OriginalLink passage={passage} />
                  <span>{sourceName(passage)}</span>
                  <span>{passage.chunk_type ?? t("chunk")}</span>
                  <span>{t("score {score}", { score: passage.score.toFixed(3) })}</span>
                  {passage.rerank_score != null ? (
                    <span>{t("rerank {rerank_score}", { rerank_score: passage.rerank_score.toFixed(3) })}</span>
                  ) : null}
                  <ExternalBadge passage={passage} />
                  {passage.url ? (
                    <a
                      href={passage.url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {t("Open on GitHub")}{" "}<span className="sr-only">{passage.path}</span>
                    </a>
                  ) : null}
                </div>
                <PlainText text={passage.content} />
              </li>
            ))}
          </ol>
        )}
        <NextPage query={search} label={t("Show more results")} />
      </div>
    );
  }

  return (
    <section aria-labelledby="knowledge-search" className="flex flex-col gap-3">
      <h2 id="knowledge-search" className="text-sm font-semibold text-foreground">
        {t("Search")}
      </h2>
      <form
        role="search"
        onSubmit={onSubmit}
        className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
      >
        <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
          <label htmlFor="knowledge-query" className="text-sm font-medium text-foreground">
            {t("Search knowledge")}
          </label>
          <input
            id="knowledge-query"
            type="search"
            value={text}
            onChange={(event) => setText(event.target.value)}
            placeholder={t("e.g. token rotation policy")}
            className={FIELD}
          />
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor="knowledge-kind" className="text-sm font-medium text-foreground">
            {t("Source kind")}
          </label>
          <select
            id="knowledge-kind"
            value={filters.kind}
            onChange={(event) => setFilters({ ...filters, kind: event.target.value })}
            className={FIELD}
          >
            <option value="">{t("All kinds")}</option>
            {SOURCE_KINDS.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </div>
        <div className="flex min-w-0 flex-col gap-1">
          <label htmlFor="knowledge-source" className="text-sm font-medium text-foreground">
            {t("Source")}
          </label>
          <select
            id="knowledge-source"
            value={filters.source}
            onChange={(event) => setFilters({ ...filters, source: event.target.value })}
            className={FIELD}
          >
            <option value="">{t("All sources")}</option>
            {(sources ?? []).map((source) => (
              <option key={source.id} value={source.id}>
                {source.name}
              </option>
            ))}
          </select>
        </div>
        <div className="flex min-w-0 basis-40 flex-col gap-1">
          <label htmlFor="knowledge-path" className="text-sm font-medium text-foreground">
            {t("File path")}
          </label>
          <input
            id="knowledge-path"
            value={filters.path}
            onChange={(event) => setFilters({ ...filters, path: event.target.value })}
            placeholder={t("e.g. docs/ or *.py")}
            className={FIELD}
          />
        </div>
        {(["from", "to"] as const).map((end) => (
          <div key={end} className="flex flex-col gap-1">
            <label
              htmlFor={`knowledge-indexed-${end}`}
              className="text-sm font-medium text-foreground"
            >
              {end === "from" ? t("Indexed from") : t("Indexed until")}
            </label>
            <input
              id={`knowledge-indexed-${end}`}
              type="date"
              value={filters[end]}
              onChange={(event) => setFilters({ ...filters, [end]: event.target.value })}
              className={FIELD}
            />
          </div>
        ))}
        <div className="flex flex-col gap-1">
          <label htmlFor="knowledge-day" className="text-sm font-medium text-foreground">
            {t("On a past date (optional)")}
          </label>
          <input
            id="knowledge-day"
            type="date"
            value={day}
            onChange={(event) => setDay(event.target.value)}
            className={FIELD}
          />
        </div>
        <Button type="submit">{t("Search")}</Button>
      </form>
      {results}

      <Dialog open={open !== null} onOpenChange={(next) => !next && setOpen(null)}>
        <DialogContent
          className="max-h-[85vh] max-w-3xl overflow-y-auto"
          onCloseAutoFocus={(event) => {
            // No DialogTrigger: return focus to the hit that opened the view.
            event.preventDefault();
            opener.current?.focus();
          }}
        >
          <DialogHeader>
            <DialogTitle className="break-all pr-6">{open ? nameOf(open) : null}</DialogTitle>
            <DialogDescription className="break-all">
              {open ? `${sourceName(open)} · ${open.source}` : null}
              {submitted?.at ? t(" · as it was at the end of {at}", { at: formatDay(submitted.at) }) : null}
            </DialogDescription>
          </DialogHeader>
          {open ? <ExternalBadge passage={open} /> : null}
          {doc.isLoading ? (
            <Loading label={t("Loading document…")}>
              <Skeleton className="h-40 w-full" />
            </Loading>
          ) : doc.isError && !doc.data ? (
            <ErrorState
              title={t("Document didn't load")}
              description={errorDetail(doc.error)}
              onRetry={() => void doc.refetch()}
            />
          ) : lastPart ? (
            <div className="flex min-w-0 flex-col gap-2">
              {lastPart.truncated ? (
                <p className="text-sm text-warning">
                  {t(
                    "Showing {count} of {total_chunks} chunks.",
                    { count: read.length, total_chunks: lastPart.total_chunks },
                  )}
                </p>
              ) : null}
              {read.map((passage, index) => (
                <div
                  key={passage.id ?? index}
                  ref={passage.id != null && passage.id === open?.id ? opened : undefined}
                  className="flex flex-col gap-1 text-xs"
                >
                  <Place passage={passage} />
                  <PlainText text={passage.content} />
                </div>
              ))}
              <NextPage query={doc} label={t("Read on")} />
            </div>
          ) : null}
        </DialogContent>
      </Dialog>
    </section>
  );
}
