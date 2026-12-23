"use client";

import {
  ArrowUpCircle,
  Check,
  MessageSquare,
  X,
  type LucideIcon,
} from "lucide-react";
import type { KeyboardEvent, ReactNode } from "react";

import { Button } from "@/components/ui/button";
import type { ApprovalAction } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { ACTION_META, ACTION_ORDER } from "./approval-meta";

const ACTION_ICON: Record<ApprovalAction, LucideIcon> = {
  approve: Check,
  reject: X,
  request_changes: MessageSquare,
  escalate: ArrowUpCircle,
};

/** An action composed before it is sent: its prompt and the button that sends it. */
export type ComposedAction = Exclude<ApprovalAction, "escalate">;

const approveUnseen = () => t("Approve without details");
const NOTE_PROMPT: Record<ComposedAction, string> = {
  get approve() { return t("There is not enough here to decide on. Approve it anyway?"); },
  get reject() { return t("Reason for rejecting"); },
  get request_changes() { return t("What needs to change?"); },
};
const CONFIRM_LABEL: Record<ComposedAction, string> = {
  get approve() { return approveUnseen(); },
  get reject() { return t("Confirm reject"); },
  get request_changes() { return t("Send request"); },
};

export interface DecisionBarProps {
  /** Item 9 — the gate-correct available actions. */
  actions: ApprovalAction[];
  /** The action being composed: `reject`, `request_changes`, or an `approve` of a
   *  gate whose details are missing. */
  activeNote: ComposedAction | null;
  note: string;
  onNoteChange: (value: string) => void;
  pending: boolean;
  /** Show the optional reason field beside every action; only for a parent that
   *  sends `note` with every decision (the approval inbox), so none is dropped. */
  offerReason?: boolean;
  disabled?: boolean;
  /** The gate's details are not shown: Approve says so and is no longer the primary. */
  detailsMissing?: boolean;
  /** Why this person may not decide the gate, shown before they try. */
  cannotDecide?: string | null;
  errorMessage?: ReactNode;
  onTrigger: (action: ApprovalAction) => void;
  onConfirm: () => void;
  onCancel: () => void;
}

/** The API's reason a person may not decide a gate, as a sentence. */
export const cannotDecideMessage = (reason: string) => t("You can't decide this gate: {reason}.", { reason });

/**
 * The decision surface (must-show item 9). Approve is the single ember primary.
 * Every decision carries the optional reason typed beside the actions;
 * reject/request-changes open it as an inline composer to confirm (keyboard-first:
 * the `a/r/x/e` map lives in {@link ApprovalInbox}). Cmd/Ctrl+Enter confirms a
 * composed reason, Escape cancels.
 */
export function DecisionBar({
  actions,
  activeNote,
  note,
  onNoteChange,
  pending,
  offerReason = false,
  disabled = false,
  detailsMissing = false,
  cannotDecide,
  errorMessage,
  onTrigger,
  onConfirm,
  onCancel,
}: DecisionBarProps) {
  const blocked = disabled || pending || Boolean(cannotDecide);
  const ordered = ACTION_ORDER.filter((a) => actions.includes(a));

  const onComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      onCancel();
    } else if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      onConfirm();
    }
  };

  return (
    <div
      data-testid="decision-bar"
      className="border-t border-border bg-card/80 px-6 py-3 backdrop-blur"
    >
      {cannotDecide ? (
        <p data-testid="cannot-decide" className="mb-2 text-xs text-muted-foreground">
          {cannotDecideMessage(cannotDecide)}
        </p>
      ) : null}
      {errorMessage ? (
        <p role="alert" className="mb-2 text-xs font-medium text-danger">
          {errorMessage}
        </p>
      ) : null}

      {activeNote ? (
        <div className="flex flex-col gap-2" data-testid="reason-composer">
          <label
            htmlFor="decision-note"
            className="text-xs font-medium text-muted-foreground"
          >
            {NOTE_PROMPT[activeNote]}
          </label>
          <textarea
            id="decision-note"
            autoFocus
            rows={2}
            value={note}
            onChange={(e) => onNoteChange(e.target.value)}
            onKeyDown={onComposerKeyDown}
            placeholder={t("Add a note for the requester…")}
            className="w-full resize-none rounded-md border border-input bg-background px-3 py-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <div className="flex items-center justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={onCancel} disabled={pending}>
              {t("Cancel")}
            </Button>
            <Button
              size="sm"
              variant={activeNote === "request_changes" ? "secondary" : "outline"}
              className={cn(
                activeNote === "reject" &&
                  "border-danger/50 text-danger hover:bg-danger/10 hover:text-danger",
              )}
              onClick={onConfirm}
              disabled={pending}
              data-testid="confirm-decision"
            >
              {CONFIRM_LABEL[activeNote]}
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {/* A reason is never required (FR-028): an empty field decides with none. */}
          {offerReason ? (
            <>
              <label htmlFor="decision-reason" className="sr-only">
                {t("Reason (optional)")}
              </label>
              <input
                id="decision-reason"
                type="text"
                value={note}
                onChange={(e) => onNoteChange(e.target.value)}
                placeholder={t("Reason (optional)")}
                disabled={blocked}
                data-testid="decision-reason"
                className="h-8 min-w-0 flex-1 basis-48 rounded-md border border-input bg-background px-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </>
          ) : null}
          {ordered.map((action) => {
            const meta = ACTION_META[action];
            const Icon = ACTION_ICON[action];
            const isUnseen = action === "approve" && detailsMissing;
            const isApprove = action === "approve" && !detailsMissing;
            const isReject = action === "reject";
            return (
              <Button
                key={action}
                size="sm"
                variant={
                  isApprove ? "default" : isReject || isUnseen ? "outline" : "ghost"
                }
                disabled={blocked}
                onClick={() => onTrigger(action)}
                data-testid={`decision-${action}`}
                className={cn(
                  !isApprove && "text-muted-foreground",
                  isReject &&
                    "border-danger/40 text-danger hover:bg-danger/10 hover:text-danger",
                )}
              >
                <Icon aria-hidden />
                {isUnseen ? approveUnseen() : meta.label}
                <kbd className="ml-1 rounded border border-current/30 px-1 font-mono text-[10px] uppercase opacity-70">
                  {meta.shortcut}
                </kbd>
              </Button>
            );
          })}
        </div>
      )}
    </div>
  );
}
