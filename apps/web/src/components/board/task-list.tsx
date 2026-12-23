"use client";

import { useCallback, useState, type KeyboardEvent } from "react";

import { EmptyState } from "@/components/ui/empty-state";
import type { ApprovalSummary, TaskDTO } from "@/lib/api/types";
import {
  PRIORITY_LABELS,
  STATUS_LABELS,
  statusOf,
} from "@/lib/board/status";
import { rich, t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { TaskApprovals } from "./task-approvals";

export interface TaskListProps {
  tasks: TaskDTO[];
  /** The pending approvals; a row links to those of its task. */
  approvals?: ApprovalSummary[];
}

/**
 * Keyboard-first list view.
 *
 * The wrapper is focusable and owns selection: ArrowDown/`j` and ArrowUp/`k`
 * move the highlight; Tab reaches the links in the rows (spec: "Full keyboard
 * navigation, no mouse required").
 */
export function TaskList({ tasks, approvals }: TaskListProps) {
  const [selected, setSelected] = useState(-1);

  const move = useCallback(
    (delta: number) => {
      setSelected((current) => {
        if (tasks.length === 0) {
          return -1;
        }
        const start = current < 0 ? (delta > 0 ? -1 : 0) : current;
        const next = Math.min(Math.max(start + delta, 0), tasks.length - 1);
        return next;
      });
    },
    [tasks.length],
  );

  const onKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      switch (event.key) {
        case "ArrowDown":
        case "j":
          event.preventDefault();
          move(1);
          break;
        case "ArrowUp":
        case "k":
          event.preventDefault();
          move(-1);
          break;
        default:
          break;
      }
    },
    [move],
  );

  if (tasks.length === 0) {
    return (
      <EmptyState
        data-testid="task-list"
        title={t("No tasks yet")}
        description={
          <>
            {rich(
              "Use the New task button above, or press {kbd}, to add the first one.",
              { kbd: <kbd className="font-mono">⌘K</kbd> },
            )}
          </>
        }
      />
    );
  }

  return (
    <div
      data-testid="task-list"
      role="grid"
      aria-label={t("Tasks")}
      tabIndex={0}
      onKeyDown={onKeyDown}
      className="overflow-hidden rounded-md border border-border outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <table className="w-full border-collapse text-sm">
        <thead className="bg-muted/50 text-left text-xs uppercase text-muted-foreground">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">
              {t("Key||task")}
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              {t("Title")}
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              {t("Status")}
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              {t("Priority")}
            </th>
          </tr>
        </thead>
        <tbody>
          {tasks.map((task, index) => {
            const isSelected = index === selected;
            return (
              <tr
                key={task.id ?? index}
                data-testid={`task-row-${task.id ?? index}`}
                aria-selected={isSelected}
                onClick={() => setSelected(index)}
                className={cn(
                  "border-t border-border transition-colors hover:bg-accent/50",
                  isSelected && "bg-accent text-accent-foreground",
                )}
              >
                <td className="px-3 py-2 font-mono text-xs text-muted-foreground">
                  {task.key ?? "—"}
                </td>
                <td className="px-3 py-2 font-medium">
                  {task.title}
                  <TaskApprovals task={task} approvals={approvals} />
                </td>
                <td className="px-3 py-2">
                  <span className="inline-flex items-center rounded-full border border-border px-2 py-0.5 text-xs">
                    {STATUS_LABELS[statusOf(task)]}
                  </span>
                </td>
                <td className="px-3 py-2 text-xs text-muted-foreground">
                  {task.priority ? PRIORITY_LABELS[task.priority] : "—"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
