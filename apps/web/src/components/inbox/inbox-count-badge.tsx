"use client";

import { useInboxCount } from "@/lib/api/inbox";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** The member's open inbox count beside the Inbox link; nothing when zero or unknown. */
export function InboxCountBadge({ className }: { className?: string }) {
  const count = useInboxCount().data?.count ?? 0;
  if (count === 0) {
    return null;
  }
  return (
    <span
      data-testid="inbox-count"
      className={cn(
        "ml-auto rounded-full bg-primary px-1.5 py-0.5 text-[10px] font-semibold text-primary-foreground",
        className,
      )}
    >
      {count}
      <span className="sr-only">{" "}{t("waiting")}</span>
    </span>
  );
}
