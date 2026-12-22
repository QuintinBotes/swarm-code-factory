"use client";

/** The workspace's projects, and the one the project screens show. */

import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { useState } from "react";

import { apiClient, type ScfApiClient } from "./client";
import type { ProjectSummary } from "./types";

/** localStorage key of the project chosen in this browser. */
export const PROJECT_STORAGE_KEY = "scf.project";

function storedProjectId(): string | null {
  try {
    return window.localStorage.getItem(PROJECT_STORAGE_KEY);
  } catch {
    return null; // no window (SSR), or storage is blocked
  }
}

export interface CurrentProject {
  query: UseQueryResult<ProjectSummary[]>;
  /** The chosen project, else the oldest one, which is the board's default too. */
  project: ProjectSummary | undefined;
  choose: (projectId: string) => void;
}

export function useCurrentProject(client: ScfApiClient = apiClient): CurrentProject {
  const query = useQuery({
    queryKey: ["projects"],
    queryFn: () => client.listProjects(),
    staleTime: 5 * 60 * 1000,
  });
  const [chosen, setChosen] = useState(storedProjectId);

  const choose = (projectId: string) => {
    setChosen(projectId);
    try {
      window.localStorage.setItem(PROJECT_STORAGE_KEY, projectId);
    } catch {
      // Storage is blocked: the choice lasts as long as this screen.
    }
  };

  const project = query.data?.find((p) => p.id === chosen) ?? query.data?.[0];
  return { query, project, choose };
}
