import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { CommandPaletteProvider } from "@/components/command-palette";
import type { ScfApiClient } from "@/lib/api/client";
import type { TaskDTO } from "@/lib/api/types";

import { BoardView } from "./board-view";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const tasks: TaskDTO[] = [
  { id: "t1", key: "FORGE-1", title: "Build login", status: "backlog" },
  { id: "t2", key: "FORGE-2", title: "Add logout", status: "in_progress" },
];

function makeClient(overrides: Partial<ScfApiClient> = {}): ScfApiClient {
  return {
    listApprovals: vi.fn(() =>
      Promise.resolve([
        { id: "a1", gate_type: "spec", status: "pending", title: "Add logout", task_id: "t2" },
        { id: "a2", gate_type: "deploy", status: "pending", title: "Ship", task_id: null },
      ]),
    ),
    listTasks: vi.fn(() => Promise.resolve(tasks)),
    setTaskStatus: vi.fn((taskId: string, status: string) =>
      Promise.resolve({ id: taskId, title: "x", status } as TaskDTO),
    ),
    createTask: vi.fn((task: TaskDTO) => Promise.resolve(task)),
    ...overrides,
  } as unknown as ScfApiClient;
}

function renderBoard(client: ScfApiClient, initialView: "list" | "board" = "list") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <CommandPaletteProvider>{children}</CommandPaletteProvider>
      </QueryClientProvider>
    );
  }
  return render(
    <BoardView client={client} initialView={initialView} enableRealtime={false} />,
    { wrapper: Wrapper },
  );
}

describe("BoardView", () => {
  it("renders fetched tasks in the list view", async () => {
    renderBoard(makeClient());
    expect(await screen.findByText("Build login")).toBeInTheDocument();
    expect(screen.getByText("Add logout")).toBeInTheDocument();
  });

  it("switches to the kanban view via the toggle", async () => {
    renderBoard(makeClient());
    await screen.findByText("Build login");

    fireEvent.click(screen.getByRole("tab", { name: /board/i }));

    const inProgress = await screen.findByTestId("column-in_progress");
    expect(within(inProgress).getByText("Add logout")).toBeInTheDocument();
  });

  it.each(["list", "board"] as const)(
    "leads from a waiting task to its approval in the %s view, with one request",
    async (view) => {
      const client = makeClient();
      renderBoard(client, view);
      const link = await screen.findByRole("link", {
        name: "Waits for approval: Spec of Add logout",
      });
      expect(link).toHaveAttribute("href", "/approvals?id=a1");
      expect(screen.getAllByRole("link")).toHaveLength(1);
      // The title is no control: there is no task page for it to open.
      expect(screen.queryByRole("button", { name: "Add logout" })).toBeNull();
      expect(client.listApprovals).toHaveBeenCalledTimes(1);
      expect(client.listApprovals).toHaveBeenCalledWith({ status: "pending" });
    },
  );

  it("calls the API to change status when a card is moved", async () => {
    const client = makeClient();
    renderBoard(client, "board");
    await screen.findByTestId("card-t1");

    fireEvent.click(
      within(screen.getByTestId("card-t1")).getByRole("button", {
        name: /move forward/i,
      }),
    );

    await waitFor(() =>
      expect(client.setTaskStatus).toHaveBeenCalledWith("t1", "ready"),
    );
  });
});
