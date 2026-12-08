"use client";

import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ApiError, apiClient, type ScfApiClient } from "@/lib/api/client";
import { useStartRun } from "@/lib/api/hooks";
import { usePmConnections } from "@/lib/api/pm";

/** What each refusal of `POST /agent/runs` means to the person starting the run. */
const REFUSALS: Record<number, string> = {
  403: "You do not have permission to start runs in this workspace.",
  404: "No issue was found for that reference in the chosen tracker.",
  422: "That issue's repository is not connected to this workspace.",
  503: "The run queue is unavailable, so the run was not started. Try again shortly.",
};

export function refusalMessage(error: unknown): string {
  return (
    (error instanceof ApiError && REFUSALS[error.status]) ||
    "The run could not be started. Try again."
  );
}

export interface StartRunDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Called with the new run's id once the API has accepted it. */
  onStarted: (runId: string) => void;
  client?: ScfApiClient;
}

/** Start a run from an issue in a connected tracker; the server re-fetches the issue. */
export function StartRunDialog({
  open,
  onOpenChange,
  onStarted,
  client = apiClient,
}: StartRunDialogProps) {
  const connections = usePmConnections(client);
  const start = useStartRun(client);
  const [connectionId, setConnectionId] = useState("");
  const [issue, setIssue] = useState("");

  const list = connections.data ?? [];
  const chosen = list.find((c) => c.id === connectionId) ?? list[0];

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const key = issue.trim();
    if (!chosen || !key) return;
    start.mutate(`${chosen.provider}:${key}`, {
      onSuccess: (result) => onStarted(result.run_id),
    });
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Start run</DialogTitle>
          <DialogDescription>
            Start an agent run for an issue in a connected tracker.
          </DialogDescription>
        </DialogHeader>
        {connections.isSuccess && list.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No tracker is connected to this workspace. Connect one in
            integrations, then start a run from its issues.
          </p>
        ) : (
          <form onSubmit={submit} className="flex flex-col gap-4">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Tracker</span>
              <select
                value={chosen?.id ?? ""}
                onChange={(event) => setConnectionId(event.target.value)}
                className="rounded-md border border-input bg-background px-3 py-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {list.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name} ({c.provider})
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Issue</span>
              <input
                autoFocus
                value={issue}
                onChange={(event) => setIssue(event.target.value)}
                placeholder={
                  chosen?.provider === "github_issues" ? "owner/repo#42" : "Issue key, e.g. ENG-42"
                }
                className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </label>
            {start.isError ? (
              <p role="alert" className="text-sm text-danger">
                {refusalMessage(start.error)}
              </p>
            ) : null}
            <div className="flex justify-end gap-2">
              <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
                Cancel
              </Button>
              <Button type="submit" disabled={start.isPending || !chosen || !issue.trim()}>
                {start.isPending ? "Starting…" : "Start run"}
              </Button>
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
