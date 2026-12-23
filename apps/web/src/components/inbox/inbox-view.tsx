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
import { t } from "@/lib/i18n";

/** Each reason's heading, in the order the page groups them: the urgent first. */
const REASON_LABELS: Record<ExceptionReason, string> = {
  get kill_switch() { return t("Factory stopped"); },
  get fuse_tripped() { return t("Autonomy withdrawn"); },
  get benchmark_regression() { return t("Benchmark regressions"); },
  get task_failed() { return t("Failed background tasks"); },
  get canary_restore_failed() { return t("Failed canary restores"); },
  get security_finding() { return t("Security findings"); },
  get factory_paused() { return t("Factory paused"); },
  get approval() { return t("Approvals"); },
  get deploy_approval() { return t("Deployments"); },
  get held_action() { return t("Held actions"); },
  get approval_expired() { return t("Expired approvals"); },
  get changes_requested() { return t("Changes requested"); },
  get spec_question() { return t("Spec questions"); },
  get spec_fact_changed() { return t("Facts changed since a spec was approved"); },
  get spec_facts_unrecorded() { return t("Facts behind an approval not recorded yet"); },
  get needs_human_input() { return t("Runs needing input"); },
  get reviewer_unavailable() { return t("No independent reviewer"); },
  get red_team_not_run() { return t("Red team not run"); },
  get could_not_verify() { return t("Could not be verified"); },
  get tests_weakened() { return t("Tests weakened"); },
  get out_of_scope() { return t("Outside the scope"); },
  get no_tests_command() { return t("No tests command"); },
  get unproven() { return t("Not proven"); },
  get merge_conflict() { return t("Merge conflicts"); },
  get policy_denied() { return t("Denied by policy"); },
  get retry_limit() { return t("Retries used up"); },
  get revision_limit() { return t("Revisions used up"); },
  get repair_limit() { return t("Repairs used up"); },
  get run_limit() { return t("Run limits reached"); },
  get spend_cap() { return t("Spend caps reached"); },
  get not_ready() { return t("Not ready to run"); },
  get run_failed() { return t("Failed runs"); },
  get incident() { return t("Incidents"); },
  get autonomy_proposal() { return t("Autonomy promotions to confirm"); },
  get world_review() { return t("Knowledge to review"); },
  get world_alert() { return t("Knowledge that stopped coming in"); },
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
        title={t("Could not load the inbox")}
        description={query.error.message}
      />
    );
  }
  const unhide = (item: InboxItem) =>
    mark
      .mutateAsync({ itemId: item.id, state: "open" })
      .catch(() => toast.error(t("Could not put “{title}” back.", { title: item.title })));
  const hide = (item: InboxItem) =>
    mark.mutateAsync({ itemId: item.id, state: "dismissed" }).then(
      () =>
        toast(
          waitsOnPerson(item)
            ? t("Hidden, not decided: “{title}” is still waiting.", { title: item.title })
            : t("Hidden: “{title}”.", { title: item.title }),
          "info",
          10_000,
          { label: t("Undo"), onClick: () => unhide(item) },
        ),
      () => toast.error(t("Could not hide “{title}”.", { title: item.title })),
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
        title={t("Nothing is waiting on you")}
        description={t("Approvals, parked or failed runs and pull requests with changes requested appear here.")}
      />
    );
  }
  return (
    <div data-testid="inbox" className="flex flex-col gap-6">
      {items.length === 0 ? (
        <EmptyState
          icon={<Inbox aria-hidden />}
          title={t("Everything still waiting on you is hidden")}
          description={t("Hiding an item decides nothing. What you hid is listed below.")}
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
                  toggle={t("Hide")}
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
            {t("{count} hidden, still waiting", { count: hidden.length })}
          </summary>
          <ul className="mt-2 flex flex-col gap-1">
            {hidden.map((item) => (
              <InboxRow
                key={item.id}
                item={item}
                toggle={t("Show again")}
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
  toggle: string;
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
          {t(
            "{reason} · waiting since {waiting_since}",
            { reason: item.reason, waiting_since: relativeTime(item.waiting_since) },
          )}
        </span>
      </span>
      {item.kind === "approval" ? (
        <Button asChild size="sm">
          <Link
            href={item.link}
            aria-label={t("Review and decide: {title}", { title: item.title })}
          >
            {t("Review and decide")}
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
