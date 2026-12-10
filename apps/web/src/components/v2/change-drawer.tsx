"use client";

import { CheckCircle2, MinusCircle, XCircle } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import type { ReactNode } from "react";

import { humanizeKey, relativeTime } from "@/components/approvals/format";
import { formatDuration } from "@/components/observability/observability-metrics";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { RunEvidence, StationVisit } from "@/lib/api/types";
import { useRunEvidence, useRunStations } from "@/lib/api/workflow-runs";

/** Opens a run's change on the /v2 screen the link is on. */
export function changeHref(workflowRunId: string): string {
  return `?change=${encodeURIComponent(workflowRunId)}`;
}

/** Everything about one change (#621), over whichever /v2 screen names it in its address. */
export function ChangeDrawer({ client = apiClient }: { client?: ScfApiClient }) {
  const runId = useSearchParams().get("change");
  const pathname = usePathname();
  const router = useRouter();
  return (
    <Dialog
      open={runId !== null}
      onOpenChange={(open) => {
        if (!open) router.push(pathname, { scroll: false });
      }}
    >
      <DialogContent className="left-auto right-0 top-0 flex h-full max-h-screen w-full max-w-xl translate-x-0 translate-y-0 flex-col gap-5 overflow-y-auto rounded-none border-l sm:rounded-none">
        {runId === null ? null : <Change runId={runId} client={client} />}
      </DialogContent>
    </Dialog>
  );
}

function Change({ runId, client }: { runId: string; client: ScfApiClient }) {
  const evidence = useRunEvidence(runId, client);
  const stations = useRunStations(runId, client);
  const data = evidence.data;
  return (
    <>
      <div className="pr-6">
        <DialogTitle className="break-words">{data?.title ?? "Change"}</DialogTitle>
        <DialogDescription className="mt-1">
          {data?.head_commit ? (
            <>
              Commit <code>{data.head_commit.slice(0, 8)}</code>
            </>
          ) : (
            "No commit yet"
          )}
        </DialogDescription>
      </div>
      {evidence.isPending ? (
        <Skeleton className="h-40 w-full" />
      ) : evidence.isError ? (
        <ErrorState
          title="Could not load this change"
          description={evidence.error.message}
          onRetry={() => void evidence.refetch()}
        />
      ) : (
        <Marks evidence={evidence.data} />
      )}
      <section aria-label="Timeline" className="flex flex-col gap-2">
        <h3 className="text-sm font-semibold">Timeline</h3>
        {stations.isPending ? (
          <Skeleton className="h-16 w-full" />
        ) : stations.isError ? (
          <p className="text-sm text-muted-foreground">Could not load the timeline.</p>
        ) : stations.data.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            This run recorded no station visits.
          </p>
        ) : (
          <ol className="flex flex-col gap-2 border-l border-border pl-4">
            {stations.data.map((visit) => (
              <Visit key={visit.id} visit={visit} />
            ))}
          </ol>
        )}
      </section>
      {data?.agent_run_id ? (
        <Button asChild variant="outline" className="self-start">
          <Link href={`/runs/${encodeURIComponent(data.agent_run_id)}`}>Open the trace</Link>
        </Button>
      ) : null}
    </>
  );
}

const GOOD = ["proven", "passed", "approve", "survived"];
const BAD = ["unproven", "failed", "request_changes", "blocked"];

/** The five trust marks: short, with their evidence one click away. */
function Marks({ evidence }: { evidence: RunEvidence }) {
  const { criteria, checks, review, red_team: redTeam, risk } = evidence;
  return (
    <div>
      <Mark
        name="Criteria"
        verdict={criteria.verdict}
        summary={
          criteria.proven === null ? undefined : `${criteria.proven} of ${criteria.total} proven`
        }
      >
        {criteria.proven === null
          ? `${criteria.total ?? 0} declared. No proof is recorded for this commit.`
          : `Tests prove ${criteria.proven} of ${criteria.total} criteria on this commit.`}
      </Mark>
      <Mark
        name="Checks"
        verdict={checks.verdict}
        summary={
          checks.passed === null ? undefined : `${checks.passed} of ${checks.total} passed`
        }
      >
        <ul>
          {checks.checks.map((check) => (
            <li key={check.name}>
              {check.name}: {check.passed ? "passed" : "failed"}
            </li>
          ))}
          <li>Continuous integration: {humanizeKey(checks.ci).toLowerCase()}</li>
        </ul>
      </Mark>
      <Mark name="Review" verdict={review.verdict}>
        Built by model family {review.builder_family}, reviewed by {review.reviewer_family}.
        {review.reason ? ` Reason: ${review.reason}.` : null}
      </Mark>
      <Mark name="Adversary" verdict={redTeam.verdict}>
        {redTeam.reason ?? "No reason recorded."}
      </Mark>
      <Mark name="Risk" verdict={risk.risk_class}>
        {risk.reasons.length > 0 ? risk.reasons.join(", ") : "No reason recorded."}
      </Mark>
      <p className="mt-3 break-words text-xs text-muted-foreground">
        {evidence.attestation_id ? (
          <>
            Attestation <code>{evidence.attestation_id}</code>
          </>
        ) : (
          "Not attested"
        )}
      </p>
    </div>
  );
}

function Mark({
  name,
  verdict,
  summary = humanizeKey(verdict),
  children,
}: {
  name: string;
  verdict: string;
  summary?: string;
  children: ReactNode;
}) {
  const [Icon, color] = GOOD.includes(verdict)
    ? [CheckCircle2, "text-success"]
    : BAD.includes(verdict)
      ? [XCircle, "text-danger"]
      : [MinusCircle, "text-muted-foreground"];
  return (
    <details className="border-b border-border">
      <summary className="flex cursor-pointer items-center gap-2 py-2 text-sm hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
        <Icon aria-hidden className={`h-4 w-4 shrink-0 ${color}`} />
        <span className="font-medium">{name}</span>
        <span className="ml-auto text-muted-foreground">{summary}</span>
      </summary>
      <div className="break-words pb-3 pl-6 text-sm text-muted-foreground">{children}</div>
    </details>
  );
}

function Visit({ visit }: { visit: StationVisit }) {
  const seconds = visit.finished_at
    ? (Date.parse(visit.finished_at) - Date.parse(visit.started_at)) / 1000
    : null;
  return (
    <li className="text-sm">
      <span className="font-medium">{humanizeKey(visit.state)}</span>
      {visit.visit > 1 ? ` (visit ${visit.visit})` : null}:{" "}
      {humanizeKey(visit.outcome ?? visit.status).toLowerCase()}
      <span className="block text-xs text-muted-foreground">
        <time dateTime={visit.started_at}>{relativeTime(visit.started_at)}</time>
        {seconds === null ? null : `, took ${formatDuration(seconds)}`}
      </span>
      {visit.error_message ? (
        <span className="block break-words text-xs text-danger">{visit.error_message}</span>
      ) : null}
    </li>
  );
}
