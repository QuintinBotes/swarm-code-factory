import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { Toaster } from "@/components/ui/toast";
import type { ScfApiClient } from "@/lib/api/client";
import type { InboxItem, InboxPage } from "@/lib/api/types";

import { InboxView } from "./inbox-view";

const items: InboxItem[] = [
  {
    id: "run:r1:review.1",
    kind: "run_parked",
    exception: "spend_cap",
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
    exception: "deploy_approval",
    title: "Promote to production",
    reason: "deploy approval",
    urgency: "blocking",
    waiting_since: "2026-12-01T09:00:00Z",
    link: "/approvals?id=g1",
    state: "open",
  },
  {
    id: "review:i1",
    kind: "changes_requested",
    exception: "changes_requested",
    title: "Login form",
    reason: "changes requested (review:77)",
    urgency: "blocking",
    waiting_since: "2026-12-01T10:00:00Z",
    link: "/runs/a2",
    state: "open",
  },
];

const marked = (id: string, state: InboxItem["state"]) =>
  items.map((item) => (item.id === id ? { ...item, state } : item));

function makeClient(list: InboxItem[] = items) {
  return {
    listInbox: vi.fn(
      (): Promise<InboxPage> => Promise.resolve({ items: list, next_cursor: null }),
    ),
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
  return render(
    <>
      <InboxView client={client as unknown as ScfApiClient} />
      <Toaster />
    </>,
    { wrapper: Wrapper },
  );
}

describe("InboxView", () => {
  it("groups the items by reason, each with its waiting time and a link to act", async () => {
    renderInbox(makeClient());

    const approvals = await screen.findByRole("region", { name: "Deployments" });
    expect(within(approvals).getByRole("link", { name: "Promote to production" })).toHaveAttribute(
      "href",
      "/approvals?id=g1",
    );
    const parked = screen.getByRole("region", { name: "Spend caps reached" });
    expect(within(parked).getByRole("link", { name: "Health answers ok" })).toHaveAttribute(
      "href",
      "/runs/a1",
    );
    expect(within(parked).getByText(/budget_exhausted · waiting since/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Changes requested" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Failed runs" })).not.toBeInTheDocument();
  });

  it("shows the world model's work as one row, and an alert (#771)", async () => {
    const item: InboxItem = {
      ...items[0],
      id: "world_review:2026-12-01",
      kind: "world_review",
      exception: "world_review",
      title: "Knowledge to review",
      reason: "14 suggestions and 3 duplicates",
      urgency: "normal",
      link: "/world?tab=proposals",
    };
    const alert: InboxItem = {
      ...item,
      id: "world_alert:sync:r1",
      kind: "world_alert",
      exception: "world_alert",
      title: "Wiki keeps failing to sync",
      reason: "the source could not be reached",
      link: "/knowledge/jobs",
    };
    renderInbox(makeClient([item, alert]));
    const row = within(await screen.findByTestId(`inbox-item-${item.id}`));
    expect(row.getByText(/14 suggestions and 3 duplicates/)).toBeVisible();
    expect(row.getByRole("link")).toHaveAttribute("href", item.link);
    const failing = within(screen.getByTestId(`inbox-item-${alert.id}`));
    expect(failing.getByText(/Wiki keeps failing to sync/)).toBeVisible();
    expect(failing.getByRole("link")).toHaveAttribute("href", alert.link);
  });

  it("offers the decision on an approval, and nothing that reads as having made it", async () => {
    renderInbox(makeClient());

    const row = await screen.findByTestId("inbox-item-approval:g1");
    expect(
      within(row).getByRole("link", { name: "Review and decide: Promote to production" }),
    ).toHaveAttribute("href", "/approvals?id=g1");
    expect(within(row).getByRole("button")).toHaveAccessibleName("Hide: Promote to production");
    expect(screen.queryByRole("button", { name: /done|dismiss/i })).not.toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /^review and decide/i })).toHaveLength(1);
  });

  it("hides a row, says it is still waiting, and puts it back on Undo", async () => {
    const client = makeClient();
    renderInbox(client);

    fireEvent.click(
      await screen.findByRole("button", { name: "Hide: Promote to production" }),
    );
    const confirmation = await screen.findByTestId("toast");
    expect(client.setInboxItemState).toHaveBeenCalledWith("approval:g1", "dismissed");
    expect(confirmation).toHaveTextContent(
      "Hidden, not decided: “Promote to production” is still waiting.",
    );

    fireEvent.click(within(confirmation).getByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(client.setInboxItemState).toHaveBeenLastCalledWith("approval:g1", "open"),
    );
    expect(screen.queryByTestId("toast")).not.toBeInTheDocument();
  });

  it("says so when a row could not be hidden", async () => {
    const client = makeClient();
    client.setInboxItemState.mockRejectedValueOnce(new Error("offline"));
    renderInbox(client);

    fireEvent.click(await screen.findByRole("button", { name: "Hide: Login form" }));

    const toast = await screen.findByTestId("toast");
    expect(toast).toHaveTextContent("Could not hide “Login form”.");
    fireEvent.click(within(toast).getByRole("button", { name: "Dismiss notification" }));
  });

  it("keeps a hidden approval counted and reachable, however it was marked", async () => {
    const client = makeClient(marked("approval:g1", "done"));
    renderInbox(client);

    const hidden = await screen.findByTestId("inbox-hidden");
    expect(client.listInbox).toHaveBeenCalledWith(
      expect.objectContaining({ include: "dismissed" }),
    );
    expect(within(hidden).getByText("1 hidden, still waiting")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Deployments" })).not.toBeInTheDocument();
    expect(hidden).not.toHaveAttribute("open");

    fireEvent.click(within(hidden).getByText("1 hidden, still waiting"));
    expect(
      within(hidden).getByRole("link", { name: "Review and decide: Promote to production" }),
    ).toHaveAttribute("href", "/approvals?id=g1");
    fireEvent.click(
      within(hidden).getByRole("button", { name: "Show again: Promote to production" }),
    );
    await waitFor(() =>
      expect(client.setInboxItemState).toHaveBeenCalledWith("approval:g1", "open"),
    );
  });

  it("does not call the inbox empty while a hidden approval waits", async () => {
    renderInbox(makeClient(marked("approval:g1", "dismissed").filter((i) => i.id === "approval:g1")));

    expect(await screen.findByTestId("inbox-hidden")).toHaveAttribute("open");
    expect(screen.queryByText(/nothing is waiting on you/i)).not.toBeInTheDocument();
    expect(screen.getByText("Everything still waiting on you is hidden")).toBeInTheDocument();
  });

  it("reads every page, so hidden items never push open ones out", async () => {
    const client = makeClient();
    client.listInbox
      .mockResolvedValueOnce({ items: [{ ...items[0], state: "dismissed" }], next_cursor: "c1" })
      .mockResolvedValueOnce({ items: [items[1]], next_cursor: null });
    renderInbox(client);

    expect(await screen.findByTestId("inbox-item-approval:g1")).toBeInTheDocument();
    expect(client.listInbox).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: "c1" }));
  });

  it("lets a hidden failed run go: it has ended, so nothing waits", async () => {
    renderInbox(makeClient([{ ...items[0], kind: "run_failed", state: "done" }]));

    expect(await screen.findByTestId("inbox-empty")).toBeInTheDocument();
  });

  it("shows an empty state when nothing waits", async () => {
    renderInbox(makeClient([]));

    expect(await screen.findByTestId("inbox-empty")).toHaveTextContent(
      "Nothing is waiting on you",
    );
  });
});
