import { RunTraceViewer } from "@/components/run-trace/run-trace-viewer";
import { RunEvents } from "@/components/runs/run-events";
import { RunList } from "@/components/runs/run-list";

/**
 * Runs route. `/runs` lists the workspace's runs and starts new ones; `/runs/{id}`
 * shows that run's live events above its step-level trace. Modelled as an
 * optional catch-all so a single screen serves both without a redirect.
 */
export default async function RunsPage({
  params,
}: {
  params: Promise<{ run?: string[] }>;
}) {
  const { run } = await params;
  const runId = run?.[0];
  if (!runId) return <RunList />;
  return (
    <div className="flex h-full min-h-0 flex-col gap-6">
      <RunEvents key={runId} runId={runId} />
      <RunTraceViewer runId={runId} />
    </div>
  );
}
