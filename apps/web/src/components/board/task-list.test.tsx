import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { ApprovalSummary, TaskDTO } from "@/lib/api/types";
import { TaskList } from "./task-list";

const tasks: TaskDTO[] = [
  {
    id: "t1",
    key: "FORGE-1",
    title: "Build login",
    status: "backlog",
    priority: "high",
  },
  {
    id: "t2",
    key: "FORGE-2",
    title: "Add logout",
    status: "in_progress",
    priority: "medium",
  },
  {
    id: "t3",
    key: "FORGE-3",
    title: "Fix crash",
    status: "done",
    priority: "urgent",
  },
];

describe("TaskList", () => {
  it("renders a row per task with its title, key and status", () => {
    render(<TaskList tasks={tasks} />);
    expect(screen.getByText("Build login")).toBeInTheDocument();
    expect(screen.getByText("Add logout")).toBeInTheDocument();
    expect(screen.getByText("FORGE-1")).toBeInTheDocument();

    const row = screen.getByTestId("task-row-t2");
    expect(within(row).getByText("In progress")).toBeInTheDocument();
  });

  it("shows an empty state when there are no tasks", () => {
    render(<TaskList tasks={[]} />);
    expect(screen.getByText(/no tasks/i)).toBeInTheDocument();
  });

  it("supports keyboard navigation (j/k and arrows) to move the selection", () => {
    render(<TaskList tasks={tasks} />);
    const grid = screen.getByTestId("task-list");

    // No selection initially.
    expect(screen.getByTestId("task-row-t1")).toHaveAttribute(
      "aria-selected",
      "false",
    );

    fireEvent.keyDown(grid, { key: "ArrowDown" });
    expect(screen.getByTestId("task-row-t1")).toHaveAttribute(
      "aria-selected",
      "true",
    );

    fireEvent.keyDown(grid, { key: "j" });
    expect(screen.getByTestId("task-row-t2")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("task-row-t1")).toHaveAttribute(
      "aria-selected",
      "false",
    );

    fireEvent.keyDown(grid, { key: "k" });
    expect(screen.getByTestId("task-row-t1")).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("links a row to the approval its run waits for, and leaves Enter to the link", () => {
    const approval: ApprovalSummary = {
      id: "a1",
      gate_type: "spec",
      status: "pending",
      title: "Add logout",
      task_id: "t2",
    };
    render(<TaskList tasks={tasks} approvals={[approval]} />);
    const link = screen.getByRole("link", { name: "Waits for approval: Spec of Add logout" });
    expect(screen.getByTestId("task-row-t2")).toContainElement(link);
    expect(link).toHaveAttribute("href", "/approvals?id=a1");
    expect(screen.getAllByRole("link")).toHaveLength(1);

    fireEvent.keyDown(screen.getByTestId("task-list"), { key: "j" });
    expect(fireEvent.keyDown(link, { key: "Enter" })).toBe(true);
  });
});
