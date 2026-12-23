"use client";

/**
 * The Knowledge graph view (`/world`): search the bitemporal world model,
 * travel on both of its clocks, explore an entity's neighbourhood as a
 * graph, read its facts with their evidence, and — in the other tabs —
 * work through what waits for a person (each queue with its count), undo merges,
 * edit the vocabulary, try changes on the facts and see what changed lately and what was thrown out.
 * Machines propose; people decide.
 */

import { Network } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import {
  useCallback,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { FactOut, WorldQueueOut, WorldTimeQuery } from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldConflictPages,
  useWorldConflicts,
  useWorldEntities,
  useWorldEntityChanges,
  useWorldEntityProfile,
  useWorldProfiles,
  useWorldQueue,
} from "@/lib/api/world";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { ActivityPanel } from "./activity-panel";
import { ConflictsPanel } from "./conflicts-panel";
import { DoubtfulPanel } from "./doubtful-panel";
import { DropsPanel } from "./drops-panel";
import { EntityProfile } from "./entity-profile";
import { ExportMenu } from "./export-menu";
import { LinksPanel } from "./links-panel";
import { MergesPanel } from "./merges-panel";
import { countMore, neighbourhood } from "./neighbourhood";
import { LoadMore } from "./paged";
import { ProposalQueue } from "./proposal-queue";
import { ReadingsPanel } from "./readings-panel";
import { RulesPanel } from "./rules-panel";
import { ScenariosPanel } from "./scenarios-panel";
import { RemoveFactDialog } from "./remove-fact-dialog";
import { VocabularyPanel } from "./vocabulary-panel";
import { WorldGraph } from "./world-graph";
import {
  disputedFacts,
  errorDetail,
  factPhrase,
  shortId,
  toIso,
} from "./world-format";

type WorldTab =
  | "explore"
  | "proposals"
  | "duplicates"
  | "links"
  | "conflicts"
  | "doubtful"
  | "readings"
  | "merges"
  | "vocabulary"
  | "rules"
  | "scenarios"
  | "drops"
  | "activity";

const TABS: { id: WorldTab; label: string; queue?: keyof WorldQueueOut }[] = [
  { id: "explore", get label() { return t("Explore"); } },
  { id: "proposals", get label() { return t("Proposals"); }, queue: "suggestions" },
  { id: "duplicates", get label() { return t("Duplicates"); }, queue: "duplicates" },
  { id: "links", get label() { return t("Links"); }, queue: "links" },
  { id: "conflicts", get label() { return t("Conflicts"); }, queue: "contradictions" },
  { id: "doubtful", get label() { return t("Low confidence"); }, queue: "doubtful" },
  { id: "readings", get label() { return t("Failed readings"); }, queue: "failed_readings" },
  { id: "merges", get label() { return t("Merges"); } },
  { id: "vocabulary", get label() { return t("Vocabulary"); } },
  { id: "rules", get label() { return t("Rules"); } },
  { id: "scenarios", get label() { return t("What if"); } },
  { id: "drops", get label() { return t("Thrown out"); } },
  { id: "activity", get label() { return t("Recent changes"); } },
];

export interface WorldViewProps {
  client?: ScfApiClient;
}

export function WorldView({ client = apiClient }: WorldViewProps) {
  const router = useRouter();
  const searchParams = useSearchParams();
  const entityParam = searchParams?.get("entity") ?? null;

  const tabParam = searchParams?.get("tab");
  const [tab, setTab] = useState<WorldTab>(
    () => TABS.find((item) => item.id === tabParam)?.id ?? "explore",
  );
  const [searchText, setSearchText] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [atInput, setAtInput] = useState("");
  const [asOfInput, setAsOfInput] = useState("");
  // The focused entity: an explicit in-view pick wins, else the linkable
  // `?entity=` param. `focusEntity` keeps the two in step via `replace`.
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const focusedId = selectedId ?? entityParam;
  // The things in the graph that were stepped out from, in that order.
  const [steppedOut, setSteppedOut] = useState<string[]>([]);

  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const [scenarioId, setScenarioId] = useState<string | null>(null);
  const [removing, setRemoving] = useState<FactOut | null>(null);

  // Debounce the search box so typing does not fire a query per keystroke.
  useEffect(() => {
    const handle = setTimeout(() => setDebouncedSearch(searchText), 300);
    return () => clearTimeout(handle);
  }, [searchText]);

  const at = toIso(atInput);
  const asOf = toIso(asOfInput);
  const time = useMemo<WorldTimeQuery>(() => ({ at, as_of: asOf }), [at, asOf]);

  const focusEntity = useCallback(
    (entityId: string) => {
      setSelectedId(entityId);
      setSteppedOut([]);
      setTab("explore");
      router.replace(`/world?entity=${encodeURIComponent(entityId)}`, {
        scroll: false,
      });
    },
    [router],
  );

  const entitiesQuery = useWorldEntities(
    {
      q: debouncedSearch.trim() === "" ? undefined : debouncedSearch.trim(),
      at,
      as_of: asOf,
      limit: 50,
    },
    client,
  );
  const profileQuery = useWorldEntityProfile(focusedId, time, client);
  const changesQuery = useWorldEntityChanges(focusedId, undefined, client);
  const conflictsQuery = useWorldConflicts(at, client);
  const conflictPages = useWorldConflictPages(
    at,
    client,
    tab === "conflicts",
  );
  const queue = useWorldQueue(client).data;
  const canEdit = useCanEditWorld(client);

  const profile = profileQuery.data;

  const steppedProfiles = useWorldProfiles(steppedOut, time, client);
  const drawn = profile
    ? neighbourhood(
        profile,
        steppedOut.flatMap((id) => steppedProfiles.get(id) ?? []),
      )
    : { nodes: [], leads: [] };
  const drawnIds = drawn.nodes.map((node) => node.id);
  const drawnProfiles = useWorldProfiles(drawnIds, time, client);
  const disputes = useMemo(
    () => disputedFacts(conflictsQuery.data?.items ?? []),
    [conflictsQuery.data],
  );

  const resolveLabel = useCallback(
    (entityId: string): string => {
      if (profile && entityId === profile.entity.id) {
        return profile.entity.label;
      }
      const neighbour = profile?.neighbours[entityId];
      if (neighbour) {
        return neighbour.label;
      }
      const searched = entitiesQuery.data?.items.find(
        (entity) => entity.id === entityId,
      );
      return searched?.label ?? shortId(entityId);
    },
    [profile, entitiesQuery.data],
  );

  const clearTime = useCallback(() => {
    setAtInput("");
    setAsOfInput("");
  }, []);

  const entities = entitiesQuery.data?.items ?? [];
  const workspaceEmpty =
    entitiesQuery.isSuccess &&
    entities.length === 0 &&
    debouncedSearch.trim() === "" &&
    !focusedId;

  let exploreMain: ReactNode;
  if (workspaceEmpty) {
    exploreMain = (
      <EmptyState
        icon={<Network aria-hidden />}
        title={t("No entities yet")}
        description={t("Facts arrive through ingest, agents and the world_propose MCP tool. Proposed facts land in the Proposals tab for a person to decide.")}
      />
    );
  } else if (!focusedId) {
    exploreMain = (
      <div className="rounded-lg border border-dashed border-border bg-card/40 px-6 py-12 text-center">
        <p className="text-sm text-muted-foreground">
          {t("Select an entity to explore its neighbourhood.")}
        </p>
      </div>
    );
  } else if (profileQuery.isLoading) {
    exploreMain = (
      <Loading label={t("Loading entity…")}>
        <div className="flex flex-col gap-3">
          <Skeleton className="h-64 w-full" />
          <Skeleton className="h-4 w-1/3" />
          <Skeleton className="h-4 w-2/3" />
          <Skeleton className="h-4 w-1/2" />
        </div>
      </Loading>
    );
  } else if (profileQuery.isError) {
    exploreMain = (
      <ErrorState
        title={t("Entity didn't load")}
        description={errorDetail(profileQuery.error)}
        onRetry={() => void profileQuery.refetch()}
      />
    );
  } else if (profile) {
    exploreMain = (
      <div className="flex min-w-0 flex-col gap-6">
        <section aria-label={t("Neighbourhood")} className="flex flex-col gap-2">
          <h2 className="text-sm font-semibold text-foreground">
            {t("Neighbourhood")}
          </h2>
          <WorldGraph
            nodes={drawn.nodes.map((node) => {
              const its = drawnProfiles.get(node.id);
              return {
                ...node,
                more: its ? countMore(its, new Set(drawnIds)) : 0,
              };
            })}
            edges={drawn.leads.map(({ fact, id, hubId, direction }) => ({
              id: fact.id,
              hubId,
              neighbourId: id,
              direction,
              label: factPhrase(fact, disputes.has(fact.id)),
              predicateKey: fact.predicate_key,
            }))}
            onFocusEntity={focusEntity}
            onStepOut={(id) => setSteppedOut((ids) => [...ids, id])}
          />
        </section>
        <EntityProfile
          profile={profile}
          disputes={disputes}
          resolveLabel={resolveLabel}
          onFocusEntity={focusEntity}
          // What SCF knew earlier is only for reading.
          editor={canEdit && !asOf ? client : undefined}
          changes={changesQuery.data?.items}
          changesIsLoading={changesQuery.isLoading}
          changesError={changesQuery.isError ? changesQuery.error : undefined}
          onRetryChanges={() => void changesQuery.refetch()}
          onRemove={isAdmin ? setRemoving : undefined}
          whatIf={
            canEdit
              ? {
                  client,
                  time,
                  onOpen: (id) => {
                    setScenarioId(id);
                    setTab("scenarios");
                  },
                }
              : undefined
          }
        />
      </div>
    );
  } else {
    exploreMain = null;
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          {t("Knowledge graph")}
        </h1>
        <p className="text-sm text-muted-foreground">
          {t("SCF's world model: entities, facts and their evidence, on two clocks. Machines propose; people decide, except on easy suggestions an admin lets SCF accept.")}
        </p>
        {isAdmin ? <ExportMenu client={client} time={time} /> : null}
      </div>

      <section
        aria-label={t("Time travel")}
        className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3"
      >
        <div className="flex flex-wrap items-end gap-3">
          <div className="flex flex-col gap-1">
            <label
              htmlFor="world-at"
              className="text-sm font-medium text-foreground"
            >
              {t("World time (at)")}
            </label>
            <input
              id="world-at"
              type="datetime-local"
              value={atInput}
              onChange={(event) => setAtInput(event.target.value)}
              className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </div>
          <div className="flex flex-col gap-1">
            <label
              htmlFor="world-as-of"
              className="text-sm font-medium text-foreground"
            >
              {t("Known as of (as_of)")}
            </label>
            <input
              id="world-as-of"
              type="datetime-local"
              value={asOfInput}
              onChange={(event) => setAsOfInput(event.target.value)}
              className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </div>
          <Button type="button" variant="outline" onClick={clearTime}>
            {t("Now")}
          </Button>
        </div>
        <p className="text-sm text-muted-foreground">
          {t("World time is when something was true; known-as-of is what SCF had recorded by then. Leave both empty for now.")}
        </p>
      </section>

      <div
        role="tablist"
        aria-label={t("Knowledge graph views")}
        className="flex flex-wrap gap-1 border-b border-border"
      >
        {TABS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            id={`world-tab-${item.id}`}
            aria-selected={tab === item.id}
            aria-controls={`world-panel-${item.id}`}
            onClick={() => setTab(item.id)}
            className={cn(
              "border-b-2 px-3 py-2 text-sm font-medium transition-colors",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              tab === item.id
                ? "border-primary text-foreground"
                : "border-transparent text-muted-foreground hover:text-foreground",
            )}
          >
            {item.label}{" "}
            {item.queue && queue?.[item.queue] ? (
              <span className="text-muted-foreground">{queue[item.queue]}</span>
            ) : null}
          </button>
        ))}
      </div>

      {tab === "explore" ? (
        <div
          role="tabpanel"
          id="world-panel-explore"
          aria-labelledby="world-tab-explore"
          className="grid items-start gap-4 lg:grid-cols-[280px_minmax(0,1fr)]"
        >
          <div className="flex flex-col gap-2">
            <label
              htmlFor="world-search"
              className="text-sm font-medium text-foreground"
            >
              {t("Search entities")}
            </label>
            <input
              id="world-search"
              type="search"
              value={searchText}
              onChange={(event) => setSearchText(event.target.value)}
              placeholder={t("Search entities…")}
              className="rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            {entitiesQuery.isLoading ? (
              <Loading label={t("Searching entities…")}>
                <div className="flex flex-col gap-2">
                  <Skeleton className="h-9 w-full" />
                  <Skeleton className="h-9 w-full" />
                  <Skeleton className="h-9 w-full" />
                </div>
              </Loading>
            ) : entitiesQuery.isError ? (
              <ErrorState
                title={t("Search didn't load")}
                description={errorDetail(entitiesQuery.error)}
                onRetry={() => void entitiesQuery.refetch()}
              />
            ) : entities.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {debouncedSearch.trim() === ""
                  ? t("No entities yet.")
                  : t("No entities match your search.")}
              </p>
            ) : (
              <ul className="flex flex-col gap-1">
                {entities.map((entity) => (
                  <li key={entity.id}>
                    <button
                      type="button"
                      onClick={() => focusEntity(entity.id)}
                      aria-pressed={focusedId === entity.id}
                      className={cn(
                        "flex w-full flex-col rounded-md px-3 py-2 text-left text-sm transition-colors",
                        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        focusedId === entity.id
                          ? "bg-accent text-accent-foreground"
                          : "text-foreground hover:bg-accent/60",
                      )}
                    >
                      <span className="font-medium">{entity.label}</span>
                      {entity.type_key ? (
                        <span className="text-xs text-muted-foreground">
                          {entity.type_key}
                        </span>
                      ) : null}
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
          <div className="min-w-0">{exploreMain}</div>
        </div>
      ) : null}

      {tab === "conflicts" ? (
        <div
          role="tabpanel"
          id="world-panel-conflicts"
          aria-labelledby="world-tab-conflicts"
        >
          <ConflictsPanel
            conflicts={conflictPages.data?.pages.flatMap((page) => page.items)}
            isLoading={conflictPages.isLoading}
            error={conflictPages.isError ? conflictPages.error : undefined}
            onRetry={() => void conflictPages.refetch()}
            resolveLabel={resolveLabel}
            onFocusEntity={focusEntity}
            editor={canEdit ? client : undefined}
            at={at}
          />
          <LoadMore query={conflictPages} />
        </div>
      ) : null}

      {tab === "proposals" ? (
        <div
          role="tabpanel"
          id="world-panel-proposals"
          aria-labelledby="world-tab-proposals"
        >
          <ProposalQueue
            name="proposals"
            kinds={["fact", "withdraw"]}
            client={client}
          />
        </div>
      ) : null}

      {tab === "duplicates" ? (
        <div
          role="tabpanel"
          id="world-panel-duplicates"
          aria-labelledby="world-tab-duplicates"
        >
          <ProposalQueue name="duplicates" kinds={["merge"]} client={client} />
        </div>
      ) : null}

      {tab === "doubtful" ? (
        <div
          role="tabpanel"
          id="world-panel-doubtful"
          aria-labelledby="world-tab-doubtful"
        >
          <DoubtfulPanel client={client} onFocusEntity={focusEntity} />
        </div>
      ) : null}

      {tab === "readings" ? (
        <div
          role="tabpanel"
          id="world-panel-readings"
          aria-labelledby="world-tab-readings"
        >
          <ReadingsPanel client={client} />
        </div>
      ) : null}

      {tab === "activity" ? (
        <div
          role="tabpanel"
          id="world-panel-activity"
          aria-labelledby="world-tab-activity"
        >
          <ActivityPanel client={client} onFocusEntity={focusEntity} />
        </div>
      ) : null}

      {tab === "links" ? (
        <div
          role="tabpanel"
          id="world-panel-links"
          aria-labelledby="world-tab-links"
        >
          <LinksPanel client={client} />
        </div>
      ) : null}

      {tab === "merges" ? (
        <div
          role="tabpanel"
          id="world-panel-merges"
          aria-labelledby="world-tab-merges"
        >
          <MergesPanel client={client} />
        </div>
      ) : null}

      {tab === "vocabulary" ? (
        <div
          role="tabpanel"
          id="world-panel-vocabulary"
          aria-labelledby="world-tab-vocabulary"
        >
          <VocabularyPanel client={client} />
        </div>
      ) : null}

      {tab === "rules" ? (
        <div
          role="tabpanel"
          id="world-panel-rules"
          aria-labelledby="world-tab-rules"
        >
          <RulesPanel client={client} time={time} />
        </div>
      ) : null}

      {tab === "scenarios" ? (
        <div
          role="tabpanel"
          id="world-panel-scenarios"
          aria-labelledby="world-tab-scenarios"
        >
          <ScenariosPanel
            client={client}
            time={time}
            shownId={scenarioId}
            onShow={setScenarioId}
          />
        </div>
      ) : null}

      {removing ? (
        <RemoveFactDialog
          factId={removing.id}
          client={client}
          onClose={() => setRemoving(null)}
        />
      ) : null}

      {tab === "drops" ? (
        <div
          role="tabpanel"
          id="world-panel-drops"
          aria-labelledby="world-tab-drops"
        >
          <DropsPanel client={client} />
        </div>
      ) : null}
    </div>
  );
}
