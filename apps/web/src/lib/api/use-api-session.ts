"use client";

/**
 * The browser's session, read from `GET /auth/me`.
 *
 * The browser holds no credential: the API sets an HTTP-only session cookie when
 * sign-in (an identity provider, or the first administrator's sign-in link)
 * completes, and every same-origin request carries it. Any 401 ends the session
 * here ({@link SIGNED_OUT_EVENT}), and signing out clears the TanStack Query
 * cache, because a cache filled under one person must never be shown to the next.
 */

import { QueryClientContext } from "@tanstack/react-query";
import { useCallback, useContext, useEffect, useState } from "react";

import { ApiError, apiClient, SIGNED_OUT_EVENT, type ScfApiClient } from "./client";
import { useCurrentUser } from "./hooks";
import type { Principal } from "./types";

export type SessionStatus = "loading" | "signed-in" | "signed-out" | "unreachable";

export interface ApiSession {
  status: SessionStatus;
  principal: Principal | undefined;
  signOut: () => Promise<void>;
}

export function useApiSession(client: ScfApiClient = apiClient): ApiSession {
  const me = useCurrentUser(client);
  const [ended, setEnded] = useState(false);
  // Read the context directly rather than via `useQueryClient`, which throws when
  // no provider is mounted; a missing provider should cost a cache eviction, not
  // the whole chrome.
  const queryClient = useContext(QueryClientContext);

  useEffect(() => {
    const end = () => setEnded(true);
    window.addEventListener(SIGNED_OUT_EVENT, end);
    return () => window.removeEventListener(SIGNED_OUT_EVENT, end);
  }, []);

  const signOut = useCallback(async () => {
    try {
      await client.logout();
    } finally {
      queryClient?.clear();
      window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
    }
  }, [client, queryClient]);

  const rejected =
    me.error instanceof ApiError && (me.error.status === 401 || me.error.status === 403);
  const status: SessionStatus =
    ended || rejected
      ? "signed-out"
      : me.data
        ? "signed-in"
        : me.isError
          ? "unreachable"
          : "loading";
  return { status, principal: ended ? undefined : me.data, signOut };
}
