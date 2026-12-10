import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { Change, FactoryMetric, FactoryMetricsReport } from "@/lib/api/types";

import { ShippedScreen } from "./shipped-screen";

const metric = (value: number | null, sample_size: number): FactoryMetric => ({
  value,
  sample_size,
  available: value !== null,
});

const REPORT: FactoryMetricsReport = {
  autonomous_merge_rate: metric(0.75, 8),
  cost_per_merged_change: { ...metric(1.5, 8), unpriced_cost_events: 2 },
  revert_rate: { ...metric(0, 6), provisional: true },
  human_intervention_rate: metric(0.25, 8),
  cycle_time: metric(7200, 6),
};
/** An empty window: the cost's numerator is still reported, its value is not. */
const EMPTY: FactoryMetricsReport = {
  autonomous_merge_rate: metric(null, 0),
  cost_per_merged_change: { ...metric(null, 3), unpriced_cost_events: 0 },
  revert_rate: { ...metric(null, 0), provisional: false },
  human_intervention_rate: metric(null, 0),
  cycle_time: metric(null, 0),
};

function change(pr: number, overrides: Partial<Change> = {}): Change {
  return {
    id: `c${pr}`,
    agent_run_id: `a${pr}`,
    repository: "acme/widgets",
    pr_number: pr,
    outcome: "landed",
    outcome_at: new Date(Date.now() - 2 * 3_600_000).toISOString(),
    reverted: false,
    reverted_by_pr_number: null,
    incidents: [],
    verdict: "worked",
    ...overrides,
  };
}

const CHANGES = [
  change(1),
  change(2, {
    verdict: "failed",
    reverted: true,
    reverted_by_pr_number: 9,
    incidents: [{ id: "i1", title: "Checkout is down" }],
  }),
  change(3, { verdict: "unmeasured" }),
  change(4, { verdict: "pending" }),
  change(5, { outcome: "closed", verdict: null }),
];

const incident = (key: string, lifecycle_state: string) => ({
  id: key,
  key,
  title: `About ${key}`,
  severity: "high",
  lifecycle_state,
  created_at: "2026-12-01T08:00:00Z",
});

function renderScreen(overrides: Record<string, unknown> = {}) {
  const client = {
    getFactoryMetrics: () => Promise.resolve(REPORT),
    listChanges: vi.fn(() => Promise.resolve({ landed: 4, items: CHANGES })),
    listIncidentRecords: () =>
      Promise.resolve([
        incident("INC-1", "monitoring"),
        incident("INC-2", "closed"),
        incident("INC-3", "cancelled"),
        incident("INC-4", "failed"),
      ]),
    ...overrides,
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ShippedScreen client={client as unknown as ScfApiClient} />
    </QueryClientProvider>,
  );
}

const panel = (name: string) => screen.findByRole("region", { name });
const numbers = async () => {
  await screen.findByText("Revert rate");
  return screen.getAllByRole("term").map((term) => term.parentElement!.textContent);
};

describe("ShippedScreen", () => {
  it("shows the five factory numbers with their sample sizes", async () => {
    renderScreen();
    expect(await numbers()).toEqual([
      "Autonomous merge rate75.0%8 settled attempts",
      "Cost per merged change$1.508 settled attempts, unpriced costs: 2",
      "Revert rate0.0%6 landed changes, provisional",
      "Human intervention rate25.0%8 settled attempts",
      "Median cycle time2.0 h6 landed changes",
    ]);
  });

  it("says a number is not available, never zero, for an empty window", async () => {
    renderScreen({ getFactoryMetrics: () => Promise.resolve(EMPTY) });
    expect(await numbers()).toEqual([
      "Autonomous merge rateNot available0 settled attempts",
      "Cost per merged changeNot available3 settled attempts",
      "Revert rateNot available0 landed changes",
      "Human intervention rateNot available0 settled attempts",
      "Median cycle timeNot available0 landed changes",
    ]);
  });

  it("lists the landed changes with their verdicts", async () => {
    renderScreen();
    const rows = await within(await panel("Landed changes")).findAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "acme/widgets #1Worked2h ago",
      "acme/widgets #2FailedReverted by #9Incident: Checkout is down2h ago",
      "acme/widgets #3Unmeasured2h ago",
      "acme/widgets #4Pending2h ago",
    ]);
    expect(within(rows[0]).getByRole("link")).toHaveAttribute("href", "/runs/a1");
  });

  it("says when it lists only the newest", async () => {
    renderScreen({ listChanges: () => Promise.resolve({ landed: 300, items: CHANGES }) });
    expect(await screen.findByText("The newest 4 of 300.")).toBeInTheDocument();
  });

  it("lists the open incidents", async () => {
    renderScreen();
    const rows = await within(await panel("Open incidents")).findAllByRole("link");
    expect(rows.map((row) => row.textContent)).toEqual(["INC-1 About INC-1", "INC-4 About INC-4"]);
  });

  it("says when nothing landed and nothing is broken", async () => {
    renderScreen({
      listChanges: () => Promise.resolve({ landed: 0, items: [] }),
      listIncidentRecords: () => Promise.resolve([]),
    });
    expect(await screen.findByText("No landed changes.")).toBeInTheDocument();
    expect(await screen.findByText("No open incidents.")).toBeInTheDocument();
  });

  it("tells a panel that failed from one the API does not have", async () => {
    renderScreen({
      getFactoryMetrics: () => Promise.reject(new ApiError(404, "Not Found", null)),
      listChanges: () => Promise.reject(new ApiError(500, "down", null)),
    });
    expect(await within(await panel("Factory numbers")).findByText("Not available")).toBeVisible();
    expect(
      await within(await panel("Landed changes")).findByRole("button", { name: "Try again" }),
    ).toBeVisible();
  });

  it("has no serious axe violations", async () => {
    renderScreen();
    await numbers();
    await screen.findByText("Worked");
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
