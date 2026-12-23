import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, ScfApiClient } from "@/lib/api/client";
import { downloadBlob } from "@/lib/download";

import { WorkspaceDataView } from "./workspace-data-view";

vi.mock("@/lib/download", () => ({ downloadBlob: vi.fn() }));
afterEach(() => vi.clearAllMocks());

// As the API writes it: no spaces.
const WHOLE = '{"format":"x"}\n{"end":true,"rows":1,"files":0}\n';

function show(over: Record<string, unknown> = {}, role = "admin") {
  const client = {
    me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
    getRetention: vi.fn(() => Promise.resolve({ run_log_days: null, index_days: 400, workspace_name: "Acme Ltd" })),
    putRetention: vi.fn((body: unknown) => Promise.resolve(body)),
    exportWorkspace: vi.fn(() => Promise.resolve(new Blob([WHOLE]))),
    deleteWorkspace: vi.fn(() => Promise.resolve()),
    ...over,
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <WorkspaceDataView client={client as unknown as ScfApiClient} />
    </QueryClientProvider>,
  );
  return client;
}

describe("WorkspaceDataView", () => {
  it.each(["member", "viewer"])("tells a %s that an admin does this", async (role) => {
    const client = show({}, role);
    expect(await screen.findByText("An admin does this")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(client.getRetention).not.toHaveBeenCalled();
  });

  it("offers a retry when the person's access or the setting didn't load", async () => {
    const user = userEvent.setup();
    const me = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ user_id: "u", workspace_id: "w", role: "admin" });
    const getRetention = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ run_log_days: 1, index_days: null, workspace_name: "Acme Ltd" });
    show({ me, getRetention });
    await user.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await screen.findByText("The setting didn't load")).toBeInTheDocument();
    expect(screen.getByText("The workspace's name didn't load")).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Try again" })[1]);
    expect(await screen.findByLabelText("Type Acme Ltd to delete it")).toBeInTheDocument();
    expect(await screen.findByText("Now: deleted 1 day after a run finished.")).toBeInTheDocument();
  });

  it("says what an export leaves out, and saves the file", async () => {
    const user = userEvent.setup();
    show();
    const section = await screen.findByRole("region", { name: "Export" });
    expect(section).toHaveTextContent(/left out: chats .* questions people asked .* database/i);
    await user.click(within(section).getByRole("button", { name: "Export workspace" }));
    expect(await within(section).findByText(/export finished/i)).toBeInTheDocument();
    expect(downloadBlob).toHaveBeenCalledWith(expect.any(Blob), "workspace-export.ndjson");
  });

  it.each([
    ["refused", () => Promise.reject(new ApiError(403, "x", { detail: "admin only" })), "admin only"],
    ["cut short", () => Promise.resolve(new Blob(['{"format":"x"}\n'])), "incomplete"],
    ["cut in a line", () => Promise.resolve(new Blob(['{"format":"x"}\n{"tab'])), "incomplete"],
  ])("saves nothing when the export is %s", async (_case, exportWorkspace, reason) => {
    const user = userEvent.setup();
    show({ exportWorkspace });
    await user.click(await screen.findByRole("button", { name: "Export workspace" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(downloadBlob).not.toHaveBeenCalled();
  });

  it("sets the days with the keyboard, keeps the other setting, and clears it again", async () => {
    const user = userEvent.setup();
    const client = show();
    const field = await screen.findByLabelText("Days to keep them");
    await user.type(field, "90{Enter}");
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
    expect(client.putRetention).toHaveBeenLastCalledWith({ run_log_days: 90, index_days: 400 });
    expect(screen.getByText("Now: deleted 90 days after a run finished.")).toBeInTheDocument();

    await user.clear(field);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
    expect(client.putRetention).toHaveBeenLastCalledWith({ run_log_days: null, index_days: 400 });
  });

  it("does not send a number of days the API refuses, and shows a failed save", async () => {
    const user = userEvent.setup();
    const client = show({ putRetention: vi.fn(() => Promise.reject(new Error("offline"))) });
    const field = await screen.findByLabelText("Days to keep them");
    await user.type(field, "0");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(client.putRetention).not.toHaveBeenCalled();
    await user.clear(field);
    await user.type(field, "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved. offline");
  });

  it("deletes only once a name is typed, then says what happens next", async () => {
    const user = userEvent.setup();
    const client = show();
    const section = await screen.findByRole("region", { name: "Delete this workspace" });
    expect(section).toHaveTextContent("This can't be undone.");
    expect(await within(section).findByRole("button", { name: "Delete workspace" })).toBeDisabled();
    await user.type(within(section).getByLabelText("Type Acme Ltd to delete it"), "Acme Ltd{Enter}");
    const status = await within(section).findByRole("status");
    expect(status).toHaveTextContent(/deletion was requested/i);
    expect(status).toHaveFocus();
    expect(client.deleteWorkspace).toHaveBeenCalledWith("Acme Ltd");
    expect(within(section).queryByRole("button")).not.toBeInTheDocument();
  });

  it.each([
    [422, "confirm_name is not the workspace's name", /not this workspace's exact name/],
    [503, "queue_unavailable", /worker can't be reached/],
    [403, "admin only", /nothing was deleted\. admin only/i],
    [
      409,
      { message: "Stop this work first.", workflow_runs: 2, deployments: 1 },
      /stop this work first\..*workflow runs: 2.*deployments: 1/i,
    ],
  ])("explains a deletion refused with %i", async (status, detail, shown) => {
    const user = userEvent.setup();
    show({ deleteWorkspace: vi.fn(() => Promise.reject(new ApiError(status, "x", { detail }))) });
    await user.type(await screen.findByLabelText("Type Acme Ltd to delete it"), "Acme Ltd{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent(shown);
    expect(screen.getByRole("button", { name: "Delete workspace" })).toBeEnabled();
  });

  it("calls the API's routes", async () => {
    const fetchImpl = vi.fn((url: string | URL | Request, init?: RequestInit) => {
      void url;
      void init;
      return Promise.resolve(new Response(WHOLE));
    });
    const client = new ScfApiClient({ baseUrl: "http://api.test", fetch: fetchImpl });
    expect((await client.exportWorkspace()).size).toBe(WHOLE.length);
    await client.getRetention();
    await client.putRetention({ run_log_days: 1, index_days: null });
    await client.deleteWorkspace("Acme");
    expect(fetchImpl.mock.calls.map(([url, init]) => [String(url), init?.method, init?.body])).toEqual(
      [
        ["http://api.test/workspace/export", "GET", undefined],
        ["http://api.test/workspace/retention", "GET", undefined],
        ["http://api.test/workspace/retention", "PUT", '{"run_log_days":1,"index_days":null}'],
        ["http://api.test/workspace/deletion", "POST", '{"confirm_name":"Acme"}'],
      ],
    );
  });
});
