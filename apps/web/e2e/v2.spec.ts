import { expect, test, type Page } from "@playwright/test";

import { THEME_STORAGE_KEY } from "../src/lib/theme";
import { expectAccessible } from "./axe";
import { json, stubApi } from "./stub-api";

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

async function openInbox(page: Page) {
  await stubApi(page, { signedIn: true });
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
  test(`the inbox has no serious accessibility violation in the ${theme} theme`, async ({
    page,
  }) => {
    await page.addInitScript(
      ([key, value]) => window.localStorage.setItem(key, value),
      [THEME_STORAGE_KEY, theme],
    );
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

    await page.goto("/v2/factory");
    await expect(page.getByText("This screen is not built yet")).toBeVisible();
    await expectAccessible(page);
  });
}

test("decides from the keyboard, with ten seconds to take it back", async ({ page }) => {
  await page.clock.install();
  const decisions = await openInbox(page);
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
