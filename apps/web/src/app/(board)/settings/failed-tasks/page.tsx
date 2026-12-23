import { FailedTasksView } from "@/components/failed-tasks/failed-tasks-view";

/** Background tasks that failed for good, for an admin to retry or discard (#950). */
export default function FailedTasksPage() {
  return <FailedTasksView />;
}
