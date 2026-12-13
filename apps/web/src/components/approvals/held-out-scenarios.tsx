"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { approvalKeys } from "@/lib/api/approvals";
import type { HeldOutScenario } from "@/lib/api/types";

/** Where the decision bar's "Decide them" link leads. */
export const HELD_OUT_SECTION_ID = "held-out-scenarios";

function refusal(error: Error): string {
  const detail =
    error instanceof ApiError ? (error.body as { detail?: unknown } | null)?.detail : null;
  return typeof detail === "string"
    ? `Couldn't record the decision: ${detail}.`
    : "Couldn't record the decision. Please try again.";
}

export interface HeldOutScenariosProps {
  approvalId: string;
  /** The scenarios the API refused the approval over. */
  scenarioIds: string[];
  client: ScfApiClient;
}

/** The held-out scenarios a spec gate waits on, each decided here (#822). */
export function HeldOutScenarios({ approvalId, scenarioIds, client }: HeldOutScenariosProps) {
  const queryClient = useQueryClient();
  const queryKey = approvalKeys.heldOut(approvalId);
  const scenarios = useQuery({
    queryKey,
    queryFn: async () => {
      const { task_id } = await client.getApproval(approvalId);
      return task_id ? client.listHeldOutScenarios(task_id) : [];
    },
  });
  const decide = useMutation({
    mutationFn: (v: { scenario: HeldOutScenario; decision: "approve" | "reject" }) =>
      client.decideHeldOutScenario(v.scenario.task_id, v.scenario.id, v.decision),
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  });
  const open = scenarios.data?.filter(
    (s) => s.state === "draft" && scenarioIds.includes(s.id),
  );

  return (
    <section
      id={HELD_OUT_SECTION_ID}
      aria-label="Held-out scenarios"
      className="scroll-mt-4 border-t border-border px-6 py-5"
    >
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Held-out scenarios
      </h3>
      {scenarios.isError ? (
        <p role="alert" className="mt-2 text-sm text-danger">
          Couldn&apos;t load the held-out scenarios. You need write access to decide them.
        </p>
      ) : open === undefined ? (
        <p className="mt-2 text-sm text-muted-foreground">Loading…</p>
      ) : open.length === 0 ? (
        <p role="status" className="mt-2 text-sm text-foreground">
          All of them are decided. You can approve the gate now.
        </p>
      ) : (
        <>
          <p className="mt-2 text-sm text-muted-foreground">
            Tests the building agent never sees. Approved ones run on its change; rejected ones
            never run.
          </p>
          <ul className="mt-3 flex flex-col gap-3">
            {open.map((scenario) => (
              <li key={scenario.id} className="rounded-md border border-border p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-sm font-medium">{scenario.title}</span>
                  <span className="flex gap-2">
                    {(["approve", "reject"] as const).map((decision) => (
                      <Button
                        key={decision}
                        size="sm"
                        variant="outline"
                        disabled={decide.isPending}
                        aria-label={`${decision === "approve" ? "Approve" : "Reject"} scenario: ${scenario.title}`}
                        onClick={() => decide.mutate({ scenario, decision })}
                      >
                        {decision === "approve" ? "Approve scenario" : "Reject scenario"}
                      </Button>
                    ))}
                  </span>
                </div>
                <details className="mt-2 text-xs">
                  <summary className="cursor-pointer text-muted-foreground">
                    What it runs
                  </summary>
                  <pre className="mt-2 overflow-x-auto rounded bg-muted p-2">{scenario.command}</pre>
                  {scenario.files.map((file) => (
                    <div key={file.path} className="mt-2">
                      <p className="font-mono text-muted-foreground">{file.path}</p>
                      <pre className="mt-1 max-h-64 overflow-auto rounded bg-muted p-2">
                        {file.content}
                      </pre>
                    </div>
                  ))}
                </details>
              </li>
            ))}
          </ul>
        </>
      )}
      {decide.error ? (
        <p role="alert" className="mt-2 text-xs font-medium text-danger">
          {refusal(decide.error)}
        </p>
      ) : null}
    </section>
  );
}
