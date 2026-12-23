"use client";

import { ExternalLink } from "lucide-react";
import { useEffect, useState } from "react";

import { TONE_BADGE_CLASS, type Tone } from "@/components/run-trace/step-meta";
import type { ScfApiClient } from "@/lib/api/client";
import type { PullRequestBlockedCode, PullRequestStatus } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const STATE: Record<PullRequestStatus["state"], { label: string; tone: Tone }> = {
  draft: { get label() { return t("Draft"); }, tone: "muted" },
  open: { get label() { return t("Open||not closed"); }, tone: "info" },
  merged: { get label() { return t("Merged"); }, tone: "success" },
  closed: { get label() { return t("Closed"); }, tone: "danger" },
};

const BLOCKED: Record<PullRequestBlockedCode, (detail: string | null) => string> = {
  draft: () => t("It is still a draft."),
  checks_failing: (d) => d ? t("Checks are failing: {d}.", { d }) : t("Checks are failing."),
  checks_pending: (d) => d ? t("Checks are still running: {d}.", { d }) : t("Checks are still running."),
  required_check_missing: (d) => d ? t("A required check has not run: {d}.", { d }) : t("A required check has not run."),
  changes_requested: (d) => d ? t("Changes were requested by {d}.", { d }) : t("Changes were requested."),
  needs_approval: (d) => d ? t("It needs more approvals ({d}).", { d: d.replace("/", " of ") }) : t("It needs more approvals."),
  merge_conflict: () => t("It conflicts with its base branch."),
  base_behind: () => t("Its base branch has moved on; it needs updating."),
  scf_gate_held: () => t("An SCF approval for this run is still open."),
  unknown: () => t("GitHub has not yet said whether it can merge."),
};

const REVIEW: Record<string, string> = {
  get APPROVED() { return t("approved"); },
  get CHANGES_REQUESTED() { return t("requested changes"); },
  get COMMENTED() { return t("commented"); },
  get DISMISSED() { return t("dismissed"); },
};

/** What blocks the merge, in plain words; merged and closed say so instead. */
export function blockedText(status: PullRequestStatus): string {
  if (status.state === "merged") return t("Merged.");
  if (status.state === "closed") return t("Closed without merging.");
  const reason = status.blocked_reason;
  return reason ? BLOCKED[reason.code](reason.detail) : t("Nothing blocks merging.");
}

function checksText({ passed, failed, pending, failing }: PullRequestStatus["checks"]): string {
  if (passed + failed + pending === 0) return t("No checks have run.");
  const failedText = failing.length ? t("{failed} failed ({failing})", { failed, failing: failing.join(", ") }) : t("{failed} failed", { failed });
  return t("{passed} passed, {failedText}, {pending} pending", { passed, failedText, pending });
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
      aria-label={t("Pull request status")}
      className="flex flex-col gap-2 rounded-xl border border-border bg-card/40 p-3 text-sm"
    >
      <div className="flex items-center justify-between gap-4">
        <a
          href={url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1 font-medium text-primary underline-offset-4 hover:underline"
        >
          {shownNumber !== undefined ? t("Pull request #{shownNumber}", { shownNumber }) : t("Pull request")}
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
            <dt>{t("Checks")}</dt>
            <dd>{checksText(status.checks)}</dd>
            <dt>{t("Reviews")}</dt>
            <dd>
              {status.reviews.length
                ? status.reviews
                    .map((r) => `${r.reviewer} ${REVIEW[r.state] ?? r.state.toLowerCase()}`)
                    .join(", ")
                : t("No reviews yet.")}
            </dd>
          </dl>
          {status.stale || failed ? (
            <p className="text-xs text-muted-foreground">{t("GitHub could not be reached; this is the last known state.")}</p>
          ) : null}
        </>
      ) : failed ? (
        <p className="text-muted-foreground">{t("The pull request status is unavailable right now.")}</p>
      ) : (
        <p className="text-muted-foreground">{t("Loading the pull request status…")}</p>
      )}
    </section>
  );
}
