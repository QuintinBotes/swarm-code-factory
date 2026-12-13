"use client";

/** TanStack Query hooks for governed runs (#616) and what proves their changes (#619). */

import { useQuery, type UseQueryResult } from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { RunEvidence, StationVisit, WorkflowRunPage, WorkflowRunSummary } from "./types";

/** How many of the runs that ended are read; every run in flight is. */
export const ENDED_RUNS = 50;

/** Every run in flight, and the last {@link ENDED_RUNS} that ended, newest first. */
export function useWorkflowRuns(
  client: ScfApiClient = apiClient,
): UseQueryResult<WorkflowRunSummary[]> {
  return useQuery({
    queryKey: ["workflow-runs", "list"],
    queryFn: async () => {
      const runs: WorkflowRunSummary[] = [];
      let cursor: string | undefined;
      do {
        const page: WorkflowRunPage = await client.listWorkflowRuns({
          active: true,
          limit: 200,
          cursor,
        });
        runs.push(...page.items);
        cursor = page.next_cursor ?? undefined;
      } while (cursor);
      const ended = await client.listWorkflowRuns({ active: false, limit: ENDED_RUNS });
      // By id: a run that ended between the reads is in both.
      return [...new Map([...runs, ...ended.items].map((run) => [run.id, run])).values()];
    },
    refetchInterval: 30_000,
  });
}

/** The five trust marks of a run's change. */
export function useRunEvidence(
  workflowRunId: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<RunEvidence> {
  return useQuery({
    queryKey: ["workflow-runs", "evidence", workflowRunId],
    queryFn: () => client.getRunEvidence(workflowRunId),
  });
}

/** The stations a line run visited, in order; none for any other run. */
export function useRunStations(
  workflowRunId: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<StationVisit[]> {
  return useQuery({
    queryKey: ["workflow-runs", "stations", workflowRunId],
    queryFn: () => client.listRunStations(workflowRunId),
  });
}
