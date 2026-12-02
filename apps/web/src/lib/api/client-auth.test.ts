import { beforeEach, describe, expect, it, vi } from "vitest";

import { ScfApiClient, SIGNED_OUT_EVENT } from "./client";

/** A `fetch` stub typed as `fetch`, so `mock.calls` keeps its real shape. */
function stub(status = 200) {
  return vi.fn<typeof fetch>(() =>
    Promise.resolve(
      new Response("{}", { status, headers: { "content-type": "application/json" } }),
    ),
  );
}

function authHeader(fetchImpl: ReturnType<typeof stub>): string | undefined {
  const headers = fetchImpl.mock.calls[0]?.[1]?.headers;
  return (headers as Record<string, string> | undefined)?.Authorization;
}

describe("ScfApiClient credentials in the browser", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  it("sends no Authorization header: the session cookie is the credential", async () => {
    const fetchImpl = stub();
    await new ScfApiClient({ fetch: fetchImpl }).me();

    expect(authHeader(fetchImpl)).toBeUndefined();
  });

  it("ignores a key an earlier version left in browser storage", async () => {
    // Browsers that used the pasted-key sign-in still hold it; it must not be sent.
    window.sessionStorage.setItem("forge.api.token", "forge_system_old");
    window.localStorage.setItem("forge.api.token", "forge_system_old");
    const fetchImpl = stub();
    const client = new ScfApiClient({ fetch: fetchImpl });

    await client.health();

    expect(authHeader(fetchImpl)).toBeUndefined();
    // The board WebSocket reads this for its `?token=`; none means none is added.
    expect(client.token).toBeUndefined();
  });

  it("still sends a token pinned at construction (tests, server-side callers)", async () => {
    const fetchImpl = stub();
    await new ScfApiClient({ fetch: fetchImpl, token: "forge_system_pinned" }).health();

    expect(authHeader(fetchImpl)).toBe("Bearer forge_system_pinned");
  });

  it("announces the end of the session when a request is answered 401", async () => {
    const listener = vi.fn();
    window.addEventListener(SIGNED_OUT_EVENT, listener);

    await expect(new ScfApiClient({ fetch: stub(401) }).health()).rejects.toThrow();
    await expect(new ScfApiClient({ fetch: stub(403) }).health()).rejects.toThrow();

    expect(listener).toHaveBeenCalledTimes(1);
    window.removeEventListener(SIGNED_OUT_EVENT, listener);
  });

  it("builds the login address under the API base with the path to return to", () => {
    const client = new ScfApiClient({ baseUrl: "http://scf.test/api", fetch: stub() });

    expect(client.signInUrl("/auth/oidc/acme/login", "/board?view=mine")).toBe(
      "http://scf.test/api/auth/oidc/acme/login?next=%2Fboard%3Fview%3Dmine",
    );
  });
});

describe("no module keeps a forge credential in browser storage", () => {
  it("names the old storage key nowhere in the app's source", () => {
    const sources = import.meta.glob(["/src/**/*.{ts,tsx}", "!/src/**/*.test.{ts,tsx}"], {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;

    expect(Object.keys(sources).length).toBeGreaterThan(50);
    const offenders = Object.entries(sources)
      .filter(([, text]) => text.includes("forge.api.token") || text.includes("NEXT_PUBLIC_API_TOKEN"))
      .map(([file]) => file);
    expect(offenders).toEqual([]);
  });
});
