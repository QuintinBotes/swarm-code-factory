import { InboxView } from "@/components/inbox/inbox-view";

/**
 * Inbox — everything in the workspace waiting on the signed-in member:
 * approvals they can decide, parked, failed or input-needing runs, and run
 * pull requests with changes requested (#389).
 */
export default function InboxPage() {
  return (
    <div className="flex flex-col gap-4 p-6">
      <h1 className="font-display text-xl font-semibold tracking-tight">Inbox</h1>
      <InboxView />
    </div>
  );
}
