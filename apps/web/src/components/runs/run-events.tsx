"use client";

import { useEffect, useState } from "react";

import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { RUN_EVENT_TYPES, type RunEvent } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { PullRequestCard } from "./pull-request-card";

const TERMINAL = new Set<string>(["thread.completed", "thread.failed"]);

export type OpenEventStream = (url: string) => EventSource;

/** The browser's own `EventSource`: same-origin, so the session cookie goes with it. */
const openEventSource: OpenEventStream = (url) => new EventSource(url);

/** The pull request the run opened, from its `artifact.created` event, if any. */
export function pullRequestOf(events: RunEvent[]): { url: string; number?: number } | null {
  for (const event of [...events].reverse()) {
    const { kind, url, number } = event.payload;
    // Only an https link is rendered: the URL comes from stored run data.
    if (
      event.type === "artifact.created" &&
      kind === "pull_request" &&
      typeof url === "string" &&
      url.startsWith("https://")
    ) {
      return { url, number: typeof number === "number" ? number : undefined };
    }
  }
  return null;
}

/** A run's events as the stream delivers them, each marked gated or observed. */
export function RunEvents({
  runId,
  client = apiClient,
  openStream = openEventSource,
}: {
  runId: string;
  client?: ScfApiClient;
  openStream?: OpenEventStream;
}) {
  const [events, setEvents] = useState<RunEvent[]>([]);

  useEffect(() => {
    const source = openStream(client.runEventsUrl(runId));
    const onEvent = (message: MessageEvent<string>) => {
      let event: RunEvent;
      try {
        event = JSON.parse(message.data) as RunEvent;
      } catch {
        return;
      }
      // A reconnect resumes after Last-Event-ID, but never show one event twice.
      setEvents((prev) => (prev.some((e) => e.seq === event.seq) ? prev : [...prev, event]));
      // The server ends the stream after a terminal event; do not reconnect.
      if (TERMINAL.has(event.type)) source.close();
    };
    for (const type of RUN_EVENT_TYPES) source.addEventListener(type, onEvent);
    return () => source.close();
  }, [client, openStream, runId]);

  const pull = pullRequestOf(events);

  return (
    <section aria-label={t("Run events")} className="flex flex-col gap-3">
      {pull ? (
        <PullRequestCard
          runId={runId}
          client={client}
          url={pull.url}
          number={pull.number}
          refresh={events[events.length - 1].seq}
        />
      ) : null}
      <h2 className="font-display text-base font-semibold tracking-tight">{t("Events")}</h2>
      {events.length === 0 ? (
        <p className="text-sm text-muted-foreground">{t("Waiting for the run's first event…")}</p>
      ) : (
        <ol className="flex flex-col gap-1 rounded-xl border border-border bg-card/40 p-2" aria-live="polite">
          {events.map((event) => (
            <li key={event.seq} className="flex items-baseline gap-3 px-2 py-1 text-sm">
              <span
                className={cn(
                  "shrink-0 rounded-full border px-2 py-0.5 text-[11px] font-medium uppercase tracking-wide",
                  event.enforcement === "gated"
                    ? "border-success/40 bg-success/10 text-success"
                    : "border-border bg-muted text-muted-foreground",
                )}
              >
                {event.enforcement}
              </span>
              <span className="shrink-0 font-mono text-xs text-muted-foreground">{event.type}</span>
              <span className="min-w-0 truncate">{event.summary}</span>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
