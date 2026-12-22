"use client";

import Link from "next/link";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import { sourceName } from "@/components/world/world-format";
import type { ChatSource } from "@/lib/api/types";

const LINK = "text-foreground underline underline-offset-4";

/** What a number stands for, as it was shown to the model. Untrusted: plain text only. */
export function ChatSourcePanel({ source, onClose }: { source: ChatSource; onClose: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), [source]);

  const lines = source.start_line ? `, lines ${source.start_line} to ${source.end_line}` : "";
  const dates = [
    source.valid_from && `from ${source.valid_from}`,
    source.valid_to && `until ${source.valid_to}`,
  ].filter(Boolean);

  return (
    <aside
      aria-label="Source"
      onKeyDown={(event) => {
        if (event.key === "Escape") onClose();
      }}
      className="flex min-w-0 flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 ref={heading} tabIndex={-1} className="font-semibold text-foreground outline-none">
          Source {source.number}
        </h2>
        <Button type="button" variant="ghost" size="sm" onClick={onClose}>
          Close
        </Button>
      </div>
      <p className="break-all text-muted-foreground">
        {source.path ? `${source.path}${lines}` : sourceName(source.source)}
      </p>
      {source.labels.length > 0 ? <p className="font-medium text-foreground">{source.labels.join("; ")}</p> : null}
      {source.kind === "fact" ? (
        <>
          <p className="break-words text-foreground">{source.text}</p>
          {dates.length > 0 ? <p className="text-muted-foreground">True {dates.join(" ")}</p> : null}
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
              Open the document
            </Link>
          ) : null}
          {source.subject_id ? (
            <Link href={`/world?entity=${encodeURIComponent(source.subject_id)}`} className={LINK}>
              Open in the knowledge graph
            </Link>
          ) : null}
        </>
      ) : (
        <blockquote className="whitespace-pre-wrap break-words border-l-2 border-border pl-3">
          <mark>{source.text}</mark>
        </blockquote>
      )}
    </aside>
  );
}
