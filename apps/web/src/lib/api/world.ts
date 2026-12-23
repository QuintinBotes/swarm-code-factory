"use client";

/**
 * TanStack Query hooks for the bitemporal world model (the `/world` router).
 *
 * Every read is keyed by the two time-travel clocks it was taken on — `at`
 * (world time) and `as_of` (system time) — so travelling in time is just a
 * new query key, and "Now" falls back to the cached present. The graph
 * reads the profile of everything it draws, sharing the cache with the focal
 * entity: clicking a neighbour, or stepping out from it, uses data that is
 * already warm.
 *
 * Every change invalidates everything: a decided proposal writes a fact that the
 * queues, their counts, the profiles and the search show, and the vocabulary can
 * move facts and things.
 */

import {
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type UseInfiniteQueryResult,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { t } from "@/lib/i18n";

import { apiClient, type ScfApiClient } from "./client";
import { useCurrentUser } from "./hooks";
import type {
  ChangesOut,
  ConflictsOut,
  EntityListOut,
  EntityProfileOut,
  ProposalDecisionOut,
  ProposalListOut,
  WorldActivityListOut,
  WorldAgreementOut,
  WorldAutoAcceptOut,
  WorldChangeQuery,
  WorldClassOut,
  WorldDropsOut,
  WorldDocumentOut,
  WorldEntityQuery,
  WorldFactsOut,
  WorldJobsOut,
  WorldMergesOut,
  WorldPhraseLinkOut,
  WorldProposalQuery,
  WorldQueueOut,
  WorldRelationOut,
  WorldRuleDefinition,
  WorldRuleMatchesOut,
  WorldRuleOut,
  WorldScenarioDetailOut,
  WorldScenarioOut,
  WorldScenarioResultOut,
  WorldTimeQuery,
  WorldVocabularyImportsOut,
  WorldVocabularyPackOut,
  WorldVocabularyProblemOut,
} from "./types";

export const worldKeys = {
  all: () => ["world"] as const,
  entityList: (query?: WorldEntityQuery) =>
    ["world", "entities", query ?? {}] as const,
  profile: (entityId: string, time?: WorldTimeQuery) =>
    ["world", "profile", entityId, time ?? {}] as const,
  changes: (entityId: string, query?: WorldChangeQuery) =>
    ["world", "changes", entityId, query ?? {}] as const,
  conflicts: (at?: string) => ["world", "conflicts", { at }] as const,
  conflictPages: (at?: string) => ["world", "conflicts", "pages", { at }] as const,
  queue: () => ["world", "queue"] as const,
  doubtful: () => ["world", "doubtful"] as const,
  failedReadings: () => ["world", "failed-readings"] as const,
  jobs: () => ["world", "jobs"] as const,
  activity: () => ["world", "activity"] as const,
  drops: () => ["world", "drops"] as const,
  merges: () => ["world", "merges"] as const,
  proposalList: (query?: WorldProposalQuery) =>
    ["world", "proposals", query ?? {}] as const,
  vocabulary: () => ["world", "vocabulary"] as const,
  links: () => ["world", "links"] as const,
  upkeep: () => ["world", "upkeep"] as const,
  agreement: () => ["world", "agreement"] as const,
  autoAccept: () => ["world", "auto-accept"] as const,
  rules: () => ["world", "rules"] as const,
  ruleMatches: (key: string, time?: WorldTimeQuery) =>
    ["world", "rules", key, time ?? {}] as const,
  scenarios: () => ["world", "scenarios"] as const,
  scenario: (id: string) => ["world", "scenarios", id] as const,
  scenarioResult: (id: string) => ["world", "scenarios", id, "result"] as const,
  vocabularyImports: () => ["world", "vocabulary-imports"] as const,
  vocabularyPacks: () => ["world", "vocabulary-packs"] as const,
} as const;

/** Entity search (name/label, optionally typed) on both clocks. */
export function useWorldEntities(
  query?: WorldEntityQuery,
  client: ScfApiClient = apiClient,
): UseQueryResult<EntityListOut> {
  return useQuery({
    queryKey: worldKeys.entityList(query),
    queryFn: () => client.listWorldEntities(query),
  });
}

/** One entity's profile on both clocks; disabled until an entity is focused. */
export function useWorldEntityProfile(
  entityId: string | null,
  time?: WorldTimeQuery,
  client: ScfApiClient = apiClient,
): UseQueryResult<EntityProfileOut> {
  return useQuery({
    queryKey: worldKeys.profile(entityId ?? "", time),
    queryFn: () => client.getWorldEntity(entityId as string, time),
    enabled: Boolean(entityId),
  });
}

/**
 * The profiles of several things, by the id asked for (absent while loading or on
 * error), with one query each on the `worldKeys.profile` cache. Callers cap
 * `entityIds`.
 */
export function useWorldProfiles(
  entityIds: string[],
  time?: WorldTimeQuery,
  client: ScfApiClient = apiClient,
): Map<string, EntityProfileOut> {
  const results = useQueries({
    queries: entityIds.map((entityId) => ({
      queryKey: worldKeys.profile(entityId, time),
      queryFn: () => client.getWorldEntity(entityId, time),
    })),
  });
  const profiles = new Map<string, EntityProfileOut>();
  results.forEach((result, index) => {
    if (result.data) {
      profiles.set(entityIds[index], result.data);
    }
  });
  return profiles;
}

/** An entity's record-axis change timeline (asserted / invalidated). */
export function useWorldEntityChanges(
  entityId: string | null,
  query?: WorldChangeQuery,
  client: ScfApiClient = apiClient,
): UseQueryResult<ChangesOut> {
  return useQuery({
    queryKey: worldKeys.changes(entityId ?? "", query),
    queryFn: () => client.getWorldEntityChanges(entityId as string, query),
    enabled: Boolean(entityId),
  });
}

/** What was read and thrown out, newest first, a page at a time. */
export function useWorldDrops(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<WorldDropsOut>> {
  return useInfiniteQuery({
    queryKey: worldKeys.drops(),
    queryFn: ({ pageParam }) => client.listWorldDrops({ offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_cursor,
  });
}

/** What was merged, newest first, a page at a time. */
export function useWorldMerges(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<WorldMergesOut>> {
  return useInfiniteQuery({
    queryKey: worldKeys.merges(),
    queryFn: ({ pageParam }) => client.listWorldMerges({ offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_cursor,
  });
}

/** Conflicts at a world time (the endpoint takes `at` only, never `as_of`). */
export function useWorldConflicts(
  at?: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<ConflictsOut> {
  return useQuery({
    queryKey: worldKeys.conflicts(at),
    queryFn: () => client.listWorldConflicts({ at }),
  });
}

/** How many a page of a queue has. */
const PAGE = 50;

/** A queue a page at a time, for a list that doesn't say itself what comes next. */
function usePages<T extends { items: unknown[] }>(
  queryKey: readonly unknown[],
  read: (page: { limit: number; offset: number }) => Promise<T>,
  enabled = true,
): UseInfiniteQueryResult<InfiniteData<T>> {
  return useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => read({ limit: PAGE, offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last, _all, offset) =>
      last.items.length < PAGE ? undefined : offset + PAGE,
    enabled,
  });
}

/** What waits for a decision, the oldest or the most used words first. */
export function useWorldProposals(
  kind: string[],
  sort: "oldest" | "uses",
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<ProposalListOut>> {
  const query: WorldProposalQuery = { status: "proposed", kind, sort };
  return usePages(worldKeys.proposalList(query), (page) =>
    client.listWorldProposals({ ...query, ...page }),
  );
}

/** The conflicts at a world time, those that are there longest first. */
export function useWorldConflictPages(
  at: string | undefined,
  client: ScfApiClient,
  enabled: boolean,
): UseInfiniteQueryResult<InfiniteData<ConflictsOut>> {
  return usePages(
    worldKeys.conflictPages(at),
    (page) => client.listWorldConflicts({ at, sort: "oldest", ...page }),
    enabled,
  );
}

/** The stated facts with little confidence, oldest first. */
export function useWorldDoubtful(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<WorldFactsOut>> {
  return usePages(worldKeys.doubtful(), (page) =>
    client.listWorldFacts({ doubtful: true, ...page }),
  );
}

/** The documents that couldn't be read, oldest first. */
export function useWorldFailedReadings(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<{ items: WorldDocumentOut[] }>> {
  return usePages(worldKeys.failedReadings(), (page) =>
    client.listWorldDocuments({ failed: true, ...page }),
  );
}

/** How much waits for a person, by queue. */
export function useWorldQueue(
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldQueueOut> {
  return useQuery({
    queryKey: worldKeys.queue(),
    queryFn: () => client.getWorldQueue(),
  });
}

/** The background work, a page at a time, read again every 15 seconds. */
export function useWorldJobs(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<WorldJobsOut>> {
  return useInfiniteQuery({
    queryKey: worldKeys.jobs(),
    queryFn: ({ pageParam }) => client.listWorldJobs({ offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: 15_000,
  });
}

/** What changed lately, a page at a time. */
export function useWorldActivity(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<WorldActivityListOut>> {
  return useInfiniteQuery({
    queryKey: worldKeys.activity(),
    queryFn: ({ pageParam }) => client.listWorldActivity({ offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_cursor,
  });
}

/** How many decisions one request takes. */
const DECISIONS = 100;

/** Decide several suggestions the same way. Gives why, by id, some could not be. */
export function useDecideWorldProposals(
  client: ScfApiClient = apiClient,
): UseMutationResult<
  Record<string, string>,
  Error,
  { ids: string[]; accept: boolean; reason?: string }
> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ ids, accept, reason }) => {
      const failed: Record<string, string> = {};
      for (let from = 0; from < ids.length; from += DECISIONS) {
        const { items } = await client.decideWorldProposals(
          ids
            .slice(from, from + DECISIONS)
            .map((id) => ({
              proposal_id: id,
              accept,
              ...(reason ? { reason } : {}),
            })),
        );
        for (const one of items) {
          if (!one.decided) failed[one.proposal_id] = one.error ?? t("Not decided");
        }
      }
      return failed;
    },
    // Also after an error: a request before the one that failed may have decided some.
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: worldKeys.all() }),
  });
}

export interface DecideWorldProposalVariables {
  proposalId: string;
  accept: boolean;
  reason?: string;
}

/** Accept or reject a proposal. */
export function useDecideWorldProposal(
  client: ScfApiClient = apiClient,
): UseMutationResult<ProposalDecisionOut, Error, DecideWorldProposalVariables> {
  const queryClient = useQueryClient();
  return useMutation<ProposalDecisionOut, Error, DecideWorldProposalVariables>({
    mutationFn: ({ proposalId, accept, reason }) =>
      client.decideWorldProposal(
        proposalId,
        reason ? { accept, reason } : { accept },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: worldKeys.all() });
    },
  });
}

export interface WorldVocabulary {
  classes: WorldClassOut[];
  relations: WorldRelationOut[];
  problems: WorldVocabularyProblemOut[];
}

/** The kinds of things, the relations, and what is wrong with them. */
export function useWorldVocabulary(
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldVocabulary> {
  return useQuery({
    queryKey: worldKeys.vocabulary(),
    queryFn: async () => {
      const [classes, relations, check] = await Promise.all([
        client.listWorldClasses(),
        client.listWorldRelations(),
        client.checkWorldVocabulary(),
      ]);
      return {
        classes: classes.items,
        relations: relations.items,
        problems: check.items,
      };
    },
  });
}

/** What the words in documents mean in the vocabulary. */
export function useWorldLinks(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldPhraseLinkOut[] }> {
  return useQuery({
    queryKey: worldKeys.links(),
    queryFn: () => client.listWorldLinks(),
  });
}

/** How many model calls a day keeping the world model up may take. */
export function useWorldUpkeep(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ calls_per_day: number }> {
  return useQuery({
    queryKey: worldKeys.upkeep(),
    queryFn: () => client.getWorldUpkeep(),
  });
}

/** How often people decide suggestions as SCF would have. */
export function useWorldAgreement(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldAgreementOut[] }> {
  return useQuery({
    queryKey: worldKeys.agreement(),
    queryFn: () => client.getWorldAgreement(),
  });
}

/** Whether SCF accepts easy suggestions of each kind by itself. */
export function useWorldAutoAccept(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldAutoAcceptOut[] }> {
  return useQuery({
    queryKey: worldKeys.autoAccept(),
    queryFn: () => client.getWorldAutoAccept(),
  });
}

/** What SCF accepted by itself, newest first. */
export function useWorldAutomatic(
  client: ScfApiClient = apiClient,
): UseInfiniteQueryResult<InfiniteData<ProposalListOut>> {
  const query: WorldProposalQuery = { automatic: true };
  return usePages(worldKeys.proposalList(query), (page) =>
    client.listWorldProposals({ ...query, ...page }),
  );
}

/** The rules people wrote. */
export function useWorldRules(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldRuleOut[] }> {
  return useQuery({
    queryKey: worldKeys.rules(),
    queryFn: () => client.listWorldRules(),
  });
}

export function useWorldRuleMatches(
  key: string,
  time?: WorldTimeQuery,
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldRuleMatchesOut> {
  return useQuery({
    queryKey: worldKeys.ruleMatches(key, time),
    queryFn: () => client.listWorldRuleMatches(key, time),
  });
}

/** What a rule would match; it changes nothing. */
export function useWorldRulePreview(
  client: ScfApiClient = apiClient,
): UseMutationResult<
  WorldRuleMatchesOut,
  Error,
  { definition: WorldRuleDefinition; key?: string }
> {
  return useMutation({ mutationFn: (body) => client.previewWorldRule(body) });
}

/** The workspace's scenarios, the last changed first. */
export function useWorldScenarios(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldScenarioOut[] }> {
  return useQuery({
    queryKey: worldKeys.scenarios(),
    queryFn: () => client.listWorldScenarios(),
  });
}

/** A scenario and its changes. */
export function useWorldScenario(
  id: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldScenarioDetailOut> {
  return useQuery({
    queryKey: worldKeys.scenario(id),
    queryFn: () => client.getWorldScenario(id),
  });
}

/** What would follow from a scenario, worked out when asked. */
export function useWorldScenarioResult(
  id: string,
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldScenarioResultOut> {
  return useQuery({
    queryKey: worldKeys.scenarioResult(id),
    queryFn: () => client.getWorldScenarioResult(id),
  });
}

/** The vocabularies that were imported, newest first. */
export function useWorldVocabularyImports(
  client: ScfApiClient = apiClient,
): UseQueryResult<WorldVocabularyImportsOut> {
  return useQuery({
    queryKey: worldKeys.vocabularyImports(),
    queryFn: () => client.listWorldVocabularyImports(),
  });
}

/** The vocabularies that ship with SCF. */
export function useWorldVocabularyPacks(
  client: ScfApiClient = apiClient,
): UseQueryResult<{ items: WorldVocabularyPackOut[] }> {
  return useQuery({
    queryKey: worldKeys.vocabularyPacks(),
    queryFn: () => client.listWorldVocabularyPacks(),
  });
}

/** Whether the person may change the world model. */
export function useCanEditWorld(client: ScfApiClient = apiClient): boolean {
  const role = useCurrentUser(client).data?.role;
  return role === "admin" || role === "member";
}

/** One change to the world model, given the client to make it with. */
export type WorldEdit = (client: ScfApiClient) => Promise<unknown>;

export function useWorldEdit(
  client: ScfApiClient = apiClient,
): UseMutationResult<unknown, Error, WorldEdit> {
  const queryClient = useQueryClient();
  return useMutation<unknown, Error, WorldEdit>({
    mutationFn: (change) => change(client),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: worldKeys.all() });
    },
  });
}
