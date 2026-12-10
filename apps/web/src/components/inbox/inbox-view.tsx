"use client";

import Link from "next/link";
import { Inbox } from "lucide-react";

import { relativeTime } from "@/components/approvals/format";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useInbox, useSetInboxItemState } from "@/lib/api/inbox";
import type { InboxItem, InboxKind } from "@/lib/api/types";

/** The kinds in the order the page groups them, with their headings. */
export const INBOX_KINDS: { kind: InboxKind; label: string }[] = [
  { kind: "approval", label: "Approvals" },
  { kind: "deploy_gate", label: "Deployments" },
  { kind: "changes_requested", label: "Changes requested" },
  { kind: "run_needs_input", label: "Runs needing input" },
  { kind: "run_parked", label: "Parked runs" },
  { kind: "run_failed", label: "Failed runs" },
  { kind: "spec_question", label: "Spec questions" },
  { kind: "incident", label: "Incidents" },
  { kind: "budget_over_cap", label: "Budgets over their cap" },
];

export interface InboxViewProps {
  client?: ScfApiClient;
}

/**
 * The inbox (#389): everything in the workspace waiting on the member, grouped
 * by kind, each with how long it has waited, a link to act and a way to mark it
 * done or dismissed for the member alone.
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
  const items = query.data.items;
  if (items.length === 0) {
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
      {INBOX_KINDS.map(({ kind, label }) => {
        const group = items.filter((item) => item.kind === kind);
        if (group.length === 0) {
          return null;
        }
        return (
          <section key={kind} aria-label={label} className="flex flex-col gap-2">
            <h2 className="text-sm font-semibold text-foreground">
              {label} <span className="text-muted-foreground">({group.length})</span>
            </h2>
            <ul className="flex flex-col gap-1">
              {group.map((item) => (
                <InboxRow
                  key={item.id}
                  item={item}
                  onMark={(state) => mark.mutate({ itemId: item.id, state })}
                />
              ))}
            </ul>
          </section>
        );
      })}
    </div>
  );
}

function InboxRow({
  item,
  onMark,
}: {
  item: InboxItem;
  onMark: (state: "done" | "dismissed") => void;
}) {
  return (
    <li
      data-testid={`inbox-item-${item.id}`}
      className="flex items-center gap-3 rounded-md border px-3 py-2"
    >
      <span className="flex min-w-0 flex-1 flex-col">
        <Link href={item.link} className="truncate text-sm font-medium hover:underline">
          {item.title}
        </Link>
        <span className="truncate text-xs text-muted-foreground">
          {item.reason} · waiting since {relativeTime(item.waiting_since)}
        </span>
      </span>
      <Button size="sm" variant="outline" onClick={() => onMark("done")}>
        Done
      </Button>
      <Button size="sm" variant="ghost" onClick={() => onMark("dismissed")}>
        Dismiss
      </Button>
    </li>
  );
}
