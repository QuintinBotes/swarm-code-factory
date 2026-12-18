"use client";

/**
 * TanStack Query hooks for the inbox (#389): everything in the workspace waiting
 * on the signed-in member, its open count for the navigation badge, and the
 * member's mark that hides an item or takes it back.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiClient, type ScfApiClient } from "./client";
import type { InboxCount, InboxItem, InboxItemState, InboxPage } from "./types";

export const inboxKeys = {
  all: () => ["inbox"] as const,
  list: () => ["inbox", "list"] as const,
  count: () => ["inbox", "count"] as const,
} as const;

/** The member's inbox items, hidden ones too, oldest first. */
export function useInbox(
  client: ScfApiClient = apiClient,
): UseQueryResult<InboxItem[]> {
  return useQuery({
    queryKey: inboxKeys.list(),
    queryFn: async () => {
      // Every page: hidden items must not push open ones off the first.
      const items: InboxItem[] = [];
      let cursor: string | undefined;
      do {
        const page: InboxPage = await client.listInbox({
          include: "dismissed",
          limit: 200,
          cursor,
        });
        items.push(...page.items);
        cursor = page.next_cursor ?? undefined;
      } while (cursor);
      return items;
    },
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

/** Mark an item for the member, then refresh list and count. */
export function useSetInboxItemState(
  client: ScfApiClient = apiClient,
): UseMutationResult<void, Error, { itemId: string; state: InboxItemState }> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ itemId, state }) => client.setInboxItemState(itemId, state),
    onSettled: () => queryClient.invalidateQueries({ queryKey: inboxKeys.all() }),
  });
}
