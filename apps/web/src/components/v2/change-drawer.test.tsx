import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { RunEvidence, StationVisit } from "@/lib/api/types";

import { ChangeDrawer } from "./change-drawer";

const push = vi.fn();
let search = "change=w1";
vi.mock("next/navigation", () => ({
  usePathname: () => "/v2/shipped",
  useRouter: () => ({ push }),
  useSearchParams: () => new URLSearchParams(search),
}));

const EVIDENCE: RunEvidence = {
  workflow_run_id: "w1",
  title: "Add a login form",
  agent_run_id: "a1",
  head_commit: "0123456789abcdef",
  criteria: { verdict: "unproven", proven: 2, total: 3 },
  checks: {
    verdict: "passed",
    passed: 1,
    total: 1,
    checks: [{ name: "unit tests", passed: true }],
    ci: "no_check_runs",
  },
  review: {
    verdict: "request_changes",
    reason: "diff_truncated",
    builder_family: "anthropic",
    reviewer_family: "openai",
  },
  red_team: { verdict: "not_run", reason: "no adversary configured" },
  risk: { risk_class: "high", reasons: ["rule:auth", "fallback"] },
  attestation_id: "att-1",
};
const NOTHING: RunEvidence = {
  ...EVIDENCE,
  agent_run_id: null,
  head_commit: null,
  criteria: { verdict: "unknown", proven: null, total: 3 },
  checks: { verdict: "unknown", passed: null, total: null, checks: [], ci: "unknown" },
  review: { ...EVIDENCE.review, verdict: "unknown", reason: null },
  red_team: { verdict: "unknown", reason: null },
  risk: { risk_class: "unknown", reasons: [] },
  attestation_id: null,
};

const VISITS: StationVisit[] = [
  {
    id: "v1",
    state: "fix_code",
    visit: 1,
    status: "succeeded",
    outcome: "pass",
    error_message: null,
    started_at: "2026-12-01T08:00:00Z",
    finished_at: "2026-12-01T08:10:00Z",
  },
  {
    id: "v2",
    state: "fix_code",
    visit: 2,
    status: "parked",
    outcome: null,
    error_message: "budget spent",
    started_at: "2026-12-01T09:00:00Z",
    finished_at: null,
  },
];

function renderDrawer(evidence: RunEvidence | Error = EVIDENCE, visits = VISITS) {
  const client = {
    getRunEvidence: vi.fn(() =>
      evidence instanceof Error ? Promise.reject(evidence) : Promise.resolve(evidence),
    ),
    listRunStations: vi.fn(() => Promise.resolve(visits)),
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ChangeDrawer client={client as unknown as ScfApiClient} />
    </QueryClientProvider>,
  );
  return client;
}

/** The marks, each as its short line and what it opens to. */
async function marks() {
  await screen.findByText("Criteria");
  return [...document.querySelectorAll("details")].map((mark) => [
    mark.querySelector("summary")!.textContent,
    mark.lastElementChild!.textContent,
  ]);
}

describe("ChangeDrawer", () => {
  beforeEach(() => {
    push.mockClear();
    search = "change=w1";
  });

  it("stays closed on an address that names no change", () => {
    search = "";
    const client = renderDrawer();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(client.getRunEvidence).not.toHaveBeenCalled();
  });

  it("shows the five trust marks, short, each opening to its evidence", async () => {
    const client = renderDrawer();
    expect(await screen.findByRole("heading", { name: "Add a login form" })).toBeVisible();
    expect(client.getRunEvidence).toHaveBeenCalledWith("w1");
    expect(screen.getByRole("dialog")).toHaveTextContent("Commit 01234567");
    expect(await marks()).toEqual([
      ["Criteria2 of 3 proven", "Tests prove 2 of 3 criteria on this commit."],
      [
        "Checks1 of 1 passed",
        "unit tests: passedContinuous integration: no check runs",
      ],
      [
        "ReviewRequest changes",
        "Built by model family anthropic, reviewed by openai. Reason: diff_truncated.",
      ],
      ["AdversaryNot run", "no adversary configured"],
      ["RiskHigh", "rule:auth, fallback"],
    ]);
    for (const mark of document.querySelectorAll("details")) {
      expect(mark).not.toHaveAttribute("open");
    }
    expect(screen.getByText("att-1")).toBeInTheDocument();
  });

  it("never reads a mark that was not recorded as a pass", async () => {
    renderDrawer(NOTHING);
    expect((await marks()).map(([summary]) => summary)).toEqual([
      "CriteriaUnknown",
      "ChecksUnknown",
      "ReviewUnknown",
      "AdversaryUnknown",
      "RiskUnknown",
    ]);
    expect(document.querySelector("details .text-success")).toBeNull();
    expect(screen.getByRole("dialog")).toHaveTextContent("No commit yet");
    expect(screen.getByRole("dialog")).toHaveTextContent("Not attested");
    expect(screen.queryByRole("link", { name: "Open the trace" })).not.toBeInTheDocument();
  });

  it("builds the timeline from the station visits", async () => {
    renderDrawer();
    const timeline = screen.getByRole("region", { name: "Timeline" });
    const visits = await within(timeline).findAllByRole("listitem");
    expect(visits[0]).toHaveTextContent(/^Fix code: pass.*took 10 min$/);
    expect(visits[1]).toHaveTextContent(/^Fix code \(visit 2\): parked.*budget spent$/);
  });

  it("says when a run recorded no station visits", async () => {
    renderDrawer(EVIDENCE, []);
    expect(
      await screen.findByText("This run recorded no station visits."),
    ).toBeInTheDocument();
  });

  it("links to the trace", async () => {
    renderDrawer();
    expect(await screen.findByRole("link", { name: "Open the trace" })).toHaveAttribute(
      "href",
      "/runs/a1",
    );
  });

  it("closes to the screen it is on", async () => {
    renderDrawer();
    await screen.findByText("Criteria");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(push).toHaveBeenCalledWith("/v2/shipped", { scroll: false });
  });

  it("offers a retry when the change cannot load", async () => {
    renderDrawer(new ApiError(404, "not found", null));
    expect(await screen.findByText("Could not load this change")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("has no serious axe violations", async () => {
    renderDrawer();
    await marks();
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
