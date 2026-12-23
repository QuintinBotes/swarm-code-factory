"use client";

/**
 * Help (`/help`): search SCF's own guides, as shipped with the running version,
 * and read one (`/help?page=<guide>`). The text is shown as it is written, in
 * Markdown, and needs no internet connection.
 */

import { useQuery } from "@tanstack/react-query";
import { LifeBuoy, SearchX } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { rich, t } from "@/lib/i18n";

const LINK =
  "text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const TEXT =
  "whitespace-pre-wrap break-words rounded-md bg-muted/50 p-3 font-mono text-xs text-foreground";

export interface HelpViewProps {
  /** The guide to read; without one, the search. */
  page?: string;
  client?: ScfApiClient;
}

export function HelpView({ page, client = apiClient }: HelpViewProps) {
  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6">
      {page ? <Guide page={page} client={client} /> : <HelpSearch client={client} />}
    </div>
  );
}

function HelpSearch({ client }: { client: ScfApiClient }) {
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const search = useQuery({
    queryKey: ["help", "search", query],
    queryFn: () => client.searchHelp(query),
    enabled: query !== "",
  });

  return (
    <>
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">{t("Help")}</h1>
        <p className="text-sm text-muted-foreground">
          {rich(
            "Search the guides that come with this version of SCF, or {link}.",
            {
              link: <Link href="/walkthrough" className={LINK}>
            {t("take the walkthrough")}
          </Link>,
            },
          )}
        </p>
      </div>
      <form
        role="search"
        onSubmit={(event) => {
          event.preventDefault();
          setQuery(text.trim());
        }}
        className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
      >
        <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
          <label htmlFor="help-query" className="text-sm font-medium text-foreground">
            {t("Search the guides")}
          </label>
          <input
            id="help-query"
            type="search"
            maxLength={500}
            value={text}
            onChange={(event) => setText(event.target.value)}
            placeholder={t("e.g. restore a backup")}
            className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
        </div>
        <Button type="submit">{t("Search")}</Button>
      </form>
      {query === "" ? (
        <EmptyState
          icon={<LifeBuoy aria-hidden />}
          title={t("How does SCF work?")}
          description={t("Look up setup, concepts, integrations, self-hosting and security.")}
        />
      ) : search.isLoading ? (
        <Loading label={t("Searching…")}>
          <Skeleton className="h-24 w-full" />
        </Loading>
      ) : search.isError ? (
        <ErrorState
          title={t("Search failed")}
          description={errorDetail(search.error)}
          onRetry={() => void search.refetch()}
        />
      ) : search.data && search.data.results.length > 0 ? (
        <ol className="flex flex-col gap-3" aria-label={t("Help results")}>
          {search.data.results.map((hit) => (
            <li
              key={`${hit.page}:${hit.line}`}
              className="flex min-w-0 flex-col gap-2 rounded-lg border border-border bg-card p-3"
            >
              <Link
                href={`/help?page=${encodeURIComponent(hit.page)}`}
                className={`text-sm font-medium ${LINK}`}
              >
                {hit.heading || hit.title}
              </Link>
              <span className="text-xs text-muted-foreground">{hit.page}</span>
              <pre className={TEXT}>{hit.text}</pre>
            </li>
          ))}
        </ol>
      ) : (
        <EmptyState
          icon={<SearchX aria-hidden />}
          title={t("No guide mentions this")}
          description={t("Try other words.")}
        />
      )}
    </>
  );
}

function Guide({ page, client }: { page: string; client: ScfApiClient }) {
  const guide = useQuery({
    queryKey: ["help", "guide", page],
    queryFn: () => client.getHelpGuide(page),
  });

  return (
    <>
      <Link href="/help" className={`text-sm ${LINK}`}>
        {t("Search the guides")}
      </Link>
      {guide.isError ? (
        <ErrorState
          title={t("Guide didn't load")}
          description={errorDetail(guide.error)}
          onRetry={() => void guide.refetch()}
        />
      ) : guide.data ? (
        <article className="flex min-w-0 flex-col gap-3">
          <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
            {guide.data.title}
          </h1>
          <p className="text-xs text-muted-foreground">
            {t("{page} · SCF {version}", { page: guide.data.page, version: guide.data.version })}
          </p>
          <pre className={TEXT}>{guide.data.text}</pre>
        </article>
      ) : (
        <Loading label={t("Loading guide…")}>
          <Skeleton className="h-40 w-full" />
        </Loading>
      )}
    </>
  );
}
