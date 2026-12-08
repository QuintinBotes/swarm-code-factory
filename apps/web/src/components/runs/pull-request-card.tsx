"use client";

import { ExternalLink } from "lucide-react";
import { useEffect, useState } from "react";

import { TONE_BADGE_CLASS, type Tone } from "@/components/run-trace/step-meta";
import type { ScfApiClient } from "@/lib/api/client";
import type { PullRequestBlockedCode, PullRequestStatus } from "@/lib/api/types";
import { cn } from "@/lib/utils";

const STATE: Record<PullRequestStatus["state"], { label: string; tone: Tone }> = {
  draft: { label: "Draft", tone: "muted" },
  open: { label: "Open", tone: "info" },
  merged: { label: "Merged", tone: "success" },
  closed: { label: "Closed", tone: "danger" },
};

const BLOCKED: Record<PullRequestBlockedCode, (detail: string | null) => string> = {
  draft: () => "It is still a draft.",
  checks_failing: (d) => `Checks are failing${d ? `: ${d}` : ""}.`,
  checks_pending: (d) => `Checks are still running${d ? `: ${d}` : ""}.`,
  required_check_missing: (d) => `A required check has not run${d ? `: ${d}` : ""}.`,
  changes_requested: (d) => `Changes were requested${d ? ` by ${d}` : ""}.`,
  needs_approval: (d) => `It needs more approvals${d ? ` (${d.replace("/", " of ")})` : ""}.`,
  merge_conflict: () => "It conflicts with its base branch.",
  base_behind: () => "Its base branch has moved on; it needs updating.",
  scf_gate_held: () => "An SCF approval for this run is still open.",
  unknown: () => "GitHub has not yet said whether it can merge.",
};

const REVIEW: Record<string, string> = {
  APPROVED: "approved",
  CHANGES_REQUESTED: "requested changes",
  COMMENTED: "commented",
  DISMISSED: "dismissed",
};

/** What blocks the merge, in plain words; merged and closed say so instead. */
export function blockedText(status: PullRequestStatus): string {
  if (status.state === "merged") return "Merged.";
  if (status.state === "closed") return "Closed without merging.";
  const reason = status.blocked_reason;
  return reason ? BLOCKED[reason.code](reason.detail) : "Nothing blocks merging.";
}

function checksText({ passed, failed, pending, failing }: PullRequestStatus["checks"]): string {
  if (passed + failed + pending === 0) return "No checks have run.";
  const failedText = failing.length ? `${failed} failed (${failing.join(", ")})` : `${failed} failed`;
  return `${passed} passed, ${failedText}, ${pending} pending`;
}

/**
 * The run's pull request: its state, checks, reviews and the first thing that blocks
 * its merge. Re-read whenever `refresh` changes (the run's latest event).
 */
export function PullRequestCard({
  runId,
  client,
  url,
  number,
  refresh,
}: {
  runId: string;
  client: ScfApiClient;
  /** From the run's `artifact.created` event, so the link shows before the status loads. */
  url: string;
  number?: number;
  refresh: number;
}) {
  const [status, setStatus] = useState<PullRequestStatus | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let current = true;
    client.getRunPullRequest(runId).then(
      (next) => {
        if (!current) return;
        setStatus(next);
        setFailed(false);
      },
      () => {
        if (current) setFailed(true);
      },
    );
    return () => {
      current = false;
    };
  }, [client, runId, refresh]);

  const state = status ? STATE[status.state] : null;
  const shownNumber = status?.number ?? number;

  return (
    <section
      aria-label="Pull request status"
      className="flex flex-col gap-2 rounded-xl border border-border bg-card/40 p-3 text-sm"
    >
      <div className="flex items-center justify-between gap-4">
        <a
          href={url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1 font-medium text-primary underline-offset-4 hover:underline"
        >
          Pull request{shownNumber !== undefined ? ` #${shownNumber}` : ""}
          <ExternalLink aria-hidden className="h-3.5 w-3.5" />
        </a>
        {state ? (
          <span
            className={cn(
              "rounded-full border px-2 py-0.5 text-[11px] font-medium uppercase tracking-wide",
              TONE_BADGE_CLASS[state.tone],
            )}
          >
            {state.label}
          </span>
        ) : null}
      </div>
      {status ? (
        <>
          <p className="font-medium">{blockedText(status)}</p>
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-muted-foreground">
            <dt>Checks</dt>
            <dd>{checksText(status.checks)}</dd>
            <dt>Reviews</dt>
            <dd>
              {status.reviews.length
                ? status.reviews
                    .map((r) => `${r.reviewer} ${REVIEW[r.state] ?? r.state.toLowerCase()}`)
                    .join(", ")
                : "No reviews yet."}
            </dd>
          </dl>
          {status.stale || failed ? (
            <p className="text-xs text-muted-foreground">GitHub could not be reached; this is the last known state.</p>
          ) : null}
        </>
      ) : failed ? (
        <p className="text-muted-foreground">The pull request status is unavailable right now.</p>
      ) : (
        <p className="text-muted-foreground">Loading the pull request status…</p>
      )}
    </section>
  );
}
