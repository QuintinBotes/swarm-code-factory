import { expect, test, type Page } from "@playwright/test";

import { THEME_STORAGE_KEY } from "../src/lib/theme";
import { expectAccessible } from "./axe";
import { json, stubApi } from "./stub-api";

const SINCE = "2026-01-01T00:00:00Z";
const metric = (value: number | null) => ({
  value,
  sample_size: 8,
  available: value !== null,
  unpriced_cost_events: 1,
  provisional: true,
});

const ANSWERS: Record<string, unknown> = {
  "auth/me": { user_id: "u1", workspace_id: "w1", role: "admin", email: "dev@example.com" },
  "factory/status": { paused: false, kill_switch: false, autonomy_disabled: false, pauses: [] },
  "observability/analytics/factory": {
    autonomous_merge_rate: metric(0.75),
    cost_per_merged_change: metric(1.5),
    revert_rate: metric(null),
    human_intervention_rate: metric(0.25),
    cycle_time: metric(7200),
  },
  changes: {
    landed: 4,
    items: ["worked", "failed", "pending", "unmeasured"].map((verdict, index) => ({
      id: verdict,
      agent_run_id: "a1",
      repository: "acme/widgets",
      pr_number: index + 1,
      outcome: "landed",
      outcome_at: SINCE,
      reverted: verdict === "failed",
      reverted_by_pr_number: 9,
      incidents: verdict === "failed" ? [{ id: "i1", title: "Checkout is down" }] : [],
      verdict,
    })),
  },
  incidents: ["critical", "high", "medium", "low"].map((severity) => ({
    id: severity,
    key: `INC-${severity}`,
    title: "Checkout is down",
    severity,
    lifecycle_state: "monitoring",
    created_at: SINCE,
  })),
  "spec/specs": ["draft", "approved", "closed"].map((status) => ({
    id: status,
    name: `A ${status} request`,
    status,
  })),
  "spec/draft": {
    goal: "search",
    model: "m",
    spec_md: "# Order search",
    manifest: { id: "d", name: "Order search" },
  },
  "integration/repositories": [
    { id: "r1", path: "acme/widgets", is_active: true },
    { id: "r2", path: "acme/api", is_active: true },
  ],
  "repositories/r1/autonomy": {
    level: "exception_only",
    proposed_level: "dark",
    conditions: [
      { name: "Revert rate", value: "2% of 5%", met: true },
      { name: "Pages per week", value: null, met: false },
    ],
    always_ask: ["Changes to sign-in"],
  },
  "observability/analytics/budgets": [
    {
      budget_id: "b1",
      spend_usd: "120",
      spend_in_budget_currency: "120",
      amount: "100",
      currency: "USD",
      pct_used: 1.2,
      over_budget: true,
    },
  ],
};

async function open(page: Page, screen: string) {
  await stubApi(page, { signedIn: true });
  for (const [path, answer] of Object.entries(ANSWERS)) {
    await page.route(
      (url) => url.pathname === `/api/${path}`,
      (route) => json(route, answer),
    );
  }
  await page.goto(`/v2/${screen}`);
}

for (const theme of ["light", "dark"] as const) {
  test.describe(`the ${theme} theme has no serious accessibility violation`, () => {
    test.beforeEach(({ page }) =>
      page.addInitScript(
        ([key, value]) => window.localStorage.setItem(key, value),
        [THEME_STORAGE_KEY, theme],
      ),
    );

    test("on Shipped", async ({ page }) => {
      await open(page, "shipped");
      await expect(page.getByText("75.0%")).toBeVisible();
      await expect(page.getByText("Reverted by #9")).toBeVisible();
      await expect(page.getByText("INC-low")).toBeVisible();
      await expectAccessible(page);
    });

    test("on Requests", async ({ page }) => {
      await open(page, "requests");
      await expect(page.getByRole("link", { name: "A draft request" })).toBeVisible();
      await page.getByLabel("One-line goal").fill("search");
      await page.getByRole("button", { name: "Draft with AI" }).click();
      await expect(page.getByRole("button", { name: "Add Order search" })).toBeVisible();
      await expectAccessible(page);
    });

    test("on Controls", async ({ page }) => {
      await open(page, "controls");
      await expect(page.getByRole("button", { name: "Confirm dark" })).toBeEnabled();
      await expect(
        page.getByRole("region", { name: "acme/api" }).getByText("Not available"),
      ).toBeVisible();
      await expect(page.getByText("Over budget")).toBeVisible();
      await expectAccessible(page);
    });
  });
}
