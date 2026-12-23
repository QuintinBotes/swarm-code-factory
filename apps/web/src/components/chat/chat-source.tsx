"use client";

import Link from "next/link";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import { sourceName } from "@/components/world/world-format";
import type { ChatSource } from "@/lib/api/types";
import { t } from "@/lib/i18n";

const LINK = "text-foreground underline underline-offset-4";

/** What a number stands for, as it was shown to the model. Untrusted: plain text only. */
export function ChatSourcePanel({ source, onClose }: { source: ChatSource; onClose: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), [source]);

  const lines = source.start_line ? t(
    ", lines {start_line} to {end_line}",
    { start_line: source.start_line, end_line: String(source.end_line) },
  ) : "";
  const dates = [
    source.valid_from && t("from {valid_from}", { valid_from: source.valid_from }),
    source.valid_to && t("until {valid_to}", { valid_to: source.valid_to }),
  ].filter(Boolean);

  return (
    <aside
      aria-label={t("Source")}
      onKeyDown={(event) => {
        if (event.key === "Escape") onClose();
      }}
      className="flex min-w-0 flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 ref={heading} tabIndex={-1} className="font-semibold text-foreground outline-none">
          {t("Source {number}", { number: source.number })}
        </h2>
        <Button type="button" variant="ghost" size="sm" onClick={onClose}>
          {t("Close")}
        </Button>
      </div>
      <p className="break-all text-muted-foreground">
        {source.path ? `${source.path}${lines}` : sourceName(source.source)}
      </p>
      {source.labels.length > 0 ? <p className="font-medium text-foreground">{source.labels.join("; ")}</p> : null}
      {source.kind === "fact" ? (
        <>
          <p className="break-words text-foreground">{source.text}</p>
          {dates.length > 0 ? <p className="text-muted-foreground">{t("True {dates}", { dates: dates.join(" ") })}</p> : null}
          {source.quote ? (
            <blockquote className="border-l-2 border-border pl-3">
              <mark>{source.quote}</mark>
            </blockquote>
          ) : null}
          {source.document_id ? (
            <Link
              href={`/world/documents/${source.document_id}#${new URLSearchParams({ quote: source.quote ?? "" })}`}
              className={LINK}
            >
              {t("Open the document")}
            </Link>
          ) : null}
          {source.subject_id ? (
            <Link href={`/world?entity=${encodeURIComponent(source.subject_id)}`} className={LINK}>
              {t("Open in the knowledge graph")}
            </Link>
          ) : null}
        </>
      ) : source.kind === "rows" ? (
        <DatabaseRows source={source} />
      ) : (
        <blockquote className="whitespace-pre-wrap break-words border-l-2 border-border pl-3">
          <mark>{source.text}</mark>
        </blockquote>
      )}
    </aside>
  );
}

function DatabaseRows({ source }: { source: ChatSource }) {
  const parameters = source.parameters ?? [];
  return (
    <>
      <details>
        <summary className="cursor-pointer text-foreground">{t("The query")}</summary>
        <pre className="mt-2 overflow-x-auto whitespace-pre-wrap break-words text-xs">{source.sql}</pre>
        {parameters.length > 0 ? (
          <ol className="mt-2 text-xs text-muted-foreground">
            {parameters.map((value, index) => (
              <li key={index} className="break-words">
                ${index + 1} = {value}
              </li>
            ))}
          </ol>
        ) : null}
      </details>
      <div
        className="max-h-96 overflow-auto focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        role="region"
        aria-label={t("Rows")}
        tabIndex={0}
      >
        <table className="w-full border-collapse text-left text-xs">
          <caption className="pb-1 text-left text-muted-foreground">{source.text}</caption>
          <thead>
            <tr>
              {source.columns?.map((column) => (
                <th key={column} scope="col" className="border-b border-border px-2 py-1">
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {source.rows?.map((row, index) => (
              <tr key={index}>
                {row.map((value, column) => (
                  <td key={column} className="border-b border-border px-2 py-1 align-top">
                    {value ?? <span className="text-muted-foreground">{t("empty")}</span>}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
