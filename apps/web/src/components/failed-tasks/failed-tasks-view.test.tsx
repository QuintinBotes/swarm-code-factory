import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type { FailedTask } from "@/lib/api/types";

import { FailedTasksView } from "./failed-tasks-view";

function task(over: Partial<FailedTask> = {}): FailedTask {
  return {
    id: "f1",
    task_name: "scf.pm.resume_dispatch",
    arguments: { args: ["w1"], kwargs: {} },
    error: "ConnectionError: x",
    failures: 3,
    first_failed_at: "2026-12-20T10:00:00Z",
    last_failed_at: "2026-12-20T11:00:00Z",
    state: "open",
    resolved_at: null,
    retry_refused: null,
    ...over,
  };
}

function show(over: Record<string, unknown>) {
  const client = over as unknown as ScfApiClient;
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FailedTasksView client={client} />
    </QueryClientProvider>,
  );
}

describe("FailedTasksView", () => {
  it("retries only after a second click, then reloads", async () => {
    const user = userEvent.setup();
    const listFailedTasks = vi.fn().mockResolvedValueOnce([task()]).mockResolvedValue([]);
    const retryFailedTask = vi.fn(() => Promise.resolve(task({ state: "retried" })));
    show({ listFailedTasks, retryFailedTask });

    const card = await screen.findByRole("listitem");
    expect(within(card).getByText(/failed 3 times/i)).toBeInTheDocument();
    await user.click(within(card).getByRole("button", { name: /^retry/i }));
    expect(retryFailedTask).not.toHaveBeenCalled();
    await user.click(within(card).getByRole("button", { name: /confirm retry/i }));
    expect(retryFailedTask).toHaveBeenCalledWith("f1");
    expect(await screen.findByText("No failed tasks")).toBeInTheDocument();
  });

  it("offers only a discard for a task that can't be retried", async () => {
    const user = userEvent.setup();
    const discardFailedTask = vi.fn(() => Promise.reject(new ApiError(409, "gone", null)));
    show({
      listFailedTasks: vi.fn(() => Promise.resolve([task({ retry_refused: "Start a new run." })])),
      discardFailedTask,
    });
    expect(await screen.findByText(/start a new run/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^discard/i }));
    await user.click(screen.getByRole("button", { name: /confirm discard/i }));
    await waitFor(() => expect(discardFailedTask).toHaveBeenCalledWith("f1"));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });
});
