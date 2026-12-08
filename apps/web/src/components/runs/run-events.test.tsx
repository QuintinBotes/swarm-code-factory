import { act, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ScfApiClient } from "@/lib/api/client";
import type { PullRequestStatus, RunEvent } from "@/lib/api/types";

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

const notFound = () => Promise.resolve(new Response("{}", { status: 404 }));

function renderEvents(fetchImpl: typeof fetch = notFound) {
  const sources: FakeEventSource[] = [];
  const client = new ScfApiClient({ baseUrl: "http://api.test", fetch: fetchImpl });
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

  it("shows the pull request card and re-reads it when the run reports a change", async () => {
    const pending: PullRequestStatus = {
      number: 9,
      url: "https://github.com/acme/widgets/pull/9",
      state: "open",
      draft: false,
      head_commit: "abc123",
      checks: { passed: 2, failed: 0, pending: 1, failing: [] },
      reviews: [{ reviewer: "alice", state: "APPROVED" }],
      mergeable_state: "blocked",
      blocked_reason: { code: "checks_pending", detail: "e2e" },
      stale: false,
    };
    const failing: PullRequestStatus = {
      ...pending,
      checks: { passed: 2, failed: 1, pending: 0, failing: ["e2e"] },
      reviews: [{ reviewer: "bob", state: "CHANGES_REQUESTED" }],
      blocked_reason: { code: "checks_failing", detail: "e2e" },
    };
    const answers = [pending, failing];
    const fetchImpl = vi.fn((url: string) => {
      expect(url).toBe(`http://api.test/agent/runs/${RUN_ID}/pull-request`);
      return Promise.resolve(Response.json(answers.shift()));
    });
    const [source] = renderEvents(fetchImpl as unknown as typeof fetch);

    act(() =>
      source.emit({
        seq: 1,
        type: "artifact.created",
        summary: "Opened pull request #9",
        enforcement: "gated",
        payload: { kind: "pull_request", url: "https://github.com/acme/widgets/pull/9", number: 9 },
      }),
    );
    const card = screen.getByRole("region", { name: /pull request status/i });
    expect(within(card).getByRole("link", { name: /pull request #9/i })).toHaveAttribute(
      "href",
      "https://github.com/acme/widgets/pull/9",
    );
    expect(await within(card).findByText("Checks are still running: e2e.")).toBeInTheDocument();
    expect(within(card).getByText("Open")).toBeInTheDocument();
    expect(within(card).getByText("2 passed, 0 failed, 1 pending")).toBeInTheDocument();
    expect(within(card).getByText("alice approved")).toBeInTheDocument();

    act(() =>
      source.emit({
        seq: 2,
        type: "thread.state",
        summary: "Waiting for review",
        enforcement: "observed",
        payload: {},
      }),
    );
    expect(await within(card).findByText("Checks are failing: e2e.")).toBeInTheDocument();
    expect(within(card).getByText("2 passed, 1 failed (e2e), 0 pending")).toBeInTheDocument();
    expect(within(card).getByText("bob requested changes")).toBeInTheDocument();
    await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(2));
  });
});
