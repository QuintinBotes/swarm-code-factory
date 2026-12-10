import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

import { expect, test, type Page } from "@playwright/test";
import type axe from "axe-core";

import { THEME_STORAGE_KEY } from "../src/lib/theme";
import { json, stubApi } from "./stub-api";

const AXE = readFileSync(createRequire(import.meta.url).resolve("axe-core/axe.min.js"), "utf8");

/** Fails on a serious or critical axe violation, contrast included. */
async function expectAccessible(page: Page) {
  // Settled first: text caught fading in has too little contrast.
  await page.evaluate(() =>
    Promise.allSettled(document.getAnimations().map((animation) => animation.finished)),
  );
  await page.evaluate(AXE);
  const violations = await page.evaluate(async () => {
    const { run } = (window as unknown as { axe: typeof axe }).axe;
    return (await run()).violations
      .filter(({ impact }) => impact === "serious" || impact === "critical")
      .map(({ id, nodes }) => ({ id, html: nodes.map((node) => node.html) }));
  });
  expect(violations).toEqual([]);
}

const SINCE = "2026-01-01T00:00:00Z";
const INBOX = [
  ["approval:g1", "approval", "Merge the login form"],
  ["approval:g2", "approval", "Plan the search page"],
  ["run:r1:1", "run_parked", "Health check"],
].map(([id, kind, title]) => ({
  id,
  kind,
  title,
  reason: "waiting",
  urgency: "blocking",
  waiting_since: SINCE,
  link: "/runs",
  state: "open",
}));

const RUNS = [
  { id: "r1", station: "build", status: "running" },
  { id: "r2", station: "spec", status: "running", waiting_on_person: true },
  { id: "r3", station: "verify", status: "failed", repository: null },
  { id: "r4", station: "triage", status: "cancelled" },
].map((run) => ({
  task_id: run.id,
  title: `Run ${run.id}`,
  repository: "acme/widgets",
  state: "executing",
  station_since: SINCE,
  waiting_on_person: false,
  started_at: SINCE,
  updated_at: SINCE,
  attempts: 2,
  cost_usd: 1.5,
  unpriced_calls: 0,
  ...run,
}));

async function stubFactory(page: Page) {
  await page.route("**/api/workflow/runs?**", (route) =>
    json(route, {
      items: RUNS.filter(
        ({ status }) => (status === "running") === route.request().url().includes("active=true"),
      ),
      next_cursor: null,
    }),
  );
  await page.route("**/api/workflow/runs/*/evidence", (route) =>
    json(route, {
      workflow_run_id: "r1",
      title: "Run r1",
      agent_run_id: "a1",
      head_commit: "0123456789abcdef",
      criteria: { verdict: "proven", proven: 2, total: 2 },
      checks: {
        verdict: "failed",
        passed: 0,
        total: 1,
        checks: [{ name: "unit tests", passed: false }],
        ci: "pending",
      },
      review: {
        verdict: "approve",
        reason: null,
        builder_family: "anthropic",
        reviewer_family: "openai",
      },
      red_team: { verdict: "not_run", reason: "no adversary configured" },
      risk: { risk_class: "low", reasons: ["default"] },
      attestation_id: null,
    }),
  );
  await page.route("**/api/workflow/runs/*/stations", (route) =>
    json(route, [
      {
        id: "v1",
        state: "triage",
        visit: 1,
        status: "failed",
        outcome: null,
        error_message: "timed out",
        started_at: SINCE,
        finished_at: "2026-01-01T00:10:00Z",
      },
    ]),
  );
}

async function openInbox(page: Page) {
  await stubApi(page, { signedIn: true });
  await stubFactory(page);
  const decisions: unknown[] = [];
  await page.route("**/api/inbox?**", (route) =>
    json(route, { items: INBOX, next_cursor: null }),
  );
  await page.route("**/api/inbox/count", (route) => json(route, { count: INBOX.length }));
  await page.route("**/api/factory/status", (route) =>
    json(route, { paused: false, kill_switch: false, autonomy_disabled: false, pauses: [] }),
  );
  await page.route("**/api/approvals/*/context", (route) =>
    json(route, {
      approval_id: "g1",
      gate_type: "pr",
      goal: "Ship the login form",
      requirements: [{ section: "Asked for", text: "A form", id: "R-1" }],
      diff: {
        files: [{ path: "a.ts", additions: 2, deletions: 1, status: "modified" }],
        files_changed: 1,
        additions: 2,
        deletions: 1,
      },
      verification: { tests: { status: "passed" }, lint: { status: "failed" } },
      traceability: [
        { requirement: "A form", covered: true },
        { requirement: "An error", covered: false },
      ],
      knowledge_refs: [{ title: "Forms", path: "docs/forms.md", score: 0.8 }],
      confidence: { score: 0.6, rationale: "Small change" },
      risk_flags: [
        { severity: "critical", message: "Touches sign-in", category: "auth" },
        { severity: "warning", message: "No tests", category: "tests" },
      ],
      run_trace_ref: { workflow_run_id: "w1" },
      available_actions: ["approve", "request_changes", "reject", "escalate"],
    }),
  );
  await page.route("**/api/approvals/*/decision", (route) => {
    decisions.push(route.request().postDataJSON());
    return json(route, {});
  });
  await page.goto("/v2");
  await expect(page).toHaveURL(/\/v2\/inbox$/);
  await expect(page.getByTestId("review-panel")).toBeVisible();
  return decisions;
}

for (const theme of ["light", "dark"] as const) {
  const useTheme = (page: Page) =>
    page.addInitScript(
      ([key, value]) => window.localStorage.setItem(key, value),
      [THEME_STORAGE_KEY, theme],
    );

  test(`the factory has no serious accessibility violation in the ${theme} theme`, async ({
    page,
  }) => {
    await useTheme(page);
    await stubApi(page, { signedIn: true });
    await stubFactory(page);
    await page.goto("/v2/factory");
    await expect(page.getByRole("link", { name: "Run r3" })).toBeVisible();
    await expectAccessible(page);

    await page.getByRole("link", { name: "Run r1" }).click();
    const drawer = page.getByRole("dialog");
    await expect(drawer.getByText("timed out")).toBeVisible();
    for (const mark of await drawer.locator("summary").all()) await mark.click();
    await expect(drawer.getByText("unit tests: failed")).toBeVisible();
    await expectAccessible(page);

    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL(/\/v2\/factory$/);
  });

  test(`the inbox has no serious accessibility violation in the ${theme} theme`, async ({
    page,
  }) => {
    await useTheme(page);
    await openInbox(page);
    await expect(page.locator("html")).toHaveClass(theme === "dark" ? /dark/ : /^((?!dark).)*$/);
    await expectAccessible(page);

    await page.keyboard.press("x"); // the reason composer
    await expect(page.getByTestId("reason-composer")).toBeVisible();
    await expectAccessible(page);

    await page.keyboard.press("Escape");
    await page.keyboard.press("a"); // the Undo
    await expect(page.getByRole("button", { name: "Undo" })).toBeVisible();
    await page.getByRole("button", { name: "Snooze" }).click();
    await page.getByText("1 snoozed").click();
    await expectAccessible(page);

    await page.goto("/v2/shipped");
    await expect(page.getByText("This screen is not built yet")).toBeVisible();
    await expectAccessible(page);
  });
}

test("decides from the keyboard, with ten seconds to take it back", async ({ page }) => {
  await page.clock.install();
  const decisions = await openInbox(page);
  await page.getByRole("link", { name: "Show the change" }).click();
  await expect(page.getByRole("dialog").getByText("2 of 2 proven")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toBeHidden();

  await page.keyboard.press("j");
  await expect(page.getByRole("button", { name: /plan the search page/i })).toBeFocused();
  await page.keyboard.press("k");

  await page.keyboard.press("a");
  await page.getByRole("button", { name: "Undo" }).click();
  await page.clock.runFor(11_000);
  expect(decisions).toEqual([]);

  await page.keyboard.press("a");
  await page.keyboard.press("2"); // sent from another destination all the same
  await expect(page).toHaveURL(/\/v2\/factory$/);
  await page.clock.runFor(11_000);
  await expect.poll(() => decisions).toEqual([{ decision: "approve", note: null }]);
});
