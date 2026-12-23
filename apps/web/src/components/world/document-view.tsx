"use client";

/**
 * One version of a document (#761): its text as it was read, scrolled to the
 * quote named in the address, its other versions, and the facts read from it.
 * The text is untrusted (ADR-0014), so it is only ever shown as plain text.
 */

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useSyncExternalStore } from "react";

import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { WorldDocumentOut, WorldDocumentPageOut } from "@/lib/api/types";

import { t } from "@/lib/i18n";
import { codeWords } from "@/lib/i18n/codes";

import { DocumentActions } from "./document-actions";
import { Speakers } from "./speakers";
import {
  documentName,
  errorDetail,
  findQuote,
  formatTimestamp,
  formatValidBound,
  isReadFile,
  readableMarks,
} from "./world-format";

const onHashChange = (changed: () => void) => {
  window.addEventListener("hashchange", changed);
  return () => window.removeEventListener("hashchange", changed);
};

/** The quote in the address (`#quote=…`), which is never sent to the server. */
function useQuote(): string {
  const hash = useSyncExternalStore(
    onHashChange,
    () => window.location.hash,
    () => "",
  );
  return new URLSearchParams(hash.slice(1)).get("quote") ?? "";
}

export function DocumentView({
  id,
  client = apiClient,
}: {
  id: string;
  client?: ScfApiClient;
}) {
  const quote = useQuote();
  const page = useQuery({
    queryKey: ["world", "document", id],
    queryFn: () => client.getWorldDocument(id),
  });
  const versions = useQuery({
    queryKey: ["world", "document", id, "versions"],
    queryFn: () => client.listWorldDocumentVersions(id),
  });

  if (page.isError) {
    return (
      <ErrorState
        title={t("The document didn't load")}
        description={errorDetail(page.error)}
        onRetry={() => void page.refetch()}
      />
    );
  }
  if (!page.data) {
    return (
      <Loading label={t("Loading document…")}>
        <Skeleton className="h-64 w-full" />
      </Loading>
    );
  }
  const document = page.data;

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <h1 className="break-all font-display text-xl font-semibold tracking-tight text-foreground">
            {documentName(document)}
          </h1>
          <p className="text-sm text-muted-foreground">{describe(document)}</p>
        </div>
        <DocumentActions document={document} client={client} />
      </div>

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_20rem]">
        <section aria-label={t("Text")} className="flex min-w-0 flex-col gap-2">
          <Text document={document} quote={quote} />
        </section>
        <div className="flex flex-col gap-6">
          <Speakers document={document} client={client} />
          <section className="flex flex-col gap-2">
            <h2 className="text-sm font-semibold text-foreground">{t("Versions")}</h2>
            {versions.isError ? (
              <p role="alert" className="text-sm text-danger">
                {errorDetail(versions.error)}
              </p>
            ) : null}
            <ul className="flex flex-col gap-1 text-sm">
              {versions.data?.items.map((version) => (
                <li key={version.id}>
                  {version.id === document.id ? (
                    <span aria-current="page">{describe(version)}</span>
                  ) : (
                    <Link
                      href={`/world/documents/${version.id}`}
                      className="text-primary underline-offset-4 hover:underline"
                    >
                      {describe(version)}
                    </Link>
                  )}
                </li>
              ))}
            </ul>
          </section>
          <section className="flex flex-col gap-2">
            <h2 className="text-sm font-semibold text-foreground">{t("Facts read from it")}</h2>
            {document.read_facts.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t("None.")}</p>
            ) : (
              <ul className="flex flex-col gap-1 text-sm">
                {document.read_facts.map((fact) => (
                  <li key={fact.id}>
                    <Link
                      href={`/world?entity=${encodeURIComponent(fact.subject_id)}`}
                      className="text-primary underline-offset-4 hover:underline"
                    >
                      {fact.subject}
                    </Link>{" "}
                    {fact.phrase} {fact.target}
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}

function describe(document: WorldDocumentOut): string {
  const status = codeWords(document.status === "done" ? "read" : document.status);
  const dated = formatValidBound(
    document.doc_date,
    document.doc_date_precision ?? "unknown",
  );
  return dated ? t(
    "Version {version}, {status}, {created_at}, dated {dated}",
    {
      version: document.version,
      status,
      created_at: formatTimestamp(document.created_at),
      dated,
    },
  ) : t(
    "Version {version}, {status}, {created_at}",
    {
      version: document.version,
      status,
      created_at: formatTimestamp(document.created_at),
    },
  );
}

function Text({ document, quote }: { document: WorldDocumentPageOut; quote: string }) {
  const { text } = document;
  if (text === null) {
    return (
      <>
        {quote ? <blockquote className="text-sm">“{quote}”</blockquote> : null}
        <p className="text-sm text-muted-foreground">
          {document.index_state === "failed"
            ? t(
              "This file could not be read: {index_error}.",
              { index_error: String(document.index_error) },
            )
            : document.index_state === "pending"
              ? t("This file is still to be read.")
              : t("The text of this version is not available.")}
        </p>
      </>
    );
  }
  const found = quote ? findQuote(text, quote) : null;
  const [start, end] = found ?? [0, 0];
  return (
    <>
      {quote && !found ? (
        <p role="status" className="text-sm text-warning">
          {t("The quote is not in this text any more.")}
        </p>
      ) : null}
      {isReadFile(document) ? (
        <p className="text-xs text-muted-foreground">
          {t("This is the text of the file. SCF doesn't keep the file itself.")}
        </p>
      ) : null}
      <pre className="whitespace-pre-wrap break-words rounded-lg border border-border bg-card p-4 font-sans text-sm text-foreground">
        {readableMarks(text.slice(0, start), document.speakers)}
        {found ? (
          <mark
            ref={(mark) => {
              mark?.scrollIntoView?.({ block: "center" });
            }}
          >
            {text.slice(start, end)}
          </mark>
        ) : null}
        {readableMarks(text.slice(end), document.speakers)}
      </pre>
    </>
  );
}
