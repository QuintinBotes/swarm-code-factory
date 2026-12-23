"use client";

import { useSyncExternalStore } from "react";

import { toast } from "@/components/ui/toast";
import { t } from "@/lib/i18n";

/** How long a decision waits for an Undo before it is sent. */
export const UNDO_MS = 10_000;

// Outside React: a decision is still sent after its screen is left.
let held: ReadonlySet<string> = new Set();
const listeners = new Set<() => void>();

// Closing the page would drop a decision that has not been sent.
const askBeforeLeaving = (event: BeforeUnloadEvent) => event.preventDefault();

function setHeld(id: string, on: boolean) {
  const next = new Set(held);
  if (on) next.add(id);
  else next.delete(id);
  held = next;
  if (held.size > 0) window.addEventListener("beforeunload", askBeforeLeaving);
  else window.removeEventListener("beforeunload", askBeforeLeaving);
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

const snapshot = () => held;

/** The inbox items whose decision is waiting to be sent, or being sent. */
export function useHeldDecisions(): ReadonlySet<string> {
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

/** Sends a decision on `itemId` in {@link UNDO_MS}, unless Undo is pressed first. */
export function holdDecision(itemId: string, message: string, send: () => Promise<void>) {
  setHeld(itemId, true);
  // Before the timer below, so the Undo is gone by the time the decision is sent.
  toast(message, "info", UNDO_MS, {
    label: t("Undo"),
    onClick: () => {
      window.clearTimeout(timer);
      setHeld(itemId, false);
    },
  });
  const timer = window.setTimeout(() => {
    void send().finally(() => setHeld(itemId, false));
  }, UNDO_MS);
}
