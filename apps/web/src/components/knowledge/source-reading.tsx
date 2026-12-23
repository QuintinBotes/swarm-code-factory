"use client";

/**
 * Reading one source's documents for facts (#760): an admin's switch with its
 * daily limit beside it, what today has used, and the cost so far. Below them
 * its documents, and how many versions of each are kept (#761). Scans and pictures
 * and recordings are read only when an admin switches that on as well (#785).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useId, useState } from "react";

import { SsoSwitch } from "@/components/sso/sso-switch";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { DocumentActions } from "@/components/world/document-actions";
import { documentName, errorDetail } from "@/components/world/world-format";
import type { ScfApiClient } from "@/lib/api/client";
import type { KnowledgeReading, KnowledgeSourceSummary } from "@/lib/api/types";
import { t } from "@/lib/i18n";

const SUGGESTED_PAGES = 100;
const MAX_PAGES = 10_000;
const MAX_VERSIONS = 50;
/** The most documents one source lists. */
const LISTED = 200;
const NUMBER =
  "w-20 rounded-md border border-input bg-background px-2 py-1 text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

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
  const versionsId = useId();
  const [typed, setTyped] = useState<string | null>(null);
  const [typedVersions, setTypedVersions] = useState<string | null>(null);
  const reading = useQuery({ queryKey: key, queryFn: () => client.getSourceReading(source.id) });
  const save = useMutation({
    mutationFn: (pages: number) => client.setSourceReading(source.id, pages, versions),
    onSuccess: (saved) => {
      queryClient.setQueryData(key, saved);
      setTyped(null);
      setTypedVersions(null);
    },
  });

  const scans = useMutation({
    mutationFn: (also: { read_scans?: boolean; read_recordings?: boolean }) =>
      client.setSourceReading(source.id, saved, kept, also),
    onSuccess: (now) => queryClient.setQueryData(key, now),
  });

  const saved = reading.data?.pages_per_day ?? 0;
  const kept = reading.data?.versions_kept ?? 0;
  const versions = Number(typedVersions ?? kept);

  if (reading.isError) {
    return (
      <span role="alert" className="text-xs text-danger">
        {errorDetail(reading.error)}
      </span>
    );
  }
  if (!reading.data) return <Skeleton className="h-5 w-32" />;

  const on = saved > 0;
  const limit = typed ?? String(on ? saved : SUGGESTED_PAGES);
  const pages = Number(limit);
  const valid =
    Number.isInteger(pages) &&
    pages >= 1 &&
    pages <= MAX_PAGES &&
    Number.isInteger(versions) &&
    versions >= 1 &&
    versions <= MAX_VERSIONS;

  return (
    <div className="flex min-w-48 flex-col gap-2">
      {isAdmin ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (valid) save.mutate(on ? pages : 0);
          }}
          className="flex flex-col gap-2"
        >
          <SsoSwitch
            label={t("Read {name} for facts", { name: source.name })}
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
              className={NUMBER}
            />
            <label htmlFor={limitId}>
              {t("pages a day")}{" "}<span className="sr-only">{t("for {name}", { name: source.name })}</span>
            </label>
          </div>
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <input
              id={versionsId}
              type="number"
              min={1}
              max={MAX_VERSIONS}
              required
              value={typedVersions ?? String(kept)}
              onChange={(event) => setTypedVersions(event.target.value)}
              className={NUMBER}
            />
            <label htmlFor={versionsId}>
              {t("versions kept")}{" "}<span className="sr-only">{t("of each document of {name}", { name: source.name })}</span>
            </label>
            {(on && pages !== saved) || versions !== kept ? (
              <Button type="submit" size="sm" variant="outline" disabled={!valid || save.isPending}>
                {t("Save")}
              </Button>
            ) : null}
          </div>
          {on ? (
            <SsoSwitch
              label={t("Read scans and pictures of {name}", { name: source.name })}
              description={t("Their text is read on your own server, and each page counts as one of the day. This needs the file reader with Tesseract.")}
              checked={reading.data.read_scans}
              disabled={scans.isPending || save.isPending}
              onCheckedChange={(next) => scans.mutate({ read_scans: next })}
              tone="success"
            />
          ) : null}
          {on && source.uri === "scf:added" ? (
            <SsoSwitch
              label={t("Write out recordings of {name}", { name: source.name })}
              description={t("What is said, when, and by which speaker, on your own server. Ten minutes count as one page. This needs the file reader with the speech models.")}
              checked={reading.data.read_recordings}
              disabled={scans.isPending || save.isPending}
              onCheckedChange={(next) => scans.mutate({ read_recordings: next })}
              tone="success"
            />
          ) : null}
        </form>
      ) : null}
      <Progress reading={reading.data} />
      <Failures reading={reading.data} source={source} client={client} />
      <Documents reading={reading.data} source={source} client={client} />
      <div aria-live="polite" className="text-xs">
        {save.isError || scans.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(save.error ?? scans.error)}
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
        <p>{t("Not read for facts")}</p>
      ) : (
        <>
          <p>
            {t("{used} of {limit} pages read today", { used, limit })}
          </p>
          {left > 0 ? <p>{t("Documents left to read: {left}", { left })}</p> : null}
          {!reading.model_configured ? (
            <p className="text-warning">{t("No model is configured, so nothing is read.")}</p>
          ) : stopped ? (
            <p className="text-warning">{t("The daily limit is reached. Reading goes on tomorrow (UTC).")}</p>
          ) : null}
        </>
      )}
      {reading.cost_usd > 0 ? <p>{t("${cost_usd} so far", { cost_usd: reading.cost_usd.toFixed(4) })}</p> : null}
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
      <summary className="cursor-pointer text-danger">{t("{count} could not be read", { count })}</summary>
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

/** The newest version of each document, to look at, delete or bring back. */
function Documents({
  reading,
  source,
  client,
}: {
  reading: KnowledgeReading;
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
}) {
  const [open, setOpen] = useState(false);
  const documents = useQuery({
    queryKey: ["knowledge", "reading", source.id, "documents"],
    queryFn: () =>
      client.listWorldDocuments({ source: source.id, latest: true, limit: LISTED }),
    enabled: open,
  });
  if (Object.keys(reading.documents).length === 0) return null;
  return (
    <details className="text-xs" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-foreground">{t("Documents")}</summary>
      {documents.isError ? <p role="alert">{errorDetail(documents.error)}</p> : null}
      <ul className="mt-1 flex max-h-64 flex-col gap-2 overflow-y-auto">
        {documents.data?.items.map((document) => (
          <li key={document.id} className="flex flex-col">
            <Link
              href={`/world/documents/${document.id}`}
              className="break-all font-mono text-primary underline-offset-4 hover:underline"
            >
              {documentName(document)}
            </Link>
            <DocumentActions document={document} client={client} />
          </li>
        ))}
      </ul>
      {documents.data?.items.length === LISTED ? (
        <p className="mt-1 text-muted-foreground">{t("The newest {listed} are listed.", { listed: LISTED })}</p>
      ) : null}
    </details>
  );
}
