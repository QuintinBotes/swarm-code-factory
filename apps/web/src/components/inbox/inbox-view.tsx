"use client";

import Link from "next/link";
import { Inbox } from "lucide-react";

import { relativeTime } from "@/components/approvals/format";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "@/components/ui/toast";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useInbox, useSetInboxItemState } from "@/lib/api/inbox";
import type { ExceptionReason, InboxItem } from "@/lib/api/types";

/** Each reason's heading, in the order the page groups them: the urgent first. */
const REASON_LABELS: Record<ExceptionReason, string> = {
  kill_switch: "Factory stopped",
  fuse_tripped: "Autonomy withdrawn",
  benchmark_regression: "Benchmark regressions",
  task_failed: "Failed background tasks",
  canary_restore_failed: "Failed canary restores",
  security_finding: "Security findings",
  factory_paused: "Factory paused",
  approval: "Approvals",
  deploy_approval: "Deployments",
  held_action: "Held actions",
  approval_expired: "Expired approvals",
  changes_requested: "Changes requested",
  spec_question: "Spec questions",
  spec_fact_changed: "Facts changed since a spec was approved",
  spec_facts_unrecorded: "Facts behind an approval not recorded yet",
  needs_human_input: "Runs needing input",
  reviewer_unavailable: "No independent reviewer",
  red_team_not_run: "Red team not run",
  could_not_verify: "Could not be verified",
  tests_weakened: "Tests weakened",
  out_of_scope: "Outside the scope",
  no_tests_command: "No tests command",
  unproven: "Not proven",
  merge_conflict: "Merge conflicts",
  policy_denied: "Denied by policy",
  retry_limit: "Retries used up",
  revision_limit: "Revisions used up",
  repair_limit: "Repairs used up",
  run_limit: "Run limits reached",
  spend_cap: "Spend caps reached",
  not_ready: "Not ready to run",
  run_failed: "Failed runs",
  incident: "Incidents",
  autonomy_proposal: "Autonomy promotions to confirm",
  world_review: "Knowledge to review",
  world_alert: "Knowledge that stopped coming in",
};

export const INBOX_REASONS = Object.entries(REASON_LABELS) as [
  ExceptionReason,
  string,
][];

export interface InboxViewProps {
  client?: ScfApiClient;
}

/**
 * The inbox (#389): everything in the workspace waiting on the member, grouped
 * by why it needs a person (#625), each with how long it has waited and a link to act. Hiding a row
 * decides nothing (#726): the item keeps waiting, and one that waits on a person
 * stays counted and reachable below the rest.
 */
export function InboxView({ client = apiClient }: InboxViewProps) {
  const query = useInbox(client);
  const mark = useSetInboxItemState(client);

  if (query.isPending) {
    return <Skeleton className="h-40 w-full" />;
  }
  if (query.isError) {
    return (
      <ErrorState
        title="Could not load the inbox"
        description={query.error.message}
      />
    );
  }
  const unhide = (item: InboxItem) =>
    mark
      .mutateAsync({ itemId: item.id, state: "open" })
      .catch(() => toast.error(`Could not put “${item.title}” back.`));
  const hide = (item: InboxItem) =>
    mark.mutateAsync({ itemId: item.id, state: "dismissed" }).then(
      () =>
        toast(
          waitsOnPerson(item)
            ? `Hidden, not decided: “${item.title}” is still waiting.`
            : `Hidden: “${item.title}”.`,
          "info",
          10_000,
          { label: "Undo", onClick: () => unhide(item) },
        ),
      () => toast.error(`Could not hide “${item.title}”.`),
    );

  const items = query.data.filter((item) => item.state === "open");
  const hidden = query.data.filter(
    (item) => item.state !== "open" && waitsOnPerson(item),
  );
  if (items.length === 0 && hidden.length === 0) {
    return (
      <EmptyState
        data-testid="inbox-empty"
        icon={<Inbox aria-hidden />}
        title="Nothing is waiting on you"
        description="Approvals, parked or failed runs and pull requests with changes requested appear here."
      />
    );
  }
  return (
    <div data-testid="inbox" className="flex flex-col gap-6">
      {items.length === 0 ? (
        <EmptyState
          icon={<Inbox aria-hidden />}
          title="Everything still waiting on you is hidden"
          description="Hiding an item decides nothing. What you hid is listed below."
        />
      ) : null}
      {INBOX_REASONS.map(([reason, label]) => {
        const group = items.filter((item) => item.exception === reason);
        if (group.length === 0) {
          return null;
        }
        return (
          <section
            key={reason}
            aria-label={label}
            className="flex flex-col gap-2"
          >
            <h2 className="text-sm font-semibold text-foreground">
              {label}{" "}
              <span className="text-muted-foreground">({group.length})</span>
            </h2>
            <ul className="flex flex-col gap-1">
              {group.map((item) => (
                <InboxRow
                  key={item.id}
                  item={item}
                  toggle="Hide"
                  onToggle={() => void hide(item)}
                />
              ))}
            </ul>
          </section>
        );
      })}
      {hidden.length > 0 ? (
        <details data-testid="inbox-hidden" open={items.length === 0}>
          <summary className="cursor-pointer text-sm font-semibold text-muted-foreground">
            {hidden.length} hidden, still waiting
          </summary>
          <ul className="mt-2 flex flex-col gap-1">
            {hidden.map((item) => (
              <InboxRow
                key={item.id}
                item={item}
                toggle="Show again"
                onToggle={() => void unhide(item)}
              />
            ))}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

/** A failed run has ended and a page is news; anything else goes on waiting until someone acts. */
export function waitsOnPerson(item: InboxItem): boolean {
  return item.kind !== "run_failed" && item.kind !== "page";
}

function InboxRow({
  item,
  toggle,
  onToggle,
}: {
  item: InboxItem;
  /** What the row's button does to it, in the member's own inbox only. */
  toggle: "Hide" | "Show again";
  onToggle: () => void;
}) {
  return (
    <li
      data-testid={`inbox-item-${item.id}`}
      className="flex items-center gap-3 rounded-md border px-3 py-2"
    >
      <span className="flex min-w-0 flex-1 flex-col">
        <Link
          href={item.link}
          className="truncate text-sm font-medium hover:underline"
        >
          {item.title}
        </Link>
        <span className="truncate text-xs text-muted-foreground">
          {item.reason} · waiting since {relativeTime(item.waiting_since)}
        </span>
      </span>
      {item.kind === "approval" ? (
        <Button asChild size="sm">
          <Link
            href={item.link}
            aria-label={`Review and decide: ${item.title}`}
          >
            Review and decide
          </Link>
        </Button>
      ) : null}
      <Button
        size="sm"
        variant="ghost"
        aria-label={`${toggle}: ${item.title}`}
        onClick={onToggle}
      >
        {toggle}
      </Button>
    </li>
  );
}
