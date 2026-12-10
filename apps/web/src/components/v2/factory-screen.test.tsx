import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { WorkflowRunPage, WorkflowRunSummary } from "@/lib/api/types";

import { FactoryScreen } from "./factory-screen";

function run(id: string, overrides: Partial<WorkflowRunSummary> = {}): WorkflowRunSummary {
  return {
    id,
    task_id: `task-${id}`,
    title: `Run ${id}`,
    repository: "acme/widgets",
    state: "executing",
    status: "running",
    station: "build",
    station_since: new Date(Date.now() - 2 * 3_600_000).toISOString(),
    waiting_on_person: false,
    started_at: "2026-12-01T08:00:00Z",
    updated_at: new Date(Date.now() - 3 * 3_600_000).toISOString(),
    attempts: 1,
    cost_usd: null,
    unpriced_calls: 0,
    ...overrides,
  };
}

const IN_FLIGHT = [
  run("r1", { attempts: 3, cost_usd: 1.5, unpriced_calls: 1 }),
  run("r2", { station: "spec", waiting_on_person: true, repository: "acme/api" }),
  run("r3", { station: "triage", station_since: null, repository: null, unpriced_calls: 2 }),
];
const ENDED = [
  run("r4", { station: "verify", status: "failed" }),
  run("r5", { station: "done", status: "succeeded", cost_usd: 2, attempts: 2 }),
];

function makeClient(inFlight = IN_FLIGHT, ended = ENDED) {
  return {
    listWorkflowRuns: vi.fn(
      ({ active }: { active: boolean }): Promise<WorkflowRunPage> =>
        Promise.resolve({ items: active ? inFlight : ended, next_cursor: null }),
    ),
  };
}

function renderScreen(client = makeClient()) {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FactoryScreen client={client as unknown as ScfApiClient} />
    </QueryClientProvider>,
  );
}

const column = (name: string) => screen.findByRole("region", { name });
const card = async (id: string) =>
  (await screen.findByRole("link", { name: `Run ${id}` })).closest("li")!;

describe("FactoryScreen", () => {
  it("puts each run in its station's column, with a count", async () => {
    renderScreen();
    const counts: Record<string, number> = {
      Spec: 1,
      Plan: 0,
      Build: 1,
      Verify: 1,
      Review: 0,
      Done: 1,
      Elsewhere: 1,
    };
    for (const [name, count] of Object.entries(counts)) {
      const found = await column(name);
      expect(within(found).getByRole("heading")).toHaveTextContent(`${name} (${count})`);
      expect(within(found).queryAllByRole("listitem")).toHaveLength(count);
    }
    expect(await card("r3")).toHaveTextContent("Triage");
  });

  it("has only the six columns while every run is at one of them", async () => {
    renderScreen(makeClient([run("r1")], []));
    await column("Build");
    expect(screen.getAllByRole("region")).toHaveLength(6);
  });

  it("shows each run's repository, time in station, repairs and cost", async () => {
    renderScreen();
    expect(await card("r1")).toHaveTextContent("acme/widgetsHere for 2.0 h2 repairs · $1.50 or more");
    expect(await card("r2")).toHaveTextContent("0 repairs · no cost yet");
    expect(await card("r3")).toHaveTextContent(
      "No repositoryTriageHere since a time not recorded0 repairs · cost unknown",
    );
    expect(await card("r5")).toHaveTextContent("Ended 3h ago1 repair · $2.00");
  });

  it("colours a run by its state, and says it in words", async () => {
    renderScreen();
    expect(await card("r1")).not.toHaveClass("border-danger", "border-needs-you");
    const waiting = await card("r2");
    expect(waiting).toHaveClass("border-needs-you");
    expect(waiting).toHaveTextContent("Needs you");
    const failed = await card("r4");
    expect(failed).toHaveClass("border-danger");
    expect(failed).toHaveTextContent("Failed");
  });

  it("opens a run's change from its card", async () => {
    renderScreen();
    expect(await screen.findByRole("link", { name: "Run r1" })).toHaveAttribute(
      "href",
      expect.stringMatching(/\?change=r1$/),
    );
  });

  it("filters by repository", async () => {
    renderScreen();
    const filter = await screen.findByRole("combobox", { name: "Repository" });
    expect(within(filter).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "All",
      "acme/api",
      "acme/widgets",
    ]);
    fireEvent.change(filter, { target: { value: "acme/api" } });
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(await card("r2")).toBeInTheDocument();
  });

  it("shows only the problems", async () => {
    renderScreen();
    fireEvent.click(await screen.findByRole("checkbox", { name: "Show only problems" }));
    expect(screen.getAllByRole("listitem").map((li) => within(li).getByRole("link").textContent))
      .toEqual(["Run r2", "Run r4"]);
  });

  it("reads every run in flight, and one that ended in between once", async () => {
    const client = makeClient();
    client.listWorkflowRuns
      .mockResolvedValueOnce({ items: [run("p1")], next_cursor: "next" })
      .mockResolvedValueOnce({ items: [run("p2")], next_cursor: null })
      .mockResolvedValueOnce({
        items: [run("p2", { status: "succeeded", station: "done" })],
        next_cursor: "older",
      });
    renderScreen(client);
    await screen.findAllByRole("listitem");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(client.listWorkflowRuns.mock.calls.map(([query]) => query)).toEqual([
      { active: true, limit: 200, cursor: undefined },
      { active: true, limit: 200, cursor: "next" },
      { active: false, limit: 50 },
    ]);
    expect(within(await column("Done")).getByRole("link", { name: "Run p2" })).toBeVisible();
  });

  it("says when there are no runs", async () => {
    renderScreen(makeClient([], []));
    expect(await screen.findByText("No runs yet")).toBeInTheDocument();
  });

  it("offers a retry when the runs cannot load", async () => {
    const client = makeClient();
    client.listWorkflowRuns.mockRejectedValueOnce(new Error("down"));
    renderScreen(client);
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await card("r1")).toBeInTheDocument();
  });

  it("has no serious axe violations", async () => {
    renderScreen();
    await column("Build");
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
