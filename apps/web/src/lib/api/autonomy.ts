"use client";

/** TanStack Query hooks for a repository's autonomy level (#624). */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { AutonomyLevel, RepositoryAutonomy } from "./types";

const autonomyKey = (repositoryId: string) => ["autonomy", repositoryId] as const;

/** A repository's level; an error on an API without the route. */
export function useRepositoryAutonomy(
  repositoryId: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<RepositoryAutonomy> {
  return useQuery({
    queryKey: autonomyKey(repositoryId),
    queryFn: () => client.getRepositoryAutonomy(repositoryId),
    retry: false,
  });
}

/** Lower the level, or confirm the raise the factory proposes. */
export function useSetRepositoryAutonomy(
  repositoryId: string,
  client: ScfApiClient = apiClient,
): UseMutationResult<RepositoryAutonomy, Error, AutonomyLevel> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (level) => client.setRepositoryAutonomy(repositoryId, level),
    // Refused or not, what the API holds now is what to show.
    onSettled: () => queryClient.invalidateQueries({ queryKey: autonomyKey(repositoryId) }),
  });
}
