import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Toaster } from "@/components/ui/toast";
import type { ScfApiClient } from "@/lib/api/client";
import { seriousAxeViolations } from "@/lib/test-axe";
import type { SpecDraft, SpecManifest } from "@/lib/api/types";

import { RequestsScreen } from "./requests-screen";

const DRAFT: SpecDraft = {
  goal: "search orders",
  model: "m",
  spec_md: "# Search",
  manifest: {
    id: "draft",
    name: "Order search",
    requirements: [{ id: "R-1", text: "Find an order by name" }],
    acceptance_criteria: [{ id: "AC-1", text: "It is found" }],
  },
};

const SPECS: SpecManifest[] = [
  { id: "s1", name: "Sign in", status: "approved" },
  { id: "s2", name: "Search", status: "draft" },
  { id: "s3", name: "Export", status: "approved" },
];

function renderScreen(overrides: Record<string, unknown> = {}) {
  let specs = SPECS;
  const client = {
    listSpecs: vi.fn(() => Promise.resolve(specs)),
    draftSpec: vi.fn(() => Promise.resolve(DRAFT)),
    createEpic: vi.fn(() => Promise.resolve({ id: "e1", title: "Order search" })),
    createSpec: vi.fn(() => {
      specs = [...specs, { id: "s4", name: "Order search", status: "draft" }];
      return Promise.resolve(specs[specs.length - 1]);
    }),
    putSpecManifest: vi.fn((_id: string, manifest: SpecManifest) => Promise.resolve(manifest)),
    ...overrides,
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RequestsScreen client={client as unknown as ScfApiClient} />
      <Toaster />
    </QueryClientProvider>,
  );
  return client;
}

async function draft() {
  fireEvent.change(screen.getByLabelText("One-line goal"), {
    target: { value: "search orders" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Draft with AI" }));
}

describe("RequestsScreen", () => {
  it("lists the requests by state, each opening in Spec Studio", async () => {
    renderScreen();
    const approved = await screen.findByRole("region", { name: "Approved" });
    expect(within(approved).getByRole("heading")).toHaveTextContent("Approved (2)");
    expect(within(approved).getAllByRole("link").map((l) => l.getAttribute("href"))).toEqual([
      "/specs/s1",
      "/specs/s3",
    ]);
    expect(screen.getByRole("region", { name: "Draft" })).toHaveTextContent("Search");
    expect(screen.queryByRole("region", { name: "Closed" })).not.toBeInTheDocument();
  });

  it("drafts a spec from words, and adds it to the requests", async () => {
    const client = renderScreen();
    await draft();
    fireEvent.click(await screen.findByRole("button", { name: "Add Order search" }));
    expect(client.draftSpec).toHaveBeenCalledWith({ goal: "search orders" });

    expect(await screen.findByRole("link", { name: "Order search" })).toHaveAttribute(
      "href",
      "/specs/s4",
    );
    expect(client.createEpic).toHaveBeenCalledWith({ title: "Order search" });
    expect(client.createSpec).toHaveBeenCalledWith({
      epic_id: "e1",
      name: "Order search",
      requirements: DRAFT.manifest!.requirements,
    });
    expect(client.putSpecManifest).toHaveBeenCalledWith(
      "s4",
      expect.objectContaining({ acceptance_criteria: DRAFT.manifest!.acceptance_criteria }),
    );
    expect(screen.queryByRole("button", { name: /^Add/ })).not.toBeInTheDocument();
    expect(screen.getByLabelText("One-line goal")).toHaveValue("");
  });

  it("keeps the draft when it cannot be added, and makes one epic over the retries", async () => {
    const client = renderScreen({
      createSpec: vi
        .fn()
        .mockRejectedValueOnce(new Error("no room"))
        .mockResolvedValueOnce({ id: "s4", name: "Order search" }),
    });
    await draft();
    const add = await screen.findByRole("button", { name: "Add Order search" });
    fireEvent.click(add);
    expect(await screen.findByText("no room")).toBeInTheDocument();
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    await waitFor(() => expect(add).not.toBeInTheDocument());
    expect(client.createSpec).toHaveBeenCalledTimes(2);
    expect(client.createEpic).toHaveBeenCalledTimes(1);
  });

  it("sends a draft it cannot read to Spec Studio", async () => {
    renderScreen({ draftSpec: () => Promise.resolve({ ...DRAFT, manifest: null }) });
    await draft();
    expect(
      await screen.findByRole("link", { name: "Write the spec in Spec Studio" }),
    ).toHaveAttribute("href", "/specs/new");
  });

  it("reads every page of requests", async () => {
    const page = Array.from({ length: 200 }, (_, i) => ({ id: `p${i}`, name: `Page ${i}` }));
    const client = renderScreen({
      listSpecs: vi.fn().mockResolvedValueOnce(page).mockResolvedValueOnce(SPECS),
    });
    expect(await screen.findByRole("link", { name: "Sign in" })).toBeInTheDocument();
    expect(client.listSpecs.mock.calls).toEqual([
      [{ limit: 200, offset: 0 }],
      [{ limit: 200, offset: 200 }],
    ]);
  });

  it("says when there are no requests", async () => {
    renderScreen({ listSpecs: () => Promise.resolve([]) });
    expect(await screen.findByText("No requests yet.")).toBeInTheDocument();
  });

  it("has no serious axe violations", async () => {
    renderScreen();
    await screen.findByRole("region", { name: "Approved" });
    await draft();
    await screen.findByRole("button", { name: /^Add/ });
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
