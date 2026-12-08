import { expect, test, type Page } from "@playwright/test";

import { RUN_ID, stubApi } from "./stub-api";

/** Console errors and uncaught exceptions: a CSP refusal shows up as one of these. */
function collectScriptFailures(page: Page): string[] {
  const failures: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && /content security policy/i.test(message.text())) {
      failures.push(message.text());
    }
  });
  page.on("pageerror", (error) => failures.push(error.message));
  return failures;
}

test("the page's scripts run under the served content security policy", async ({ page }) => {
  await stubApi(page, { sso: false });
  const failures = collectScriptFailures(page);

  const response = await page.goto("/runs");
  expect(response?.headers()["content-security-policy"]).toContain("'nonce-");

  // The session gate renders nothing until hydrated code has asked /auth/me, and only
  // a hydrated form turns this submit into a discovery call instead of a page load.
  await expect(page.getByTestId("sign-in-screen")).toBeVisible();
  await page.getByLabel("Work email").fill("dev@example.com");
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByTestId("sign-in-no-provider")).toBeVisible();

  expect(failures).toEqual([]);
});

test("signs in through the identity provider, starts a run from an issue and lists it", async ({
  page,
}) => {
  const api = await stubApi(page);
  const failures = collectScriptFailures(page);

  await page.goto("/runs");
  await expect(page.getByTestId("sign-in-screen")).toBeVisible();

  await page.getByLabel("Work email").fill("dev@example.com");
  await page.getByRole("button", { name: "Continue" }).click();

  // Back from the provider on the page that was asked for, signed in.
  await expect(page).toHaveURL(/^http:\/\/localhost:\d+\/runs$/);
  await expect(page.getByTestId("session-menu")).toContainText("dev@example.com");
  await expect(page.getByTestId("runs-empty")).toBeVisible();

  await page.getByRole("button", { name: "Start run" }).first().click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Tracker")).toHaveValue(/.+/);
  await dialog.getByLabel("Issue", { exact: true }).fill("acme/widgets#42");
  await dialog.getByRole("button", { name: "Start run" }).click();

  await expect(page).toHaveURL(new RegExp(`^http://localhost:\\d+/runs/${RUN_ID}$`));
  expect(api.startedRuns).toEqual([{ tracker_ref: "github_issues:acme/widgets#42" }]);
  await expect(page.getByRole("region", { name: "Run events" })).toContainText("Fix the widget");

  await page.goto("/runs");
  await expect(
    page.getByRole("link", { name: "github_issues:acme/widgets#42" }),
  ).toHaveAttribute("href", `/runs/${RUN_ID}`);

  expect(failures).toEqual([]);
});
