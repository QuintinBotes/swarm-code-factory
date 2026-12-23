import { expect, test } from "@playwright/test";

import { THEME_STORAGE_KEY } from "../src/lib/theme";
import { expectAccessible } from "./axe";
import { json, stubApi } from "./stub-api";

const NOW = "2026-01-01T00:00:00Z";
const CONVERSATION = { id: "c1", title: "Apollo", created_at: NOW, last_asked_at: NOW };
const MESSAGE = { sources: [], at: null, as_of: null, set_at: null, set_as_of: null, error: "The model hung up.", retry_of: null, cost_usd: "0" };
const ANSWERS: Record<string, unknown> = {
  "auth/me": { user_id: "u1", workspace_id: "w1", role: "admin", email: "dev@example.com" },
  "world/settings/chat": { questions_per_day: 200 },
  "world/conversations": { items: [CONVERSATION], total: 1 },
  "world/conversations/c1": {
    ...CONVERSATION,
    messages: [
      { ...MESSAGE, id: "q1", role: "user", text: "Who leads Apollo?", status: "done", created_at: NOW },
      {
        ...MESSAGE,
        id: "a1",
        role: "assistant",
        text: "Ana leads it [1].",
        status: "stopped",
        created_at: NOW,
        sources: [
          {
            number: 1,
            kind: "fact",
            id: "f1",
            source: "notes/apollo.md",
            text: "Apollo is led by Ana",
            quote: "Ana leads Apollo",
            labels: ["disputed: 2 values"],
            subject_id: "e1",
            valid_from: "2025-03",
          },
        ],
      },
    ],
  },
};

for (const theme of ["light", "dark"] as const) {
  test(`the chat screen has no serious accessibility violation in the ${theme} theme`, async ({
    page,
  }) => {
    await page.addInitScript(
      ([key, value]) => window.localStorage.setItem(key, value),
      [THEME_STORAGE_KEY, theme],
    );
    await stubApi(page, { signedIn: true });
    for (const [path, answer] of Object.entries(ANSWERS)) {
      await page.route(
        (url) => url.pathname === `/api/${path}`,
        (route) => json(route, answer),
      );
    }
    await page.goto("/chat?c=c1");
    await page.getByRole("button", { name: "Source 1" }).click();
    await expect(page.getByText("Ana leads Apollo", { exact: true })).toBeVisible();
    await expectAccessible(page);
  });
}
