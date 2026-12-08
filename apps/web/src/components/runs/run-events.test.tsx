import { act, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ScfApiClient } from "@/lib/api/client";
import type { RunEvent } from "@/lib/api/types";

import { RunEvents } from "./run-events";

const RUN_ID = "11111111-1111-4111-8111-111111111111";

/** A stand-in for the browser's EventSource that the test pushes named events through. */
class FakeEventSource extends EventTarget {
  closed = false;
  constructor(readonly url: string) {
    super();
  }
  close() {
    this.closed = true;
  }
  emit(event: Omit<RunEvent, "run_id" | "ts">) {
    const data = JSON.stringify({ run_id: RUN_ID, ts: "2026-01-01T00:00:00Z", ...event });
    this.dispatchEvent(new MessageEvent(event.type, { data }));
  }
}

function renderEvents() {
  const sources: FakeEventSource[] = [];
  const client = new ScfApiClient({ baseUrl: "http://api.test" });
  render(
    <RunEvents
      runId={RUN_ID}
      client={client}
      openStream={(url) => {
        const source = new FakeEventSource(url);
        sources.push(source);
        return source as unknown as EventSource;
      }}
    />,
  );
  return sources;
}

describe("RunEvents", () => {
  it("shows events as they arrive, each labelled gated or observed, then the pull request", () => {
    const [source] = renderEvents();
    expect(source.url).toBe(`http://api.test/agent/runs/${RUN_ID}/events`);
    expect(screen.getByText(/waiting for the run/i)).toBeInTheDocument();

    act(() =>
      source.emit({
        seq: 1,
        type: "thread.started",
        summary: "Fix the widget",
        enforcement: "gated",
        payload: {},
      }),
    );
    const first = screen.getByText("Fix the widget").closest("li")!;
    expect(within(first).getByText("gated")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /pull request/i })).not.toBeInTheDocument();

    act(() =>
      source.emit({
        seq: 2,
        type: "agent.message",
        summary: "Reading the code",
        enforcement: "observed",
        payload: {},
      }),
    );
    const second = screen.getByText("Reading the code").closest("li")!;
    expect(within(second).getByText("observed")).toBeInTheDocument();

    act(() =>
      source.emit({
        seq: 3,
        type: "artifact.created",
        summary: "Opened pull request #9",
        enforcement: "gated",
        payload: { kind: "pull_request", url: "https://github.com/acme/widgets/pull/9", number: 9 },
      }),
    );
    expect(screen.getByRole("link", { name: /pull request #9/i })).toHaveAttribute(
      "href",
      "https://github.com/acme/widgets/pull/9",
    );
    expect(source.closed).toBe(false);

    act(() =>
      source.emit({
        seq: 4,
        type: "thread.completed",
        summary: "Done",
        enforcement: "observed",
        payload: { status: "succeeded" },
      }),
    );
    expect(screen.getAllByRole("listitem")).toHaveLength(4);
    expect(source.closed).toBe(true);
  });

  it("shows a replayed event once and links no pull request with a non-https url", () => {
    const [source] = renderEvents();
    const event = {
      seq: 1,
      type: "artifact.created" as const,
      summary: "Opened pull request #1",
      enforcement: "gated" as const,
      payload: { kind: "pull_request", url: "javascript:alert(1)", number: 1 },
    };
    act(() => source.emit(event));
    act(() => source.emit(event));

    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});
