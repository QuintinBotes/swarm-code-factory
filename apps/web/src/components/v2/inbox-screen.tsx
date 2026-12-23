"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Inbox } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";

import { DEFAULT_ACTIONS, decisionErrorMessage } from "@/components/approvals/approval-inbox";
import { ACTION_META, actionForKey } from "@/components/approvals/approval-meta";
import { DecisionBar, type ComposedAction } from "@/components/approvals/decision-bar";
import { relativeTime } from "@/components/approvals/format";
import { ReviewPanel } from "@/components/approvals/review-panel";
import { INBOX_REASONS, waitsOnPerson } from "@/components/inbox/inbox-view";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "@/components/ui/toast";
import { useApprovalContext, useDecideApproval } from "@/lib/api/approvals";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { inboxKeys, useInbox } from "@/lib/api/inbox";
import type { ApprovalAction, ExceptionReason, InboxItem } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { changeHref } from "./change-drawer";
import { holdDecision, useHeldDecisions } from "./held-decisions";
import { useHotkeys } from "./use-hotkeys";

const SNOOZED_KEY = "scf.v2.inbox.snoozed";

function readSnoozed(): string[] {
  try {
    const ids: unknown = JSON.parse(window.localStorage.getItem(SNOOZED_KEY) ?? "[]");
    return Array.isArray(ids) ? ids : [];
  } catch {
    return []; // Blocked storage, or not ours: nothing is snoozed.
  }
}

function storeSnoozed(ids: string[]) {
  try {
    window.localStorage.setItem(SNOOZED_KEY, JSON.stringify(ids));
  } catch {
    // Blocked storage: the snooze holds until this page is left.
  }
}

/**
 * The /v2 home (#620): what needs the member, with the selected item beside the list.
 * Keys: j and k move, Enter opens, and a, r and x decide the selected approval.
 */
export function InboxScreen({ client = apiClient }: { client?: ScfApiClient }) {
  const query = useInbox(client);
  const held = useHeldDecisions();
  // Read once on mount, which the session gate leaves to the browser.
  const [snoozedIds, setSnoozedIds] = useState(readSnoozed);
  const [chip, setChip] = useState<ExceptionReason | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const detail = useRef<HTMLElement>(null);

  const all = query.data ?? [];
  const waiting = all.filter((item) => item.state === "open" && !held.has(item.id));
  const snoozed = waiting.filter((item) => snoozedIds.includes(item.id));
  const open = waiting.filter((item) => !snoozedIds.includes(item.id));
  const hiddenInApp = all.filter((i) => i.state !== "open" && waitsOnPerson(i)).length;
  const reasons = INBOX_REASONS.map(([reason, label]) => ({
    reason,
    label,
    count: open.filter((item) => item.exception === reason).length,
  })).filter(({ count }) => count > 0);
  // A reason with nothing left has no chip to turn off, so it no longer filters.
  const reason = reasons.some((r) => r.reason === chip) ? chip : null;
  const shown = reason ? open.filter((item) => item.exception === reason) : open;
  const selected = shown.find((item) => item.id === selectedId) ?? shown[0];

  const snooze = (item: InboxItem, on: boolean) => {
    // Ids no longer in the inbox never come back, so they are dropped here.
    const ids = snoozedIds.filter((id) => id !== item.id && all.some((i) => i.id === id));
    const next = on ? [...ids, item.id] : ids;
    setSnoozedIds(next);
    storeSnoozed(next);
  };

  useHotkeys((event) => {
    const step = event.key === "j" ? 1 : event.key === "k" ? -1 : 0;
    if (step !== 0 && selected) {
      event.preventDefault();
      const to = Math.min(Math.max(shown.indexOf(selected) + step, 0), shown.length - 1);
      setSelectedId(shown[to].id);
      list.current?.querySelectorAll("button")[to]?.focus();
    } else if (
      event.key === "Enter" &&
      !(event.target instanceof Element && event.target.closest("a, button, summary"))
    ) {
      detail.current?.focus();
    }
  });

  if (query.isPending) {
    return <Skeleton className="h-40 w-full" />;
  }
  if (query.isError) {
    return (
      <ErrorState
        title={t("Could not load the inbox")}
        description={query.error.message}
        onRetry={() => void query.refetch()}
      />
    );
  }
  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-xl font-semibold">{t("Inbox")}</h1>
      {reasons.length > 0 ? (
        <div role="group" aria-label={t("Filter by reason")} className="flex flex-wrap gap-2">
          {[{ reason: null, label: t("All"), count: open.length }, ...reasons].map((option) => (
            <Button
              key={option.label}
              size="sm"
              variant={option.reason === reason ? "secondary" : "ghost"}
              aria-pressed={option.reason === reason}
              onClick={() => setChip(option.reason)}
            >
              {option.label} ({option.count})
            </Button>
          ))}
        </div>
      ) : null}
      {selected ? (
        <div className="grid items-start gap-4 lg:grid-cols-[minmax(18rem,24rem)_1fr]">
          <ul ref={list} aria-label={t("Waiting on you")} className="flex flex-col gap-1">
            {shown.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  aria-current={item === selected ? "true" : undefined}
                  onClick={() => {
                    setSelectedId(item.id);
                    detail.current?.focus();
                  }}
                  className={cn(
                    "flex w-full items-start gap-3 rounded-md border px-3 py-2 text-left hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    item === selected && "bg-accent",
                  )}
                >
                  <span
                    aria-hidden
                    className="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-needs-you"
                  />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">{item.title}</span>
                    <span className="block truncate text-xs text-muted-foreground">
                      {item.reason} · {relativeTime(item.waiting_since)}
                    </span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
          <section
            ref={detail}
            tabIndex={-1}
            aria-label={t("Selected item")}
            className="min-w-0 overflow-hidden rounded-lg border border-border bg-card focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <header className="flex items-start justify-between gap-3 border-b border-border px-6 py-4">
              <div className="min-w-0">
                <h2 className="break-words text-lg font-semibold">{selected.title}</h2>
                <p className="text-xs text-muted-foreground">
                  {t(
                    "{reason} · waiting since {waiting_since}",
                    { reason: selected.reason, waiting_since: relativeTime(selected.waiting_since) },
                  )}
                </p>
              </div>
              <Button size="sm" variant="outline" onClick={() => snooze(selected, true)}>
                {t("Snooze")}
              </Button>
            </header>
            {selected.kind === "approval" ? (
              <ApprovalDetail key={selected.id} item={selected} client={client} />
            ) : (
              <div className="flex gap-2 px-6 py-5">
                <Button asChild size="sm">
                  <Link href={selected.link}>{t("Open")}</Link>
                </Button>
                {selected.id.startsWith("run:") ? (
                  <ChangeLink runId={selected.id.split(":")[1]} />
                ) : null}
              </div>
            )}
          </section>
        </div>
      ) : (
        <EmptyState
          icon={<Inbox aria-hidden />}
          title={snoozed.length > 0 ? t("Everything that needs you is snoozed") : t("Nothing needs you")}
        />
      )}
      {snoozed.length > 0 ? (
        <details>
          <summary className="cursor-pointer text-sm font-medium text-muted-foreground">
            {t("{count} snoozed", { count: snoozed.length })}
          </summary>
          <ul className="mt-2 flex flex-col gap-1">
            {snoozed.map((item) => (
              <li
                key={item.id}
                className="flex items-center justify-between gap-3 rounded-md border px-3 py-2 text-sm"
              >
                <span className="min-w-0 truncate">{item.title}</span>
                <Button size="sm" variant="ghost" onClick={() => snooze(item, false)}>
                  {t("Show again")}{" "}<span className="sr-only">{item.title}</span>
                </Button>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
      {hiddenInApp > 0 ? (
        <Link href="/inbox" className="text-sm text-muted-foreground underline">
          {t("{hiddenInApp} hidden in the current app, still waiting", { hiddenInApp })}
        </Link>
      ) : null}
    </div>
  );
}

function ChangeLink({ runId }: { runId: string }) {
  return (
    <Button asChild size="sm" variant="outline">
      <Link href={changeHref(runId)} scroll={false}>
        {t("Show the change")}
      </Link>
    </Button>
  );
}

/** The gate behind an approval item, and the decision on it. */
function ApprovalDetail({ item, client }: { item: InboxItem; client: ScfApiClient }) {
  const approvalId = item.id.slice("approval:".length);
  const context = useApprovalContext(approvalId, client);
  const decide = useDecideApproval(client);
  const queryClient = useQueryClient();
  const [composing, setComposing] = useState<ComposedAction | null>(null);
  const [note, setNote] = useState("");

  const detailsMissing = context.isError || Boolean(context.data?.details_missing);
  const actions = context.data?.available_actions?.length
    ? context.data.available_actions
    : DEFAULT_ACTIONS;

  const runId = context.data?.run_trace_ref?.workflow_run_id;

  const submit = (decision: ApprovalAction) =>
    holdDecision(
      item.id,
      t(
        "{label}: “{title}”. Sent in 10 seconds.",
        { label: ACTION_META[decision].label, title: item.title },
      ),
      async () => {
        try {
          await decide.mutateAsync({
            approvalId,
            body: { decision, note: note.trim() || null },
          });
        } catch (error) {
          toast.error(`“${item.title}”: ${decisionErrorMessage(error)}`);
        }
        await queryClient.invalidateQueries({ queryKey: inboxKeys.all() });
      },
    );
  const trigger = (action: ApprovalAction) => {
    // No one decides a gate whose details are still on their way (#723).
    if (context.isLoading || !actions.includes(action)) return;
    if (ACTION_META[action].requiresNote || (action === "approve" && detailsMissing)) {
      setComposing(action as ComposedAction);
    } else {
      submit(action);
    }
  };

  useHotkeys((event) => {
    const action = actionForKey(event.key);
    // A key held down would decide the next item too.
    if (!action || composing || event.repeat) return;
    event.preventDefault();
    trigger(action);
  });

  return (
    <>
      <ReviewPanel
        summary={{ id: approvalId, title: item.title }}
        context={context.data}
        isLoading={context.isLoading}
        isError={context.isError}
        onRetry={() => void context.refetch()}
        client={client}
      />
      {typeof runId === "string" ? (
        <div className="px-6 pb-5">
          <ChangeLink runId={runId} />
        </div>
      ) : null}
      <DecisionBar
        actions={actions}
        activeNote={composing}
        note={note}
        onNoteChange={setNote}
        offerReason
        pending={false}
        disabled={context.isLoading}
        detailsMissing={detailsMissing}
        onTrigger={trigger}
        onConfirm={() => composing && submit(composing)}
        onCancel={() => {
          setComposing(null);
          setNote("");
        }}
      />
    </>
  );
}
