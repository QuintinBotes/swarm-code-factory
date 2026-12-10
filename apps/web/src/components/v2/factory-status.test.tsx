import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Toaster } from "@/components/ui/toast";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type { FactoryPause, FactoryStatus as Status } from "@/lib/api/types";

import { FactoryStatus } from "./factory-status";

const running: Status = {
  paused: false,
  kill_switch: false,
  autonomy_disabled: false,
  pauses: [],
};

function paused(scope: FactoryPause["scope"]): Status {
  return {
    ...running,
    paused: true,
    pauses: [
      {
        scope,
        repository_id: null,
        covers: "this workspace",
        reason: "bad deploy",
        paused_by: "user:1",
        paused_at: "2026-12-10T08:00:00Z",
        cancel_in_flight: false,
      },
    ],
  };
}

function renderStatus(status: Status | Error, role = "admin") {
  const client = {
    me: vi.fn(() => Promise.resolve({ user_id: "u1", workspace_id: "w1", role })),
    factoryStatus: vi.fn(() =>
      status instanceof Error ? Promise.reject(status) : Promise.resolve(status),
    ),
    pauseFactory: vi.fn(() => Promise.resolve(paused("workspace"))),
    resumeFactory: vi.fn(() => Promise.resolve(running)),
  };
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FactoryStatus client={client as unknown as ScfApiClient} />
      <Toaster />
    </QueryClientProvider>,
  );
  return client;
}

describe("FactoryStatus", () => {
  it("pauses the factory for a reason", async () => {
    const client = renderStatus(running);
    expect(await screen.findByTestId("factory-status")).toHaveTextContent("Running");

    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    const confirm = screen.getByRole("button", { name: "Pause the factory" });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "  " } });
    expect(confirm).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "bad deploy" } });
    fireEvent.click(confirm);

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(client.pauseFactory).toHaveBeenCalledWith("bad deploy");
    expect(screen.getByTestId("factory-status")).toHaveTextContent("Paused");
    expect(screen.getByTitle("this workspace: bad deploy")).toBeInTheDocument();
  });

  it.each([
    ["workspace", false],
    ["every_workspace", true],
  ] as const)("resumes a pause of %s", async (scope, everywhere) => {
    const client = renderStatus(paused(scope));
    fireEvent.click(await screen.findByRole("button", { name: "Resume" }));
    await screen.findByText("Running");
    expect(client.resumeFactory).toHaveBeenCalledWith({ everywhere });
  });

  it("still offers the pause while only a repository is paused", async () => {
    renderStatus(paused("repository"));
    expect(await screen.findByTestId("factory-status")).toHaveTextContent("Partly paused");
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
  });

  it("says so when the factory could not be paused", async () => {
    const client = renderStatus(running);
    client.pauseFactory.mockRejectedValueOnce(new ApiError(500, "down", null));
    fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "bad deploy" } });
    fireEvent.click(screen.getByRole("button", { name: "Pause the factory" }));
    expect(await screen.findByText("Could not pause the factory.")).toBeInTheDocument();
    expect(screen.getByLabelText("Reason")).toHaveValue("bad deploy");
  });

  it("shows a member the status without the button", async () => {
    renderStatus(running, "member");
    expect(await screen.findByTestId("factory-status")).toHaveTextContent("Running");
    expect(screen.queryByRole("button", { name: "Pause" })).not.toBeInTheDocument();
  });

  it("shows nothing on an API without the pause", async () => {
    const client = renderStatus(new ApiError(404, "not found", null));
    await waitFor(() => expect(client.factoryStatus).toHaveBeenCalled());
    expect(screen.queryByTestId("factory-status")).not.toBeInTheDocument();
  });
});
