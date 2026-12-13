import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Toaster } from "@/components/ui/toast";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { ApprovalContext, InboxItem, InboxKind } from "@/lib/api/types";

import { UNDO_MS } from "./held-decisions";
import { InboxScreen } from "./inbox-screen";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

function item(id: string, kind: InboxKind, title: string): InboxItem {
  return {
    id,
    kind,
    exception: kind === "approval" ? "approval" : "spend_cap",
    title,
    reason: "waiting",
    urgency: "blocking",
    waiting_since: "2026-12-01T08:00:00Z",
    link: `/somewhere/${title}`,
    state: "open",
  };
}

const ITEMS = [
  item("approval:g1", "approval", "Merge auth"),
  item("approval:g2", "approval", "Plan search"),
  item("run:r1:1", "run_parked", "Health check"),
];

function makeClient(
  list: InboxItem[] = ITEMS,
  context: () => Promise<Partial<ApprovalContext>> = () =>
    Promise.resolve({ goal: "Ship it", risk_flags: [] }),
) {
  return {
    listInbox: vi.fn(() => Promise.resolve({ items: list, next_cursor: null })),
    getApprovalContext: vi.fn(context),
    decideApproval: vi.fn(() => Promise.resolve({})),
  };
}

async function renderScreen(client = makeClient()) {
  const view = render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <InboxScreen client={client as unknown as ScfApiClient} />
      <Toaster />
    </QueryClientProvider>,
  );
  await settle(); // the list
  await settle(); // the first item's details
  return view;
}

/** Let the queries answer; time is faked so that the undo window can pass. */
const settle = (ms = 1) => act(() => vi.advanceTimersByTimeAsync(ms));
const press = (key: string, init = {}) => fireEvent.keyDown(document.body, { key, ...init });
const rows = () =>
  within(screen.getByRole("list", { name: "Waiting on you" })).getAllByRole("button");
const selected = () =>
  within(screen.getByRole("region", { name: "Selected item" })).getByRole("heading", {
    level: 2,
  }).textContent;

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
});

afterEach(async () => {
  await settle(2 * UNDO_MS); // Nothing held, and no toast, is left for the next test.
  vi.useRealTimers();
});

describe("InboxScreen", () => {
  it("lists what waits, with the first item's review and decision beside it", async () => {
    await renderScreen();
    expect(rows().map((row) => row.textContent)).toEqual([
      expect.stringContaining("Merge auth"),
      expect.stringContaining("Plan search"),
      expect.stringContaining("Health check"),
    ]);
    expect(selected()).toBe("Merge auth");
    expect(screen.getByTestId("review-panel")).toHaveTextContent("Ship it");
    expect(screen.getByTestId("decision-bar")).toBeInTheDocument();
  });

  it("filters by reason", async () => {
    await renderScreen();
    const chips = screen.getByRole("group", { name: "Filter by reason" });
    expect(within(chips).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "All (3)",
      "Approvals (2)",
      "Spend caps reached (1)",
    ]);
    const parked = within(chips).getByRole("button", { name: "Spend caps reached (1)" });
    fireEvent.click(parked);
    expect(parked).toHaveAttribute("aria-pressed", "true");
    expect(rows()).toHaveLength(1);
    expect(selected()).toBe("Health check");
    expect(screen.getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/somewhere/Health check",
    );
    expect(screen.queryByTestId("decision-bar")).not.toBeInTheDocument();
  });

  it("opens the change of a run, and of a run's gate", async () => {
    await renderScreen(
      makeClient(ITEMS, () => Promise.resolve({ run_trace_ref: { workflow_run_id: "w9" } })),
    );
    const change = () => screen.getByRole("link", { name: "Show the change" });
    expect(change()).toHaveAttribute("href", expect.stringMatching(/\?change=w9$/));
    fireEvent.click(rows()[2]);
    expect(change()).toHaveAttribute("href", expect.stringMatching(/\?change=r1$/));
  });

  it("moves with j and k, and opens with Enter", async () => {
    await renderScreen();
    press("k");
    expect(selected()).toBe("Merge auth");
    press("j");
    expect(selected()).toBe("Plan search");
    expect(rows()[1]).toHaveFocus();
    press("j");
    press("j");
    expect(selected()).toBe("Health check");
    press("k");
    expect(selected()).toBe("Plan search");
    await settle();

    press("Enter");
    expect(screen.getByRole("region", { name: "Selected item" })).toHaveFocus();
    fireEvent.click(rows()[0]);
    expect(selected()).toBe("Merge auth");
  });

  it("holds an approval for 10 seconds, then sends it", async () => {
    const client = makeClient();
    await renderScreen(client);
    press("a");
    expect(rows()).toHaveLength(2);
    expect(selected()).toBe("Plan search");
    expect(screen.getByTestId("toast")).toHaveTextContent("Approve: “Merge auth”.");

    await settle(UNDO_MS - 1);
    expect(client.decideApproval).not.toHaveBeenCalled();
    client.listInbox.mockResolvedValue({ items: ITEMS.slice(1), next_cursor: null });
    await settle(1);
    expect(client.decideApproval).toHaveBeenCalledExactlyOnceWith("g1", {
      decision: "approve",
      note: null,
    });
    expect(screen.queryByTestId("toast")).not.toBeInTheDocument();
    expect(rows()).toHaveLength(2);
  });

  it("takes a decision back on Undo", async () => {
    const client = makeClient();
    await renderScreen(client);
    press("a");
    await settle(UNDO_MS - 1);
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(rows()).toHaveLength(3);
    await settle(UNDO_MS);
    expect(client.decideApproval).not.toHaveBeenCalled();
  });

  it.each([
    ["r", "Send request", "request_changes"],
    ["x", "Confirm reject", "reject"],
  ])("asks why on %s, and sends the reason", async (key, confirm, decision) => {
    const client = makeClient();
    await renderScreen(client);
    press(key);
    const note = screen.getByRole("textbox");
    fireEvent.change(note, { target: { value: "add a test" } });
    fireEvent.keyDown(note, { key: "a" });
    fireEvent.click(screen.getByRole("button", { name: confirm }));
    expect(client.decideApproval).not.toHaveBeenCalled();
    await settle(UNDO_MS);
    expect(client.decideApproval).toHaveBeenCalledExactlyOnceWith("g1", {
      decision,
      note: "add a test",
    });
  });

  it("sends a held decision after its screen is left, and asks before the page is", async () => {
    const client = makeClient();
    const { unmount } = await renderScreen(client);
    press("a");
    const leaving = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(leaving()).toBe(true);
    unmount();
    await settle(UNDO_MS);
    expect(client.decideApproval).toHaveBeenCalledTimes(1);
    expect(leaving()).toBe(false);
  });

  it("brings the item back when its decision was refused", async () => {
    const client = makeClient();
    client.decideApproval.mockRejectedValueOnce(new ApiError(403, "no", null));
    await renderScreen(client);
    press("a");
    await settle(UNDO_MS);
    expect(screen.getByTestId("toast")).toHaveTextContent(
      "“Merge auth”: You don't have permission to decide this gate.",
    );
    expect(rows()).toHaveLength(3);
  });

  it("says why the server refused a decision (#903)", async () => {
    const client = makeClient();
    client.decideApproval.mockRejectedValueOnce(
      new ApiError(403, "no", { detail: "you cannot approve your own request" }),
    );
    await renderScreen(client);
    press("a");
    await settle(UNDO_MS);
    expect(screen.getByTestId("toast")).toHaveTextContent(
      "“Merge auth”: You can't decide this gate: you cannot approve your own request.",
    );
  });

  it("says when held-out scenarios need a decision first (#822)", async () => {
    const client = makeClient();
    client.decideApproval.mockRejectedValueOnce(
      new ApiError(409, "conflict", {
        detail: { error: "held_out_scenarios_undecided", scenario_ids: ["s1"] },
      }),
    );
    await renderScreen(client);
    press("a");
    await settle(UNDO_MS);
    expect(screen.getByTestId("toast")).toHaveTextContent(
      "“Merge auth”: Its held-out scenarios need a decision first, on the Approvals page.",
    );
  });

  it("says why the server refused a decision (#870)", async () => {
    const client = makeClient();
    client.decideApproval.mockRejectedValueOnce(
      new ApiError(409, "conflict", { detail: "this approver has already voted on this gate" }),
    );
    await renderScreen(client);
    press("a");
    await settle(UNDO_MS);
    expect(screen.getByTestId("toast")).toHaveTextContent(
      "“Merge auth”: Couldn't record the decision: this approver has already voted on this gate.",
    );
  });

  it("decides nothing on a held-down key, before the details load, or off an approval", async () => {
    const client = makeClient(ITEMS, () => new Promise(() => {}));
    await renderScreen(client);
    press("a");
    expect(rows()).toHaveLength(3);
    press("j");
    press("j");
    press("a");
    expect(rows()).toHaveLength(3);
  });

  it("ignores a key held down", async () => {
    await renderScreen();
    press("a", { repeat: true });
    expect(rows()).toHaveLength(3);
  });

  it("asks before approving a gate without its details", async () => {
    await renderScreen(makeClient(ITEMS, () => Promise.resolve({ details_missing: "No plan." })));
    press("a");
    expect(rows()).toHaveLength(3);
    fireEvent.click(screen.getByTestId("confirm-decision"));
    expect(rows()).toHaveLength(2);
  });

  it("keeps a snoozed item behind a count, across visits", async () => {
    const { unmount } = await renderScreen();
    fireEvent.click(screen.getByRole("button", { name: "Snooze" }));
    expect(rows()).toHaveLength(2);
    expect(screen.getByText("1 snoozed")).toBeInTheDocument();
    unmount();

    await renderScreen();
    expect(rows()).toHaveLength(2);
    fireEvent.click(screen.getByText("1 snoozed"));
    fireEvent.click(screen.getByRole("button", { name: "Show again Merge auth" }));
    expect(rows()).toHaveLength(3);
    expect(screen.queryByText(/snoozed/)).not.toBeInTheDocument();
  });

  it("reads nothing from a damaged snooze list", async () => {
    window.localStorage.setItem("scf.v2.inbox.snoozed", "{");
    await renderScreen();
    expect(rows()).toHaveLength(3);
  });

  it("says when nothing needs you, and counts what the current app hides", async () => {
    await renderScreen(makeClient([{ ...ITEMS[0], state: "dismissed" }]));
    expect(screen.getByText("Nothing needs you")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "1 hidden in the current app, still waiting" }),
    ).toHaveAttribute("href", "/inbox");
  });

  it("offers a retry when the inbox cannot load", async () => {
    const client = makeClient();
    client.listInbox.mockRejectedValueOnce(new Error("down"));
    await renderScreen(client);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await settle();
    expect(rows()).toHaveLength(3);
  });

  it("has no serious axe violations", async () => {
    await renderScreen();
    fireEvent.click(screen.getByRole("button", { name: "Snooze" }));
    vi.useRealTimers();
    expect(await seriousAxeViolations()).toEqual([]);
    vi.useFakeTimers();
  });
});
