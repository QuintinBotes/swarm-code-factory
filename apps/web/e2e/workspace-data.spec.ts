import { readFileSync } from "node:fs";

import { expect, test, type Page } from "@playwright/test";

import { THEME_STORAGE_KEY } from "../src/lib/theme";
import { expectAccessible } from "./axe";
import { json, stubApi } from "./stub-api";

const EXPORT = '{"format":"x","workspace":{"name":"Acme Ltd"}}\n{"end":true,"rows":0,"files":0}\n';

async function open(page: Page, role: string) {
  await stubApi(page, { signedIn: true });
  await page.route("**/api/auth/me", (route) =>
    json(route, { user_id: "u1", workspace_id: "w1", role, email: "dev@example.com" }),
  );
  let retention: object = { run_log_days: null, index_days: null };
  await page.route("**/api/workspace/retention", (route) => {
    if (route.request().method() === "PUT") retention = route.request().postDataJSON() as object;
    return json(route, { ...retention, workspace_name: "Acme Ltd" });
  });
  await page.route("**/api/workspace/export", (route) =>
    route.fulfill({ contentType: "application/x-ndjson", body: EXPORT }),
  );
  await page.route("**/api/workspace/deletion", (route) =>
    (route.request().postDataJSON() as { confirm_name: string }).confirm_name === "Acme Ltd"
      ? json(route, { workspace_id: "w1", status: "queued" }, 202)
      : json(route, { detail: "confirm_name is not the workspace's name" }, 422),
  );
  await page.goto("/settings/workspace");
}

for (const theme of ["light", "dark"] as const) {
  test(`an admin exports, sets retention and deletes with the keyboard (${theme})`, async ({
    page,
  }) => {
    await page.addInitScript(
      ([key, value]) => window.localStorage.setItem(key, value),
      [THEME_STORAGE_KEY, theme],
    );
    await open(page, "admin");

    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export workspace" }).focus();
    await page.keyboard.press("Enter");
    const file = await download;
    expect(file.suggestedFilename()).toBe("workspace-export.ndjson");
    expect(readFileSync(await file.path(), "utf8")).toBe(EXPORT);
    await expect(page.getByText(/export finished/i)).toBeVisible();

    await page.keyboard.press("Tab");
    await page.keyboard.type("90");
    await page.keyboard.press("Enter");
    await expect(page.getByText("Now: deleted 90 days after a run finished.")).toBeVisible();

    await page.keyboard.press("Tab");
    await page.keyboard.press("Tab");
    await page.keyboard.type("acme ltd");
    await page.keyboard.press("Enter");
    await expect(page.getByText("That is not this workspace's exact name.")).toBeVisible();
    await expectAccessible(page);
    await page.getByLabel("Type Acme Ltd to delete it").fill("Acme Ltd");
    await page.keyboard.press("Enter");
    await expect(page.getByText(/the deletion was requested/i)).toBeFocused();
    await expectAccessible(page);
  });
}

test("a member sees that an admin does this", async ({ page }) => {
  await open(page, "member");
  await expect(page.getByText("An admin does this")).toBeVisible();
  await expect(page.getByRole("button", { name: /export|save|delete/i })).toHaveCount(0);
  await expectAccessible(page);
});
