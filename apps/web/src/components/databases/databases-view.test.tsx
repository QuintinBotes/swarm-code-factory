import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type { DatabaseTable, WorldDatabaseOut } from "@/lib/api/types";
import { seriousAxeViolations } from "@/lib/test-axe";

import { DatabasesView } from "./databases-view";

function table(name: string, columns: string[], view = false): DatabaseTable {
  return {
    table: `public.${name}`,
    schema_name: "public",
    name,
    view,
    columns: columns.map((column) => ({ name: column, type: "text" })),
    links: [],
  };
}

const shop: WorldDatabaseOut = {
  id: "d1",
  name: "Shop",
  tables: [table("orders", ["id", "gone"])],
  row_limit: 200,
  created_at: "2026-12-22T10:00:00Z",
  host: "db.example.test",
  port: 5432,
  database: "shop",
  username: "scf_reader",
  tls: "verify-full",
};

function show(role: string, over: Record<string, unknown> = {}) {
  const client = {
    me: vi.fn(() => Promise.resolve({ role })),
    listWorldDatabases: vi.fn(() => Promise.resolve({ items: [shop] })),
    getWorldDatabaseCatalogue: vi.fn(() =>
      Promise.resolve({
        tables: [
          table("orders", ["id", "total", "secret"]),
          table("customers", ["id", "name"]),
          table("report", ["x"], true),
        ],
        cut: false,
      }),
    ),
    updateWorldDatabase: vi.fn(() => Promise.resolve(shop)),
    connectWorldDatabase: vi.fn(() => Promise.resolve(shop)),
    removeWorldDatabase: vi.fn(() => Promise.resolve()),
    ...over,
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <DatabasesView client={client as unknown as ScfApiClient} />
    </QueryClientProvider>,
  );
  return client;
}

describe("Databases", () => {
  it("shows a member what may be read, and nothing to change", async () => {
    const hidden = { host: null, port: null, database: null, username: null, tls: null };
    show("member", {
      listWorldDatabases: vi.fn(() => Promise.resolve({ items: [{ ...shop, ...hidden }] })),
    });
    expect(await screen.findByRole("heading", { name: "Shop" })).toBeInTheDocument();
    expect(screen.getByText("public.orders")).toBeInTheDocument();
    expect(screen.getByText("id, gone")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByText(/null/)).not.toBeInTheDocument();
  });

  it("connects a database, and says why it can't", async () => {
    const user = userEvent.setup();
    const connectWorldDatabase = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(422, "failed", { detail: "This login can do too much" }),
      )
      .mockResolvedValue(shop);
    show("admin", { connectWorldDatabase });
    await user.click(await screen.findByRole("button", { name: "Connect a database" }));
    const dialog = within(screen.getByRole("dialog"));
    for (const [label, text] of [
      ["Name", "Shop"],
      ["Host", "db.example.test"],
      ["Database", "shop"],
      ["User", "scf_reader"],
      ["Password", "a password"],
    ] as const) {
      await user.type(dialog.getByLabelText(label), text);
    }
    expect(dialog.getByLabelText("Password")).toHaveAttribute("type", "password");
    expect(await seriousAxeViolations()).toEqual([]);
    await user.click(dialog.getByRole("button", { name: "Connect" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("can do too much");
    expect(connectWorldDatabase).toHaveBeenCalledWith({
      name: "Shop",
      host: "db.example.test",
      port: 5432,
      database: "shop",
      username: "scf_reader",
      password: "a password",
      tls: "verify-full",
    });
    await user.click(dialog.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("ticks what may be read, one column or a whole table", async () => {
    const user = userEvent.setup();
    const client = show("admin");
    await user.click(
      await screen.findByRole("button", { name: "Choose what may be read in Shop" }),
    );
    const dialog = within(screen.getByRole("dialog"));
    const orders = within(await dialog.findByRole("group", { name: "Columns of public.orders" }));
    expect(orders.getByLabelText(/^id/)).toBeChecked();
    expect(orders.getByLabelText(/^secret/)).not.toBeChecked();
    expect(dialog.getByText(/runs whatever its owner put in it/)).toBeInTheDocument();
    expect(await seriousAxeViolations()).toEqual([]);

    await user.click(orders.getByLabelText(/^total/));
    await user.type(dialog.getByLabelText("Find a table"), "CUST");
    expect(dialog.queryByText("public.report")).not.toBeInTheDocument();
    const customers = within(dialog.getByRole("group", { name: "Columns of public.customers" }));
    await user.click(customers.getByLabelText("All columns"));
    expect(dialog.getByRole("status")).toHaveTextContent("1 tables. 2 may be read.");
    await user.click(dialog.getByRole("button", { name: "Save" }));
    // `gone` is no longer in the database.
    await waitFor(() =>
      expect(client.updateWorldDatabase).toHaveBeenCalledWith("d1", {
        tables: [
          { table: "public.orders", columns: ["id", "total"] },
          { table: "public.customers", columns: ["id", "name"] },
        ],
      }),
    );
  });

  it("sends only the new password when nothing else changed", async () => {
    const user = userEvent.setup();
    const client = show("admin");
    await user.click(await screen.findByRole("button", { name: "Change Shop" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.queryByLabelText("Password")).not.toBeInTheDocument();
    await user.click(dialog.getByLabelText("Change the connection or its password"));
    await user.type(dialog.getByLabelText("Password"), "new");
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(client.updateWorldDatabase).toHaveBeenCalledWith("d1", {
        name: "Shop",
        row_limit: 200,
        password: "new",
      }),
    );
  });

  it("removes a database, then moves the focus", async () => {
    const user = userEvent.setup();
    const client = show("admin");
    await user.click(await screen.findByRole("button", { name: "Remove Shop" }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Remove" }),
    );
    await waitFor(() => expect(client.removeWorldDatabase).toHaveBeenCalledWith("d1"));
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Databases" })).toHaveFocus(),
    );
  });
});
