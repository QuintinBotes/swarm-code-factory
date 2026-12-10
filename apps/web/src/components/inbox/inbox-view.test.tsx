import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import type { ScfApiClient } from "@/lib/api/client";
import type { InboxItem } from "@/lib/api/types";

import { InboxView } from "./inbox-view";

const items: InboxItem[] = [
  {
    id: "run:r1:review.1",
    kind: "run_parked",
    title: "Health answers ok",
    reason: "budget_exhausted",
    urgency: "blocking",
    waiting_since: "2026-12-01T08:00:00Z",
    link: "/runs/a1",
    state: "open",
  },
  {
    id: "approval:g1",
    kind: "approval",
    title: "Promote to production",
    reason: "deploy approval",
    urgency: "blocking",
    waiting_since: "2026-12-01T09:00:00Z",
    link: "/approvals",
    state: "open",
  },
  {
    id: "review:i1",
    kind: "changes_requested",
    title: "Login form",
    reason: "changes requested (review:77)",
    urgency: "blocking",
    waiting_since: "2026-12-01T10:00:00Z",
    link: "/runs/a2",
    state: "open",
  },
];

function makeClient(list: InboxItem[] = items) {
  return {
    listInbox: vi.fn(() => Promise.resolve({ items: list, next_cursor: null })),
    inboxCount: vi.fn(() => Promise.resolve({ count: list.length })),
    setInboxItemState: vi.fn(() => Promise.resolve(undefined)),
  };
}

function renderInbox(client: ReturnType<typeof makeClient>) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return render(<InboxView client={client as unknown as ScfApiClient} />, {
    wrapper: Wrapper,
  });
}

describe("InboxView", () => {
  it("groups the items by kind, each with its waiting time and a link to act", async () => {
    renderInbox(makeClient());

    const approvals = await screen.findByRole("region", { name: "Approvals" });
    expect(within(approvals).getByRole("link", { name: "Promote to production" })).toHaveAttribute(
      "href",
      "/approvals",
    );
    const parked = screen.getByRole("region", { name: "Parked runs" });
    expect(within(parked).getByRole("link", { name: "Health answers ok" })).toHaveAttribute(
      "href",
      "/runs/a1",
    );
    expect(within(parked).getByText(/budget_exhausted · waiting since/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Changes requested" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Failed runs" })).not.toBeInTheDocument();
  });

  it("marks an item done or dismissed for the member", async () => {
    const client = makeClient();
    renderInbox(client);

    const row = await screen.findByTestId("inbox-item-approval:g1");
    fireEvent.click(within(row).getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(client.setInboxItemState).toHaveBeenCalledWith("approval:g1", "done"),
    );
    fireEvent.click(
      within(screen.getByTestId("inbox-item-review:i1")).getByRole("button", { name: "Dismiss" }),
    );
    await waitFor(() =>
      expect(client.setInboxItemState).toHaveBeenCalledWith("review:i1", "dismissed"),
    );
  });

  it("shows an empty state when nothing waits", async () => {
    renderInbox(makeClient([]));

    expect(await screen.findByTestId("inbox-empty")).toHaveTextContent(
      "Nothing is waiting on you",
    );
  });
});
