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
import { ConfirmButton } from "@/components/ui/confirm-button";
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
import { rich, t } from "@/lib/i18n";
import { codeWords } from "@/lib/i18n/codes";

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
          {t("Repositories and routes")}
        </h1>
        <p className="text-sm text-muted-foreground">
          {t("The repositories SCF works on, which of them each board's items go to, and a dry run that shows where one item would go.")}
        </p>
      </div>

      <Section id="repositories-heading" title={t("Repositories")}>
        <QueryBody query={repos} what={t("Repositories")}>
          {(rows) => <RepositoriesTable repos={rows} isAdmin={isAdmin} client={client} />}
        </QueryBody>
        {isAdmin ? <RegisterForm client={client} /> : null}
      </Section>

      <Section id="route-map-heading" title={t("Route map")}>
        <QueryBody query={map} what={t("The route map")}>
          {(boards) =>
            boards.length === 0 ? (
              <EmptyState
                icon={<GitBranch aria-hidden />}
                title={t("No boards yet")}
                description={t("Connect a tracker or create a project; its routes appear here.")}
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

      <Section id="dry-run-heading" title={t("Dry run")}>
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
      <Loading label={t("Loading {what}…", { what: what.toLowerCase() })}>
        <Skeleton className="h-12 w-full" />
      </Loading>
    );
  }
  if (query.isError || query.data === undefined) {
    return (
      <ErrorState
        title={t("{what} didn't load", { what })}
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
        title={t("No repositories yet")}
        description={t("An admin registers one from GitHub or GitLab by its path.")}
      />
    );
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card">
      <table className="w-full text-left text-sm">
        <thead className="border-b border-border text-xs text-muted-foreground">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">{t("Repository")}</th>
            <th scope="col" className="px-3 py-2 font-medium">{t("Default branch")}</th>
            <th scope="col" className="px-3 py-2 font-medium">{t("Status")}</th>
            <th scope="col" className="px-3 py-2 font-medium">{t("Workspace documents in runs")}</th>
            {isAdmin ? (
              <th scope="col" className="px-3 py-2 font-medium">
                <span className="sr-only">{t("Actions")}</span>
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
      <p className="border-t border-border px-3 py-2 text-xs text-muted-foreground">
        {t("Workspace documents belong to no single repository: added files, web pages, shared drives, Jira boards and MCP servers. When this is on, SCF puts passages from them that fit the task in the agent's prompt, so they can end up in the code and the pull request. A run on several repositories needs it on for all of them.")}
      </p>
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
  const documents = useMutation({
    mutationFn: (allowed: boolean) => client.setWorkspaceDocuments(repo.id, allowed),
    // Refused or not, what the API holds now is what to show.
    onSettled: () => queryClient.invalidateQueries({ queryKey: REPOS_KEY }),
  });
  const [replacing, setReplacing] = useState(false);
  const name = `${repo.host}/${repo.path}`;
  return (
    <tr className="border-b border-border last:border-0 align-top">
      <th scope="row" className="px-3 py-2 font-mono text-xs font-normal text-foreground">
        {name}
      </th>
      <td className="px-3 py-2 font-mono text-xs">{repo.default_branch}</td>
      <td className="px-3 py-2 text-xs">{repo.is_active ? t("Active") : t("Inactive")}</td>
      <td className="px-3 py-2 text-xs">
        {isAdmin && repo.is_active ? (
          <input
            type="checkbox"
            role="switch"
            aria-label={t("Workspace documents in runs on {name}", { name })}
            checked={repo.workspace_documents}
            disabled={documents.isPending}
            onChange={(e) => documents.mutate(e.target.checked)}
            className="h-4 w-4 rounded border-input"
          />
        ) : repo.workspace_documents ? t("On") : t("Off")}
        <Refusal error={documents.error} />
      </td>
      {isAdmin ? (
        <td className="px-3 py-2">
          {repo.is_active ? (
            <ConfirmButton
              label={t("Deactivate")}
              name={name}
              pending={deactivate.isPending}
              onConfirm={() => deactivate.mutate()}
            />
          ) : null}
          {repo.is_active && repo.provider === "gitlab" ? (
            replacing ? (
              <ReplaceTokenForm repo={repo} client={client} onDone={() => setReplacing(false)} />
            ) : (
              <Button type="button" variant="ghost" size="sm" onClick={() => setReplacing(true)}>
                {t("Replace token")}{" "}<span className="sr-only">{name}</span>
              </Button>
            )
          ) : null}
          <Refusal error={deactivate.error} />
        </td>
      ) : null}
    </tr>
  );
}

function TokenField({
  value,
  onChange,
}: {
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="flex flex-col gap-1 text-xs text-muted-foreground">
      {t("Access token")}
      <input
        required
        type="password"
        autoComplete="off"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className={FIELD}
      />
    </label>
  );
}

function ReplaceTokenForm({
  repo,
  client,
  onDone,
}: {
  repo: RepositoryConnection;
  client: ScfApiClient;
  onDone: () => void;
}) {
  const [token, setToken] = useState("");
  const replace = useMutation({
    mutationFn: () => client.replaceRepositoryToken(repo.id, token.trim()),
    onSuccess: onDone,
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    replace.mutate();
  };
  return (
    <form
      aria-label={t("Replace the token of {name}", { name: `${repo.host}/${repo.path}` })}
      onSubmit={submit}
      className="flex flex-wrap items-end gap-2"
    >
      <TokenField value={token} onChange={setToken} />
      <Button type="submit" size="sm" disabled={replace.isPending}>
        {replace.isPending ? t("Checking…") : t("Save token")}
      </Button>
      <Button type="button" variant="ghost" size="sm" onClick={onDone}>
        {t("Cancel")}
      </Button>
      <div className="basis-full">
        <Refusal error={replace.error} />
      </div>
    </form>
  );
}

function RegisterForm({ client }: { client: ScfApiClient }) {
  const queryClient = useQueryClient();
  const [gitlab, setGitlab] = useState(false);
  const [path, setPath] = useState("");
  const [token, setToken] = useState("");
  const [address, setAddress] = useState("");
  const [branch, setBranch] = useState("");
  const register = useMutation({
    mutationFn: () =>
      client.registerRepository({
        path: path.trim(),
        ...(branch.trim() ? { default_branch: branch.trim() } : {}),
        ...(gitlab ? { provider: "gitlab" as const, token: token.trim() } : {}),
        ...(gitlab && address.trim() ? { base_url: address.trim() } : {}),
      }),
    onSuccess: () => {
      setPath("");
      setToken("");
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
      aria-label={t("Register a repository")}
      onSubmit={submit}
      className="flex flex-wrap items-end gap-2 rounded-lg border border-border bg-card p-3"
    >
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {t("Code host")}
        <select
          value={gitlab ? "gitlab" : "github"}
          onChange={(e) => {
            setGitlab(e.target.value === "gitlab");
            setToken("");
          }}
          className={FIELD}
        >
          <option value="github">GitHub</option>
          <option value="gitlab">GitLab</option>
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {t("Path")}
        <input
          required
          value={path}
          onChange={(e) => setPath(e.target.value)}
          placeholder={gitlab ? t("group/project") : t("owner/name")}
          className={FIELD}
        />
      </label>
      {gitlab ? (
        <>
          <TokenField value={token} onChange={setToken} />
          <label className="flex flex-col gap-1 text-xs text-muted-foreground">
            {t("Server address (empty for gitlab.com)")}
            <input
              type="url"
              value={address}
              onChange={(e) => setAddress(e.target.value)}
              className={FIELD}
            />
          </label>
        </>
      ) : null}
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {t("Default branch (optional)")}
        <input value={branch} onChange={(e) => setBranch(e.target.value)} className={FIELD} />
      </label>
      <Button type="submit" disabled={register.isPending}>
        {register.isPending ? t("Registering…") : t("Register")}
      </Button>
      {gitlab ? (
        <p className="basis-full text-xs text-muted-foreground">
          {t("Use a project access token with the Developer role and the scopes api and write_repository. In GitLab: the project's Settings > Access tokens. On gitlab.com, project and group tokens need Premium or Ultimate. SCF keeps the token in its vault and never shows it again.")}
        </p>
      ) : null}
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
    match.labels?.length ? t("label {labels}", { labels: match.labels.join(t(" or ")) }) : null,
    match.jira_component ? t("Jira component {jira_component}", { jira_component: match.jira_component }) : null,
    match.linear_team ? t("Linear team {linear_team}", { linear_team: match.linear_team }) : null,
    match.linear_project ? t("Linear project {linear_project}", { linear_project: match.linear_project }) : null,
    match.project_field
      ? t(
        "project field {field} = {value}",
        { field: match.project_field.field, value: match.project_field.value },
      )
      : null,
    match.repository ? t("issue repository {repository}", { repository: match.repository }) : null,
  ].filter(Boolean);
  return parts.length ? parts.join(t(" and ")) : t("Default route (every item)");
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
      aria-label={t("Board {name}", { name: board.name })}
      className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3"
    >
      <header className="flex flex-wrap items-baseline gap-2">
        <h3 className="text-sm font-medium text-foreground">{board.name}</h3>
        <span className="text-xs text-muted-foreground">
          {board.provider} · {board.external_project}
        </span>
      </header>
      {board.routes.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t("No routes: items on this board go nowhere.")}</p>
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
              {t("Add route")}{" "}<span className="sr-only">{t("to {name}", { name: board.name })}</span>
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
  const label = t("priority {priority} route", { priority: route.priority });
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
                ({codeWords(t.role)}
                {t.base_branch ? `, ${t.base_branch}` : ""})
              </span>
            </li>
          ))}
        </ul>
        {isAdmin && !editing ? (
          <span className="ml-auto inline-flex gap-1">
            <Button type="button" variant="ghost" size="sm" onClick={() => setEditing(true)}>
              {t("Edit")}{" "}<span className="sr-only">{label}</span>
            </Button>
            <ConfirmButton
              label={t("Remove")}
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
      aria-label={route ? t("Edit priority {priority} route", { priority: route.priority }) : t("Add a route to {name}", { name: String(board?.name) })}
      onSubmit={submit}
      className="flex flex-wrap items-end gap-2"
    >
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {t("Priority")}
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
        {t("Labels (comma-separated, empty for every item)")}
        <input value={labels} onChange={(e) => setLabels(e.target.value)} className={FIELD} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {t("Repository")}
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
        {t("Base branch (optional)")}
        <input value={branch} onChange={(e) => setBranch(e.target.value)} className={FIELD} />
      </label>
      <Button type="submit" size="sm" disabled={save.isPending}>
        {save.isPending ? t("Saving…") : t("Save route")}
      </Button>
      <Button type="button" variant="ghost" size="sm" onClick={onDone}>
        {t("Cancel")}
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
      <form aria-label={t("Dry run")} onSubmit={submit} className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">
          {t("Tracker item (provider:key)")}
          <input
            required
            minLength={3}
            value={ref}
            onChange={(e) => setRef(e.target.value)}
            placeholder={t("jira:PROJ-12")}
            className={FIELD}
          />
        </label>
        <Button type="submit" variant="outline" disabled={resolve.isPending}>
          {resolve.isPending ? t("Resolving…") : t("Resolve")}
        </Button>
      </form>
      <Refusal error={resolve.error} />
      {result ? (
        <p role="status" className="text-sm text-foreground">
          {result.decision.outcome === "routed" ? (
            <>
              {rich(
                "Goes to {repository} by the priority {priority} route.",
                {
                  repository: <span className="font-mono">
                {chosen?.repository ?? chosen?.repository_connection_id ?? "—"}
              </span>,
                  priority: result.route?.priority,
                },
              )}
            </>
          ) : (
            <>
              {result.decision.outcome === "ambiguous" ? t("Ambiguous: {reason}", { reason: result.decision.reason ?? t("no route matched") }) : t("Unroutable: {reason}", { reason: result.decision.reason ?? t("no route matched") })}
            </>
          )}
        </p>
      ) : null}
    </div>
  );
}
