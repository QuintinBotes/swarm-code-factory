"use client";

/**
 * Repositories and board routes (`/settings/repositories`, #487): the
 * repositories the workspace works on (#427), each board's routes to them
 * (#373) and a dry run that says where a tracker item would go. Members read;
 * only admins see the controls, and the API refuses their writes regardless.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { GitBranch } from "lucide-react";
import { useState, type FormEvent, type ReactNode } from "react";

import { errorDetail } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type {
  BoardMap,
  BoardRouteOut,
  RepositoryConnection,
  RouteMatch,
  RouteTarget,
} from "@/lib/api/types";

const REPOS_KEY = ["integration", "repositories"] as const;
const MAP_KEY = ["integration", "route-map"] as const;

const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export interface RepositoriesViewProps {
  client?: ScfApiClient;
}

export function RepositoriesView({ client = apiClient }: RepositoriesViewProps) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const repos = useQuery({ queryKey: REPOS_KEY, queryFn: () => client.listRepositories() });
  const map = useQuery({ queryKey: MAP_KEY, queryFn: () => client.getRouteMap() });

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          Repositories and routes
        </h1>
        <p className="text-sm text-muted-foreground">
          The repositories SCF works on, which of them each board&apos;s items go to,
          and a dry run that shows where one item would go.
        </p>
      </div>

      <Section id="repositories-heading" title="Repositories">
        <QueryBody query={repos} what="Repositories">
          {(rows) => <RepositoriesTable repos={rows} isAdmin={isAdmin} client={client} />}
        </QueryBody>
        {isAdmin ? <RegisterForm client={client} /> : null}
      </Section>

      <Section id="route-map-heading" title="Route map">
        <QueryBody query={map} what="The route map">
          {(boards) =>
            boards.length === 0 ? (
              <EmptyState
                icon={<GitBranch aria-hidden />}
                title="No boards yet"
                description="Connect a tracker or create a project; its routes appear here."
              />
            ) : (
              <div className="flex flex-col gap-4">
                {boards.map((board) => (
                  <BoardCard
                    key={board.board_id}
                    board={board}
                    repos={(repos.data ?? []).filter((r) => r.is_active)}
                    isAdmin={isAdmin}
                    client={client}
                  />
                ))}
              </div>
            )
          }
        </QueryBody>
      </Section>

      <Section id="dry-run-heading" title="Dry run">
        <DryRun client={client} />
      </Section>
    </div>
  );
}

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-2">
      <h2 id={id} className="text-sm font-semibold text-foreground">
        {title}
      </h2>
      {children}
    </section>
  );
}

function QueryBody<T>({
  query,
  what,
  children,
}: {
  query: { isLoading: boolean; isError: boolean; error: unknown; data?: T; refetch: () => unknown };
  what: string;
  children: (data: T) => ReactNode;
}) {
  if (query.isLoading) {
    return (
      <Loading label={`Loading ${what.toLowerCase()}…`}>
        <Skeleton className="h-12 w-full" />
      </Loading>
    );
  }
  if (query.isError || query.data === undefined) {
    return (
      <ErrorState
        title={`${what} didn't load`}
        description={errorDetail(query.error)}
        onRetry={() => void query.refetch()}
      />
    );
  }
  return <>{children(query.data)}</>;
}

/** Shows the API's reason for a refused write. */
function Refusal({ error }: { error: unknown }) {
  return error ? (
    <p role="alert" className="text-xs text-danger">
      {errorDetail(error)}
    </p>
  ) : null;
}

/** A destructive action asks once more before it runs. */
function ConfirmButton({
  label,
  name,
  pending,
  onConfirm,
}: {
  label: string;
  name: string;
  pending: boolean;
  onConfirm: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (!confirming) {
    return (
      <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(true)}>
        {label} <span className="sr-only">{name}</span>
      </Button>
    );
  }
  return (
    <span className="inline-flex gap-1">
      <Button type="button" variant="destructive" size="sm" disabled={pending} onClick={onConfirm}>
        Confirm {label.toLowerCase()} <span className="sr-only">{name}</span>
      </Button>
      <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(false)}>
        Cancel
      </Button>
    </span>
  );
}

// --- Repositories ----------------------------------------------------------- //

function RepositoriesTable({
  repos,
  isAdmin,
  client,
}: {
  repos: RepositoryConnection[];
  isAdmin: boolean;
  client: ScfApiClient;
}) {
  if (repos.length === 0) {
    return (
      <EmptyState
        icon={<GitBranch aria-hidden />}
        title="No repositories yet"
        description="An admin registers one by its owner/name path."
      />
    );
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card">
      <table className="w-full text-left text-sm">
        <thead className="border-b border-border text-xs text-muted-foreground">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Repository</th>
            <th scope="col" className="px-3 py-2 font-medium">Default branch</th>
            <th scope="col" className="px-3 py-2 font-medium">Status</th>
            {isAdmin ? (
              <th scope="col" className="px-3 py-2 font-medium">
                <span className="sr-only">Actions</span>
              </th>
            ) : null}
          </tr>
        </thead>
        <tbody>
          {repos.map((repo) => (
            <RepositoryRow key={repo.id} repo={repo} isAdmin={isAdmin} client={client} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RepositoryRow({
  repo,
  isAdmin,
  client,
}: {
  repo: RepositoryConnection;
  isAdmin: boolean;
  client: ScfApiClient;
}) {
  const queryClient = useQueryClient();
  const deactivate = useMutation({
    mutationFn: () => client.deactivateRepository(repo.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: REPOS_KEY }),
  });
  const name = `${repo.host}/${repo.path}`;
  return (
    <tr className="border-b border-border last:border-0 align-top">
      <th scope="row" className="px-3 py-2 font-mono text-xs font-normal text-foreground">
        {name}
      </th>
      <td className="px-3 py-2 font-mono text-xs">{repo.default_branch}</td>
      <td className="px-3 py-2 text-xs">{repo.is_active ? "Active" : "Inactive"}</td>
      {isAdmin ? (
        <td className="px-3 py-2">
          {repo.is_active ? (
            <ConfirmButton
              label="Deactivate"
              name={name}
              pending={deactivate.isPending}
              onConfirm={() => deactivate.mutate()}
            />
          ) : null}
          <Refusal error={deactivate.error} />
        </td>
      ) : null}
    </tr>
  );
}

function RegisterForm({ client }: { client: ScfApiClient }) {
  const queryClient = useQueryClient();
  const [path, setPath] = useState("");
  const [branch, setBranch] = useState("");
  const register = useMutation({
    mutationFn: () =>
      client.registerRepository({
        path: path.trim(),
        ...(branch.trim() ? { default_branch: branch.trim() } : {}),
      }),
    onSuccess: () => {
      setPath("");
      setBranch("");
      return queryClient.invalidateQueries({ queryKey: REPOS_KEY });
    },
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    register.mutate();
  };
  return (
    <form
      aria-label="Register a repository"
      onSubmit={submit}
      className="flex flex-wrap items-end gap-2 rounded-lg border border-border bg-card p-3"
    >
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Path
        <input
          required
          value={path}
          onChange={(e) => setPath(e.target.value)}
          placeholder="owner/name"
          className={FIELD}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Default branch (optional)
        <input value={branch} onChange={(e) => setBranch(e.target.value)} className={FIELD} />
      </label>
      <Button type="submit" disabled={register.isPending}>
        {register.isPending ? "Registering…" : "Register"}
      </Button>
      <div className="basis-full">
        <Refusal error={register.error} />
      </div>
    </form>
  );
}

// --- Route map ---------------------------------------------------------------- //

/** A route's match in words; no key set is the board's default route. */
function describeMatch(match: RouteMatch): string {
  const parts = [
    match.labels?.length ? `label ${match.labels.join(" or ")}` : null,
    match.jira_component ? `Jira component ${match.jira_component}` : null,
    match.linear_team ? `Linear team ${match.linear_team}` : null,
    match.linear_project ? `Linear project ${match.linear_project}` : null,
    match.project_field
      ? `project field ${match.project_field.field} = ${match.project_field.value}`
      : null,
    match.repository ? `issue repository ${match.repository}` : null,
  ].filter(Boolean);
  return parts.length ? parts.join(" and ") : "Default route (every item)";
}

function BoardCard({
  board,
  repos,
  isAdmin,
  client,
}: {
  board: BoardMap;
  repos: RepositoryConnection[];
  isAdmin: boolean;
  client: ScfApiClient;
}) {
  const [adding, setAdding] = useState(false);
  return (
    <article
      aria-label={`Board ${board.name}`}
      className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3"
    >
      <header className="flex flex-wrap items-baseline gap-2">
        <h3 className="text-sm font-medium text-foreground">{board.name}</h3>
        <span className="text-xs text-muted-foreground">
          {board.provider} · {board.external_project}
        </span>
      </header>
      {board.routes.length === 0 ? (
        <p className="text-xs text-muted-foreground">No routes: items on this board go nowhere.</p>
      ) : (
        <ol className="flex flex-col gap-2">
          {board.routes.map((route) => (
            <RouteItem
              key={route.id}
              route={route}
              repos={repos}
              isAdmin={isAdmin}
              client={client}
            />
          ))}
        </ol>
      )}
      {isAdmin ? (
        adding ? (
          <RouteForm
            board={board}
            repos={repos}
            client={client}
            onDone={() => setAdding(false)}
          />
        ) : (
          <div>
            <Button type="button" variant="outline" size="sm" onClick={() => setAdding(true)}>
              Add route <span className="sr-only">to {board.name}</span>
            </Button>
          </div>
        )
      ) : null}
    </article>
  );
}

function RouteItem({
  route,
  repos,
  isAdmin,
  client,
}: {
  route: BoardRouteOut;
  repos: RepositoryConnection[];
  isAdmin: boolean;
  client: ScfApiClient;
}) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const remove = useMutation({
    mutationFn: () => client.deleteRoute(route.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: MAP_KEY }),
  });
  const label = `priority ${route.priority} route`;
  return (
    <li className="flex flex-col gap-1 rounded-md border border-border/60 px-3 py-2 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-xs text-muted-foreground">#{route.priority}</span>
        <span className="text-foreground">{describeMatch(route.match)}</span>
        <span aria-hidden className="text-muted-foreground">→</span>
        <ul className="flex flex-wrap gap-2">
          {route.targets.map((t) => (
            <li key={t.repository_connection_id} className="font-mono text-xs">
              {t.repository ?? t.repository_connection_id}
              <span className="text-muted-foreground">
                {" "}
                ({t.role}
                {t.base_branch ? `, ${t.base_branch}` : ""})
              </span>
            </li>
          ))}
        </ul>
        {isAdmin && !editing ? (
          <span className="ml-auto inline-flex gap-1">
            <Button type="button" variant="ghost" size="sm" onClick={() => setEditing(true)}>
              Edit <span className="sr-only">{label}</span>
            </Button>
            <ConfirmButton
              label="Remove"
              name={label}
              pending={remove.isPending}
              onConfirm={() => remove.mutate()}
            />
          </span>
        ) : null}
      </div>
      <Refusal error={remove.error} />
      {editing ? (
        <RouteForm route={route} repos={repos} client={client} onDone={() => setEditing(false)} />
      ) : null}
    </li>
  );
}

/** Adds a route to `board`, or edits `route`: its priority, labels and primary repository. */
function RouteForm({
  board,
  route,
  repos,
  client,
  onDone,
}: {
  board?: BoardMap;
  route?: BoardRouteOut;
  repos: RepositoryConnection[];
  client: ScfApiClient;
  onDone: () => void;
}) {
  const queryClient = useQueryClient();
  const primary = route?.targets.find((t) => t.role === "primary");
  const [priority, setPriority] = useState(String(route?.priority ?? 100));
  const [labels, setLabels] = useState((route?.match.labels ?? []).join(", "));
  const [repoId, setRepoId] = useState(primary?.repository_connection_id ?? repos[0]?.id ?? "");
  const [branch, setBranch] = useState(primary?.base_branch ?? "");

  const save = useMutation({
    mutationFn: () => {
      const match: RouteMatch = {
        ...route?.match,
        labels: labels.split(",").map((l) => l.trim()).filter(Boolean),
      };
      const target: RouteTarget = {
        repository_connection_id: repoId,
        role: "primary",
        base_branch: branch.trim() || null,
      };
      // Secondary targets are kept as they are; the API refuses a repository named twice.
      const secondaries: RouteTarget[] = (route?.targets ?? [])
        .filter((t) => t.role === "secondary")
        .map(({ repository_connection_id, role, base_branch }) => ({
          repository_connection_id,
          role,
          base_branch,
        }));
      const body = { priority: Number(priority), match, targets: [target, ...secondaries] };
      if (route) return client.updateRoute(route.id, body);
      return client.createRoute({
        ...(board?.kind === "tracker"
          ? { pm_connection_id: board.board_id }
          : { project_id: board?.board_id }),
        ...body,
      });
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: MAP_KEY });
      onDone();
    },
  });

  const submit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate();
  };
  return (
    <form
      aria-label={route ? `Edit priority ${route.priority} route` : `Add a route to ${board?.name}`}
      onSubmit={submit}
      className="flex flex-wrap items-end gap-2"
    >
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Priority
        <input
          type="number"
          required
          min={0}
          max={1000000}
          value={priority}
          onChange={(e) => setPriority(e.target.value)}
          className={`${FIELD} w-24`}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Labels (comma-separated, empty for every item)
        <input value={labels} onChange={(e) => setLabels(e.target.value)} className={FIELD} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Repository
        <select
          required
          value={repoId}
          onChange={(e) => setRepoId(e.target.value)}
          className={FIELD}
        >
          {repos.map((r) => (
            <option key={r.id} value={r.id}>
              {r.host}/{r.path}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Base branch (optional)
        <input value={branch} onChange={(e) => setBranch(e.target.value)} className={FIELD} />
      </label>
      <Button type="submit" size="sm" disabled={save.isPending}>
        {save.isPending ? "Saving…" : "Save route"}
      </Button>
      <Button type="button" variant="ghost" size="sm" onClick={onDone}>
        Cancel
      </Button>
      <div className="basis-full">
        <Refusal error={save.error} />
      </div>
    </form>
  );
}

// --- Dry run ------------------------------------------------------------------ //

function DryRun({ client }: { client: ScfApiClient }) {
  const [ref, setRef] = useState("");
  const resolve = useMutation({ mutationFn: (trackerRef: string) => client.resolveRoute(trackerRef) });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    resolve.mutate(ref.trim());
  };
  const result = resolve.data;
  const chosen = result?.route?.targets.find((t) => t.role === "primary");
  return (
    <div className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3">
      <form aria-label="Dry run" onSubmit={submit} className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">
          Tracker item (provider:key)
          <input
            required
            minLength={3}
            value={ref}
            onChange={(e) => setRef(e.target.value)}
            placeholder="jira:PROJ-12"
            className={FIELD}
          />
        </label>
        <Button type="submit" variant="outline" disabled={resolve.isPending}>
          {resolve.isPending ? "Resolving…" : "Resolve"}
        </Button>
      </form>
      <Refusal error={resolve.error} />
      {result ? (
        <p role="status" className="text-sm text-foreground">
          {result.decision.outcome === "routed" ? (
            <>
              Goes to{" "}
              <span className="font-mono">
                {chosen?.repository ?? chosen?.repository_connection_id ?? "—"}
              </span>{" "}
              by the priority {result.route?.priority} route.
            </>
          ) : (
            <>
              {result.decision.outcome === "ambiguous" ? "Ambiguous" : "Unroutable"}:{" "}
              {result.decision.reason ?? "no route matched"}
            </>
          )}
        </p>
      ) : null}
    </div>
  );
}
