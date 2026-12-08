import { defineConfig, devices } from "@playwright/test";

// Not 3000: the API client treats loopback:3000 as `next dev` and calls :8000 instead
// of the same-origin `/api` the stubs answer.
const PORT = 3100;

/**
 * Browser end-to-end suite: the production build (`next build`, run by the
 * `test:e2e` script) served by `next start`, with the API stubbed at the network
 * layer in each test (`e2e/stub-api.ts`). No API, worker or identity provider runs.
 */
export default defineConfig({
  testDir: "./e2e",
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  reporter: "list",
  use: {
    baseURL: `http://localhost:${PORT}`,
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `pnpm exec next start --port ${PORT}`,
    url: `http://localhost:${PORT}`,
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
