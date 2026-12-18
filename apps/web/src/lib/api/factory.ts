"use client";

/** TanStack Query hooks for pausing the factory (#610). */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { FactoryPauseScope, FactoryStatus } from "./types";

const statusKey = ["factory", "status"] as const;

/** Whether the factory runs for the workspace; an error on an API without the pause. */
export function useFactoryStatus(
  enabled: boolean,
  client: ScfApiClient = apiClient,
): UseQueryResult<FactoryStatus> {
  return useQuery({
    queryKey: statusKey,
    queryFn: () => client.factoryStatus(),
    enabled,
    retry: false,
  });
}

/** Pause the workspace with a reason, or resume one scope; both answer the new status. */
export function useSetFactoryPause(
  client: ScfApiClient = apiClient,
): UseMutationResult<FactoryStatus, Error, { pause: string } | { resume: FactoryPauseScope }> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (change) =>
      "pause" in change
        ? client.pauseFactory(change.pause)
        : client.resumeFactory(change.resume),
    onSuccess: (status) => {
      queryClient.setQueryData(statusKey, status);
    },
  });
}
