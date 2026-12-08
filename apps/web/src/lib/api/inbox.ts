"use client";

/**
 * TanStack Query hooks for the inbox (#389): everything in the workspace waiting
 * on the signed-in member, its open count for the navigation badge, and the
 * member's done / dismissed mark on an item.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { InboxCount, InboxItemState, InboxPage } from "./types";

export const inboxKeys = {
  all: () => ["inbox"] as const,
  list: () => ["inbox", "list"] as const,
  count: () => ["inbox", "count"] as const,
} as const;

/** The member's open inbox items, oldest first. */
export function useInbox(
  client: ScfApiClient = apiClient,
): UseQueryResult<InboxPage> {
  return useQuery({
    queryKey: inboxKeys.list(),
    // shortcut: the first 200 items only; follow next_cursor once inboxes outgrow that.
    queryFn: () => client.listInbox({ limit: 200 }),
  });
}

/** The open count for the navigation badge. */
export function useInboxCount(
  client: ScfApiClient = apiClient,
): UseQueryResult<InboxCount> {
  return useQuery({
    queryKey: inboxKeys.count(),
    queryFn: () => client.inboxCount(),
    retry: false, // the shell renders before sign-in; a 401 is no reason to retry
  });
}

/** Mark an item done or dismissed for the member, then refresh list and count. */
export function useSetInboxItemState(
  client: ScfApiClient = apiClient,
): UseMutationResult<void, Error, { itemId: string; state: InboxItemState }> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ itemId, state }) => client.setInboxItemState(itemId, state),
    onSettled: () => queryClient.invalidateQueries({ queryKey: inboxKeys.all() }),
  });
}
