"use client";

import { useInboxCount } from "@/lib/api/inbox";

/** The member's open inbox count beside the Inbox link; nothing when zero or unknown. */
export function InboxCountBadge() {
  const count = useInboxCount().data?.count ?? 0;
  if (count === 0) {
    return null;
  }
  return (
    <span
      data-testid="inbox-count"
      aria-label={`${count} waiting`}
      className="ml-auto rounded-full bg-primary px-1.5 py-0.5 text-[10px] font-semibold text-primary-foreground"
    >
      {count}
    </span>
  );
}
