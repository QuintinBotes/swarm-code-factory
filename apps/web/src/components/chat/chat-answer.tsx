"use client";

/**
 * One answer: the moment it is about, its text with a button for each number,
 * and how it ended. The text is untrusted (ADR-0014): it is shown as plain
 * text, so a link in it is no link and a picture isn't loaded.
 */

import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { toIso } from "@/components/world/world-format";
import type { ChatSource } from "@/lib/api/types";

import type { AnswerShown } from "./use-answer";

export const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export interface Moment {
  at?: string;
  asOf?: string;
}

function day(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { dateStyle: "long" });
}

/** "About 14 March 2026, as known today". */
export function describeMoment({ at, as_of }: Pick<AnswerShown, "at" | "as_of">): string {
  return `About ${at ? day(at) : "now"}, as known ${as_of ? `on ${day(as_of)}` : "today"}`;
}

/** An instant as a `datetime-local` value. */
function toLocal(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export function ChatAnswer({
  answer,
  steps,
  busy,
  onOpen,
  onRetry,
  onMove,
}: {
  answer: AnswerShown;
  steps: { tool: string; error: string | null }[];
  /** An answer is being written, so none can be asked for. */
  busy: boolean;
  onOpen: (source: ChatSource, from: HTMLElement) => void;
  onRetry: () => void;
  onMove: (moment: Moment) => void;
}) {
  const running = answer.status === "running";
  return (
    <div className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3">
      {running ? (
        <p className="text-xs text-muted-foreground">{describeMoment(answer)}</p>
      ) : (
        <MomentForm key={`${answer.at}${answer.as_of}`} answer={answer} busy={busy} onMove={onMove} />
      )}
      {steps.length > 0 && (running || steps.some((step) => step.error)) ? (
        <ul className="text-xs text-muted-foreground">
          {steps.map((step, index) => (
            <li key={index}>
              Looked with {step.tool.replaceAll("_", " ")}
              {step.error ? `: ${step.error}` : null}
            </li>
          ))}
        </ul>
      ) : null}
      <p className="whitespace-pre-wrap break-words text-sm text-foreground" aria-busy={running}>
        <Numbered answer={answer} onOpen={onOpen} />
        {running && answer.text === "" ? (
          <span className="text-muted-foreground">Looking for sources…</span>
        ) : null}
      </p>
      {answer.status === "stopped" ? (
        <p className="text-sm font-medium text-foreground">Stopped. This answer isn&apos;t complete.</p>
      ) : null}
      {answer.error ? <p className="text-sm font-medium text-foreground">{answer.error}</p> : null}
      {running ? null : (
        <div>
          <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onRetry}>
            Retry
          </Button>
        </div>
      )}
    </div>
  );
}

function Numbered({
  answer,
  onOpen,
}: {
  answer: AnswerShown;
  onOpen: (source: ChatSource, from: HTMLElement) => void;
}) {
  return answer.text.split(/(\[\d+\])/).map((part, index) => {
    const number = /^\[(\d+)\]$/.exec(part)?.[1];
    const source = answer.sources.find((one) => String(one.number) === number);
    if (!source) return part;
    return (
      <button
        key={index}
        type="button"
        aria-label={`Source ${source.number}`}
        title={source.source}
        onClick={(event) => onOpen(source, event.currentTarget)}
        className="rounded-sm text-foreground underline underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {part}
      </button>
    );
  });
}

function MomentForm({
  answer,
  busy,
  onMove,
}: {
  answer: AnswerShown;
  busy: boolean;
  onMove: (moment: Moment) => void;
}) {
  const id = useId();
  const [at, setAt] = useState(toLocal(answer.at));
  const [asOf, setAsOf] = useState(toLocal(answer.as_of));
  return (
    <details className="text-xs text-muted-foreground">
      <summary className="cursor-pointer">
        {describeMoment(answer)} <span className="underline">Change</span>
      </summary>
      <form
        className="mt-2 flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          onMove({ at: toIso(at), asOf: toIso(asOf) });
        }}
      >
        <label htmlFor={`${id}-at`} className="flex flex-col gap-1">
          True on
          <input
            id={`${id}-at`}
            type="datetime-local"
            value={at}
            onChange={(event) => setAt(event.target.value)}
            className={FIELD}
          />
        </label>
        <label htmlFor={`${id}-as-of`} className="flex flex-col gap-1">
          Known by
          <input
            id={`${id}-as-of`}
            type="datetime-local"
            value={asOf}
            onChange={(event) => setAsOf(event.target.value)}
            className={FIELD}
          />
        </label>
        <Button type="submit" variant="outline" size="sm" disabled={busy}>
          Ask again
        </Button>
      </form>
    </details>
  );
}
