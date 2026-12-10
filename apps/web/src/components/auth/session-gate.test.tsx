import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SessionGate, SessionMenu } from "./session-gate";
import { CALLBACK_ERROR_MESSAGES } from "./sign-in-screen";
import { ScfApiClient } from "@/lib/api/client";

type Route = { status: number; body?: unknown };

/** A client whose transport answers by path, so no test touches the network. */
function stubClient(routes: Record<string, Route>) {
  const fetchImpl = vi.fn<typeof fetch>((input) => {
    const path = new URL(String(input)).pathname;
    const route = routes[path] ?? { status: 404 };
    return Promise.resolve(
      new Response(route.body === undefined ? null : JSON.stringify(route.body), {
        status: route.status,
        headers: { "content-type": "application/json" },
      }),
    );
  });
  return { client: new ScfApiClient({ baseUrl: "http://scf.test/api", fetch: fetchImpl }), fetchImpl };
}

const SIGNED_IN: Record<string, Route> = {
  "/api/auth/me": { status: 200, body: { email: "ada@example.com", role: "admin" } },
  "/api/auth/logout": { status: 204 },
};
const SIGNED_OUT: Record<string, Route> = {
  "/api/auth/me": { status: 401, body: { detail: "not signed in" } },
};

function wrap(ui: ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

function headersOf(call: Parameters<typeof fetch>) {
  return (call[1]?.headers ?? {}) as Record<string, string>;
}

let setItem: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  window.history.replaceState(null, "", "/board?view=mine");
  setItem = vi.spyOn(Storage.prototype, "setItem");
});

afterEach(() => {
  // Criterion 3: no flow in this file may write an API credential to browser storage.
  for (const [key] of setItem.mock.calls) {
    expect(key).not.toBe("forge.api.token");
  }
  setItem.mockRestore();
});

describe("SessionGate", () => {
  it("shows the sign-in screen, with no API-key input, to a visitor without a session", async () => {
    const { client } = stubClient(SIGNED_OUT);
    wrap(
      <SessionGate client={client}>
        <p>board contents</p>
      </SessionGate>,
    );

    expect(await screen.findByTestId("sign-in-screen")).toBeInTheDocument();
    expect(screen.queryByText("board contents")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Work email")).toBeInTheDocument();
    expect(screen.queryByLabelText(/api key/i)).not.toBeInTheDocument();
    expect(document.querySelector('input[type="password"]')).toBeNull();
  });

  it("calls discovery and sends the browser to the login address with the current path as next", async () => {
    const user = userEvent.setup();
    const { client, fetchImpl } = stubClient({
      ...SIGNED_OUT,
      "/api/auth/saml/discover": {
        status: 200,
        body: { sso: true, redirect: "/auth/oidc/acme/login" },
      },
    });
    const navigate = vi.fn();
    wrap(
      <SessionGate client={client} navigate={navigate}>
        <p>board contents</p>
      </SessionGate>,
    );

    await user.type(await screen.findByLabelText("Work email"), "ada@acme.com");
    await user.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    const target = new URL(navigate.mock.calls[0]![0] as string);
    expect(`${target.origin}${target.pathname}`).toBe("http://scf.test/api/auth/oidc/acme/login");
    expect(target.searchParams.get("next")).toBe("/board?view=mine");
    const discover = fetchImpl.mock.calls.find(([url]) => String(url).endsWith("/discover"));
    expect(JSON.parse(String(discover?.[1]?.body))).toEqual({ email: "ada@acme.com" });
  });

  it("says when no identity provider exists, and which command prints an administrator's link", async () => {
    const user = userEvent.setup();
    const { client } = stubClient({
      ...SIGNED_OUT,
      "/api/auth/saml/discover": { status: 200, body: { sso: false } },
    });
    const navigate = vi.fn();
    wrap(
      <SessionGate client={client} navigate={navigate}>
        <p>board contents</p>
      </SessionGate>,
    );

    await user.type(await screen.findByLabelText("Work email"), "ada@nowhere.com");
    await user.click(screen.getByRole("button", { name: "Continue" }));

    const message = await screen.findByTestId("sign-in-no-provider");
    expect(message).toHaveTextContent(/No identity provider/);
    expect(message).toHaveTextContent(
      "scf-cli admin sign-in-link --workspace <workspace> --email <administrator's email>",
    );
    // The command's arguments are placeholders: nothing of the server or the address typed.
    expect(message).not.toHaveTextContent(/scf\.test|nowhere\.com/);
    expect(screen.queryByTestId("sign-in-error")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/api key/i)).not.toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each(Object.entries(CALLBACK_ERROR_MESSAGES))(
    "explains the callback error code %s",
    async (code, message) => {
      window.history.replaceState(null, "", `/board?view=mine&error=${code}`);
      const { client } = stubClient(SIGNED_OUT);
      wrap(
        <SessionGate client={client}>
          <p>board contents</p>
        </SessionGate>,
      );

      expect(await screen.findByTestId("sign-in-error")).toHaveTextContent(message);
    },
  );

  it("covers exactly the codes the API's callback sends", () => {
    expect(Object.keys(CALLBACK_ERROR_MESSAGES).sort()).toEqual([
      "expired",
      "idp_error",
      "invalid_response",
      "not_allowed",
      "unavailable",
    ]);
  });

  it("does not carry an old callback error into the next sign-in's return path", async () => {
    window.history.replaceState(null, "", "/board?view=mine&error=expired");
    const user = userEvent.setup();
    const { client } = stubClient({
      ...SIGNED_OUT,
      "/api/auth/saml/discover": {
        status: 200,
        body: { sso: true, redirect: "/auth/oidc/acme/login" },
      },
    });
    const navigate = vi.fn();
    wrap(
      <SessionGate client={client} navigate={navigate}>
        <p>board contents</p>
      </SessionGate>,
    );

    await user.type(await screen.findByLabelText("Work email"), "ada@acme.com");
    await user.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    const target = new URL(navigate.mock.calls[0]![0] as string);
    expect(target.searchParams.get("next")).toBe("/board?view=mine");
  });

  it("shows a general message for a callback error code it does not know", async () => {
    window.history.replaceState(null, "", "/board?error=access_denied");
    const { client } = stubClient(SIGNED_OUT);
    wrap(
      <SessionGate client={client}>
        <p>board contents</p>
      </SessionGate>,
    );

    expect(await screen.findByTestId("sign-in-error")).toHaveTextContent(
      /Sign-in did not complete/,
    );
    expect(screen.queryByTestId("sign-in-no-provider")).not.toBeInTheDocument();
  });

  it("renders the app from the session cookie alone, with no Authorization header", async () => {
    // Also the sign-in link's case: its redemption sets the same cookie.
    const { client, fetchImpl } = stubClient(SIGNED_IN);
    wrap(
      <SessionGate client={client}>
        <p>board contents</p>
      </SessionGate>,
    );

    expect(await screen.findByText("board contents")).toBeInTheDocument();
    for (const call of fetchImpl.mock.calls) {
      expect(headersOf(call).Authorization).toBeUndefined();
      expect(String(call[0])).not.toContain("token=");
    }
  });

  it("returns to the sign-in screen when any request is answered 401", async () => {
    const { client } = stubClient({ ...SIGNED_IN, "/api/board/tasks": { status: 401 } });
    wrap(
      <SessionGate client={client}>
        <p>board contents</p>
      </SessionGate>,
    );
    expect(await screen.findByText("board contents")).toBeInTheDocument();

    await act(async () => {
      await client.listTasks().catch(() => undefined);
    });

    expect(await screen.findByTestId("sign-in-screen")).toBeInTheDocument();
    expect(screen.queryByText("board contents")).not.toBeInTheDocument();
  });

  it("names the API address when the API cannot be reached", async () => {
    const client = new ScfApiClient({
      baseUrl: "http://scf.test/api",
      fetch: () => Promise.reject(new TypeError("fetch failed")),
    });
    wrap(
      <SessionGate client={client}>
        <p>board contents</p>
      </SessionGate>,
    );

    expect(await screen.findByTestId("session-unreachable")).toHaveTextContent(
      "http://scf.test/api",
    );
  });
});

describe("SessionMenu", () => {
  it("shows the signed-in identity and signs out through POST /auth/logout", async () => {
    const user = userEvent.setup();
    const { client, fetchImpl } = stubClient(SIGNED_IN);
    wrap(
      <>
        <SessionMenu client={client} />
        <SessionGate client={client}>
          <p>board contents</p>
        </SessionGate>
      </>,
    );

    expect(await screen.findByTestId("session-menu")).toHaveTextContent("ada@example.com");
    await user.click(screen.getByRole("button", { name: "Sign out" }));

    expect(await screen.findByTestId("sign-in-screen")).toBeInTheDocument();
    expect(screen.queryByTestId("session-menu")).not.toBeInTheDocument();
    const logout = fetchImpl.mock.calls.find(([url]) => String(url).endsWith("/auth/logout"));
    expect(logout?.[1]?.method).toBe("POST");
    expect(headersOf(logout!).Authorization).toBeUndefined();
  });

  it("renders nothing without a session", async () => {
    const { client, fetchImpl } = stubClient(SIGNED_OUT);
    wrap(<SessionMenu client={client} />);

    await waitFor(() => expect(fetchImpl).toHaveBeenCalled());
    expect(screen.queryByTestId("session-menu")).not.toBeInTheDocument();
  });
});
