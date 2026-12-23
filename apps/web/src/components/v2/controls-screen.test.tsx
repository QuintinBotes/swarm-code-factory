import { readdirSync } from "node:fs";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Toaster } from "@/components/ui/toast";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { RepositoryAutonomy } from "@/lib/api/types";

import { ControlsScreen } from "./controls-screen";

const MISSING = () => Promise.reject(new ApiError(404, "Not Found", null));

const AUTONOMY: RepositoryAutonomy = {
  level: "exception_only",
  proposed_level: null,
  conditions: [
    { name: "Revert rate", value: "2% of 5%", met: true },
    { name: "Pages per week", value: null, met: false },
  ],
  always_ask: ["Changes to sign-in"],
};

const BUDGET = {
  budget_id: "b1",
  spend_usd: "12.5",
  spend_in_budget_currency: "12.5",
  amount: "100",
  currency: "USD",
  pct_used: 0.125,
  over_budget: false,
};

function renderScreen(overrides: Record<string, unknown> = {}, role = "admin") {
  const client = {
    me: () => Promise.resolve({ user_id: "u1", workspace_id: "w1", role }),
    factoryStatus: () =>
      Promise.resolve({
        paused: false,
        kill_switch: false,
        autonomy_disabled: false,
        pauses: [],
      }),
    listRepositories: () =>
      Promise.resolve([
        { id: "r1", path: "acme/widgets", is_active: true },
        { id: "r2", path: "acme/retired", is_active: false },
      ]),
    getRepositoryAutonomy: vi.fn(() => Promise.resolve(AUTONOMY)),
    setRepositoryAutonomy: vi.fn(() => Promise.resolve(AUTONOMY)),
    listBudgets: () =>
      Promise.resolve([
        BUDGET,
        {
          ...BUDGET,
          budget_id: "b2",
          spend_usd: "120",
          spend_in_budget_currency: "120",
          pct_used: 1.2,
          over_budget: true,
          unpriced_calls: 1,
        },
        {
          ...BUDGET,
          budget_id: "b3",
          currency: "EUR",
          spend_in_budget_currency: null,
          pct_used: null,
        },
      ]),
    ...overrides,
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ControlsScreen client={client as unknown as ScfApiClient} />
      <Toaster />
    </QueryClientProvider>,
  );
  return client;
}

const panel = (name: string) => screen.findByRole("region", { name });
/** The dial's buttons: what each says, and whether it can be pressed. */
async function dial() {
  const group = await screen.findByRole("group", { name: "Autonomy level" });
  return within(group)
    .getAllByRole("button")
    .map((button) => [button.textContent, !button.hasAttribute("disabled")]);
}

describe("ControlsScreen", () => {
  it("shows a repository's level, the next level's conditions and the always-ask rules", async () => {
    const client = renderScreen();
    const card = await panel("acme/widgets");
    expect(await within(card).findByRole("button", { name: "Exceptions only" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(within(card).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Met: Revert rate2% of 5%",
      "Not met: Pages per weeknot measured",
      "Changes to sign-in",
    ]);
    expect(client.getRepositoryAutonomy.mock.calls).toEqual([["r1"]]);
    expect(screen.queryByText("acme/retired")).not.toBeInTheDocument();
  });

  it("lowers a level at once, and does not raise one the factory has not proposed", async () => {
    const client = renderScreen();
    await screen.findByRole("button", { name: "Pause" }); // the role is known
    await waitFor(async () =>
      expect(await dial()).toEqual([
        ["Supervised", true],
        ["Exceptions only", false],
        ["Dark", false],
      ]),
    );
    fireEvent.click(screen.getByRole("button", { name: "Supervised" }));
    await waitFor(() =>
      expect(client.setRepositoryAutonomy).toHaveBeenCalledWith("r1", "supervised"),
    );
    // It shows what the API holds after.
    await waitFor(() => expect(client.getRepositoryAutonomy).toHaveBeenCalledTimes(2));
  });

  it("confirms the raise the factory proposes", async () => {
    const client = renderScreen({
      getRepositoryAutonomy: () => Promise.resolve({ ...AUTONOMY, proposed_level: "dark" }),
    });
    const confirm = await screen.findByRole("button", { name: "Confirm dark" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    await waitFor(() => expect(client.setRepositoryAutonomy).toHaveBeenCalledWith("r1", "dark"));
  });

  it("says why a change of level was refused", async () => {
    renderScreen({
      setRepositoryAutonomy: () => Promise.reject(new ApiError(409, "no proposal", null)),
    });
    const lower = await screen.findByRole("button", { name: "Supervised" });
    await waitFor(() => expect(lower).toBeEnabled());
    fireEvent.click(lower);
    expect(await screen.findByText("no proposal")).toBeInTheDocument();
  });

  it("lets only an admin move the dial", async () => {
    renderScreen(
      { getRepositoryAutonomy: () => Promise.resolve({ ...AUTONOMY, proposed_level: "dark" }) },
      "member",
    );
    expect((await dial()).map(([, enabled]) => enabled)).toEqual([false, false, false]);
  });

  it("shows the budgets", async () => {
    renderScreen();
    const rows = await within(await panel("Budgets")).findAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "$12.50 of $100.00 (12.5%)",
      "$120.00 of $100.00 (120.0%) Over budget · 1 call without a price, not counted",
      "$12.50 spent, with no exchange rate, of €100.00",
    ]);
  });

  it("pauses the factory", async () => {
    renderScreen();
    const pause = await panel("Pause");
    expect(await within(pause).findByRole("button", { name: "Pause" })).toBeEnabled();
  });

  it("reads 'Not available' where the API has no route yet", async () => {
    renderScreen({
      factoryStatus: MISSING,
      getRepositoryAutonomy: MISSING,
      listBudgets: MISSING,
    });
    for (const name of ["Pause", "acme/widgets", "Budgets"]) {
      expect(await within(await panel(name)).findByText("Not available")).toBeInTheDocument();
    }
  });

  it("says when there are no repositories and no budgets", async () => {
    renderScreen({
      listRepositories: () => Promise.resolve([]),
      listBudgets: () => Promise.resolve([]),
    });
    expect(await screen.findByRole("link", { name: "Add one" })).toBeInTheDocument();
    expect(await screen.findByText("No budgets are set.")).toBeInTheDocument();
  });

  it("links every route of the current app", async () => {
    renderScreen();
    const links = within(await panel("Advanced"))
      .getAllByRole("link")
      .map((link) => link.getAttribute("href"));
    const routes = readdirSync("src/app/(board)", { recursive: true, encoding: "utf8" })
      .filter((file) => /(^|\/)page\.tsx$/.test(file))
      // A page of one thing is reached from the list of them.
      .filter((file) => !/\/\[[^.[]/.test(file))
      .map((file) => `/${file.replace(/\/?\[\[.*\]\]/, "").replace(/\/?page\.tsx$/, "")}`);
    expect(routes.length).toBeGreaterThan(20);
    expect([...links].sort()).toEqual(routes.sort());
  });

  it("has no serious axe violations", async () => {
    renderScreen();
    await dial();
    await screen.findByText(/Over budget/);
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
