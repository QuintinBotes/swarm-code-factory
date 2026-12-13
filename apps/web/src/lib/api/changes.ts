"use client";

/** TanStack Query hooks for what landed (#618) and the factory's numbers (#196), over 30 days. */

import { useQuery, type UseQueryResult } from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { ChangeList, FactoryMetricsReport } from "./types";

/** The newest landed and closed changes. */
export function useChanges(client: ScfApiClient = apiClient): UseQueryResult<ChangeList> {
  return useQuery({
    queryKey: ["changes"],
    queryFn: () => client.listChanges({ limit: 200 }),
  });
}

export function useFactoryMetrics(
  client: ScfApiClient = apiClient,
): UseQueryResult<FactoryMetricsReport> {
  return useQuery({
    queryKey: ["factory", "metrics"],
    queryFn: () => client.getFactoryMetrics(),
  });
}
