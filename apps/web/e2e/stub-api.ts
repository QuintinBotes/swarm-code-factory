import type { Page, Route } from "@playwright/test";

/**
 * The API, answered from fixtures at the network layer. The production build calls
 * a same-origin `/api` base, so every request under it lands here and nothing
 * reaches a real API, worker or identity provider.
 */
export interface StubApi {
  /** Bodies the app sent to `POST /agent/runs`. */
  startedRuns: unknown[];
}

const PRINCIPAL = {
  user_id: "00000000-0000-4000-8000-0000000000a1",
  workspace_id: "00000000-0000-4000-8000-0000000000b1",
  role: "member",
  email: "dev@example.com",
  auth_method: "oidc",
};

const CONNECTION = {
  id: "00000000-0000-4000-8000-0000000000c1",
  provider: "github_issues",
  name: "Widgets",
  project_id: "00000000-0000-4000-8000-0000000000d1",
  external_project_key: "acme/widgets",
  external_project_id: "1",
  auth_type: "api_token",
  granted_scopes: [],
  sync_direction: "bidirectional",
  conflict_policy: "last_writer_wins",
  status_map: {},
  priority_map: {},
  field_map: {},
  status: "active",
  has_credential: true,
  has_webhook_secret: false,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const RUN_ID = "00000000-0000-4000-8000-0000000000e1";

export function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

function sse(events: { seq: number; type: string; summary: string; enforcement: string }[]) {
  return events
    .map(
      (e) =>
        `id: ${e.seq}\nevent: ${e.type}\ndata: ${JSON.stringify({
          run_id: RUN_ID,
          ts: "2026-01-01T00:00:00Z",
          payload: {},
          ...e,
        })}\n\n`,
    )
    .join("");
}

export async function stubApi(
  page: Page,
  { sso = true, signedIn = false }: { sso?: boolean; signedIn?: boolean } = {},
): Promise<StubApi> {
  const stub: StubApi = { startedRuns: [] };
  const runs: Record<string, unknown>[] = [];

  // Registered first so it matches last: anything not stubbed below is refused, not sent on.
  await page.route("**/api/**", (route) => json(route, { detail: "not stubbed" }, 404));

  await page.route("**/api/auth/me", (route) =>
    signedIn ? json(route, PRINCIPAL) : json(route, { detail: "not authenticated" }, 401),
  );
  await page.route("**/api/auth/saml/discover", (route) =>
    json(route, sso ? { sso: true, redirect: "/auth/oidc/acme/login" } : { sso: false }),
  );
  // The identity provider: the login address stands in for the provider and its
  // callback together (a route sees only the first request of a redirect chain), so
  // it starts the session and redirects to `next`, as the real callback does.
  await page.route("**/api/auth/oidc/acme/login?**", (route) => {
    signedIn = true;
    const next = new URL(route.request().url()).searchParams.get("next") ?? "/";
    return route.fulfill({
      status: 302,
      headers: { location: next, "set-cookie": "scf_session=stub; Path=/; HttpOnly" },
    });
  });

  await page.route("**/api/integrations/pm/connections", (route) => json(route, [CONNECTION]));
  await page.route("**/api/agent/runs", (route) => {
    if (route.request().method() !== "POST") return json(route, runs);
    const body = route.request().postDataJSON() as { tracker_ref?: string };
    stub.startedRuns.push(body);
    runs.unshift({
      id: RUN_ID,
      status: "pending",
      tracker_ref: body.tracker_ref ?? null,
      created_at: "2026-01-01T00:00:00Z",
      finished_at: null,
    });
    return json(route, { run_id: RUN_ID, status: "pending", workflow_run_id: null }, 202);
  });
  await page.route(`**/api/agent/runs/${RUN_ID}/events`, (route) =>
    route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: sse([
        { seq: 1, type: "thread.started", summary: "Fix the widget", enforcement: "gated" },
        { seq: 2, type: "thread.completed", summary: "Run completed", enforcement: "observed" },
      ]),
    }),
  );
  await page.route(`**/api/observability/runs/${RUN_ID}/trace`, (route) =>
    json(route, {
      run_id: RUN_ID,
      status: "pending",
      steps: [],
      total_steps: 0,
      step_counts: {},
      total_duration_ms: 0,
      has_subagents: false,
    }),
  );
  return stub;
}

export { RUN_ID };
