import Link from "next/link";

import { gateMeta } from "@/components/approvals/approval-meta";
import type { ApprovalSummary, TaskDTO } from "@/lib/api/types";

/** What a task's run waits for a person to decide, each linked to its approval. */
export function TaskApprovals({
  task,
  approvals = [],
}: {
  task: TaskDTO;
  approvals?: ApprovalSummary[];
}) {
  return approvals
    .filter((approval) => approval.task_id && approval.task_id === task.id)
    .map((approval) => (
      <p key={approval.id} className="mt-1 text-xs font-normal">
        <Link
          href={`/approvals?id=${approval.id}`}
          className="rounded underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Waits for approval: {gateMeta(approval.gate_type).label}{" "}
          <span className="sr-only">of {task.title}</span>
        </Link>
      </p>
    ));
}
