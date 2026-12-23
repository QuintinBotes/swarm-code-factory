import { expect, test, type Page } from "@playwright/test";

import { expectAccessible } from "./axe";
import { json, stubApi } from "./stub-api";

const TASK = {
  title: "改进搜索",
  priority: "high",
  assignee_id: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};
const TASKS = ["backlog", "ready", "ready_for_agent", "in_progress", "in_review", "done"].map(
  (status, index) => ({ ...TASK, id: `t${index}`, key: `SCF-${index}`, status }),
);

const SCREENS = [
  "/", "/board", "/depth", "/runs", "/inbox", "/approvals", "/specs", "/specs/new", "/sprints",
  "/workflow", "/observability", "/incidents", "/leaderboard", "/audit", "/world", "/chat",
  "/knowledge", "/knowledge/jobs", "/deployments", "/marketplace", "/walkthrough", "/help",
  "/settings/models", "/settings/rbac", "/settings/sso", "/settings/integrations",
  "/settings/repositories", "/settings/databases", "/settings/failed-tasks",
  "/settings/workspace", "/v2/inbox", "/v2/factory", "/v2/requests", "/v2/shipped",
  "/v2/controls",
];

async function open(page: Page, screen: string) {
  await stubApi(page, { signedIn: true });
  await page.route("**/api/tasks?**", (route) => json(route, TASKS));
  await page.route("**/api/tasks", (route) => json(route, TASKS));
  // The shared stub's connection has a state that this screen doesn't know.
  await page.route("**/api/integrations/pm/connections", (route) => json(route, []));
  await page.goto(screen);
  await expect(page.locator("main")).toContainText(/\p{Script=Han}/u);
  await expect(page.locator("[aria-busy=true], [role=status] .sr-only")).toHaveCount(0);
}

/** Chinese text that its own box or the page's edge cuts off. */
const cutOff = (page: Page) =>
  page.evaluate(() => {
    const cut: string[] = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const element = node.parentElement!;
      const text = node.textContent!.trim();
      if (!/\p{Script=Han}/u.test(text) || element.closest(".sr-only, option, script")) continue;
      if (!element.checkVisibility()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const words = range.getBoundingClientRect();
      for (let box: Element | null = element; box; box = box.parentElement) {
        const { overflowX, overflowY } = getComputedStyle(box);
        const edge = box.getBoundingClientRect();
        // A box that scrolls shows the rest; one that hides doesn't.
        const hidesX = overflowX === "hidden" || overflowX === "clip" || box === document.body;
        const hidesY = overflowY === "hidden" || overflowY === "clip";
        if (/auto|scroll/.test(overflowX + overflowY)) break;
        if (
          (hidesX && (words.right > edge.right + 1 || words.left < edge.left - 1)) ||
          (hidesY && words.bottom > edge.bottom + 1)
        ) {
          cut.push(text);
          break;
        }
      }
    }
    return cut;
  });

test.describe("in a Chinese browser", () => {
  test.use({ locale: "zh-CN" });

  for (const screen of SCREENS) {
    test(`${screen} is in Chinese and shows its text in full`, async ({ page }) => {
      await open(page, screen);
      await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN");
      expect(await cutOff(page)).toEqual([]);
      await page.setViewportSize({ width: 390, height: 844 });
      expect(await cutOff(page)).toEqual([]);
    });
  }

  test("the switch that lets SCF accept suggestions is in Chinese", async ({ page }) => {
    const items = (body: unknown[]) => ({ items: body, total: body.length });
    const kind = { kind: "link", n: 80, agreed: 79, bound: 0.951, meets_bar: true };
    const world: Record<string, unknown> = {
      "ontology/classes": items([]),
      "ontology/relations": items([]),
      "ontology/check": items([]),
      "links": items([]),
      "settings/upkeep": { calls_per_day: 50 },
      "agreement": items([{ ...kind, rejects: 4, rejects_agreed: 3 }]),
      "settings/auto-accept": items([
        { ...kind, enabled: true, reversed: 1, stopped_at: null, stopped_why: null },
      ]),
    };
    await stubApi(page, { signedIn: true });
    await page.route("**/api/auth/me", (route) =>
      json(route, { user_id: "u1", workspace_id: "w1", role: "admin", auth_method: "oidc" }),
    );
    for (const [path, body] of Object.entries(world)) {
      await page.route(`**/api/world/${path}`, (route) => json(route, body));
    }
    await page.route("**/api/world/proposals?**", (route) =>
      json(
        route,
        items(
          route.request().url().includes("automatic=true")
            ? [{
                id: "p1", kind: "link", status: "accepted", automatic: true, fact_id: null,
                payload: { phrase: "坐落于", target_key: "located_in" },
                decided_at: "2026-01-03T00:00:00Z", reversed_at: "2026-01-04T00:00:00Z",
              }]
            : [],
        ),
      ),
    );
    await page.goto("/world?tab=links");
    await expect(page.getByRole("checkbox", { name: "SCF 自行接受简单的关联" })).toBeChecked();
    await expect(page.getByText("过去 7 天内有 1 项被收回；收回第二项时即停止。")).toBeVisible();
    await expect(page.getByText("80 项中的 79 项")).toBeVisible();
    await expect(page.getByRole("heading", { name: "由 SCF 自行接受" })).toBeVisible();
    await expect(page.getByText(/已收回/)).toBeVisible();
    await expectAccessible(page);
    expect(await cutOff(page)).toEqual([]);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await cutOff(page)).toEqual([]);
  });

  test("the choice of English is remembered", async ({ page }) => {
    await open(page, "/runs");
    await expectAccessible(page);
    await page.getByRole("combobox", { name: "语言" }).selectOption("English");
    await expect(page.getByRole("heading", { name: "Runs", exact: true })).toBeVisible();
    await page.reload();
    await expect(page.getByRole("heading", { name: "Runs", exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
  });
});

test("an English browser starts in English, and can choose Chinese", async ({ page }) => {
  await stubApi(page, { signedIn: true });
  await page.goto("/runs");
  await page.getByRole("combobox", { name: "Language" }).selectOption("简体中文");
  await expect(page.getByRole("heading", { name: "运行", exact: true })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN");
});
