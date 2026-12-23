import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { BoardMap, RepositoryConnection, ResolveOut } from "@/lib/api/types";

import { RepositoriesView } from "./repositories-view";

function repo(over: Partial<RepositoryConnection> = {}): RepositoryConnection {
  return {
    id: "r1",
    provider: "github",
    host: "github.com",
    path: "acme/api",
    repo_id: "101",
    installation_id: "9",
    default_branch: "main",
    policy_profile_id: null,
    is_active: true,
    workspace_documents: false,
    ...over,
  };
}

const web = repo({ id: "r2", path: "acme/web", repo_id: "102" });
const old = repo({ id: "r3", path: "acme/old", repo_id: "103", is_active: false });

const route = {
  id: "rt1",
  pm_connection_id: "b1",
  project_id: null,
  priority: 10,
  match: { labels: ["backend"], jira_component: "Payments" },
  targets: [
    {
      repository_connection_id: "r1",
      repository: "github.com/acme/api",
      role: "primary" as const,
      base_branch: null,
    },
    {
      repository_connection_id: "r2",
      repository: "github.com/acme/web",
      role: "secondary" as const,
      base_branch: "develop",
    },
  ],
};

const boards: BoardMap[] = [
  {
    kind: "tracker",
    board_id: "b1",
    name: "Payments board",
    provider: "jira",
    external_project: "PAY",
    routes: [route],
  },
  {
    kind: "project",
    board_id: "p1",
    name: "Native",
    provider: "scf",
    external_project: "NAT",
    routes: [],
  },
];

const routed: ResolveOut = {
  pm_connection_id: "b1",
  decision: {
    outcome: "routed",
    route_id: "rt1",
    targets: [],
    route_ids: ["rt1"],
    reason: null,
  },
  route,
};

const role = (r: string) => vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role: r }));

function makeClient(over: Record<string, unknown> = {}): ScfApiClient {
  return {
    me: role("admin"),
    listRepositories: vi.fn(() => Promise.resolve([repo(), web, old])),
    registerRepository: vi.fn(() => Promise.resolve(repo({ id: "r9" }))),
    deactivateRepository: vi.fn(() => Promise.resolve(repo({ is_active: false }))),
    replaceRepositoryToken: vi.fn(() => Promise.resolve(repo())),
    setWorkspaceDocuments: vi.fn(() => Promise.resolve(repo({ workspace_documents: true }))),
    getRouteMap: vi.fn(() => Promise.resolve(boards)),
    createRoute: vi.fn(() => Promise.resolve(route)),
    updateRoute: vi.fn(() => Promise.resolve(route)),
    deleteRoute: vi.fn(() => Promise.resolve(undefined)),
    resolveRoute: vi.fn(() => Promise.resolve(routed)),
    ...over,
  } as unknown as ScfApiClient;
}

/** Shows the role once the shared `/auth/me` query resolves. */
function RoleProbe({ client }: { client: ScfApiClient }) {
  return <span data-testid="role-probe">{useCurrentUser(client).data?.role ?? ""}</span>;
}

function renderView(client: ScfApiClient) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return render(
    <>
      <RepositoriesView client={client} />
      <RoleProbe client={client} />
    </>,
    { wrapper },
  );
}

const refusal = (status: number, detail: string) =>
  new ApiError(status, `failed with ${status}`, { detail });

describe("RepositoriesView", () => {
  it("AC-1: lists repositories and registers one by path and default branch", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();

    const row = (await screen.findByRole("rowheader", { name: "github.com/acme/old" })).closest(
      "tr",
    ) as HTMLElement;
    expect(within(row).getByText("Inactive")).toBeInTheDocument();
    expect(within(row).queryByRole("button")).toBeNull();

    const form = screen.getByRole("form", { name: "Register a repository" });
    await user.type(within(form).getByLabelText("Path"), " acme/new ");
    await user.type(within(form).getByLabelText("Default branch (optional)"), "trunk");
    await user.click(within(form).getByRole("button", { name: "Register" }));
    expect(client.registerRepository).toHaveBeenCalledWith({
      path: "acme/new",
      default_branch: "trunk",
    });
    await waitFor(() => expect(client.listRepositories).toHaveBeenCalledTimes(2));
  });

  it("AC-1: leaves the default branch to the host when it is empty", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    const form = await screen.findByRole("form", { name: "Register a repository" });
    await user.type(within(form).getByLabelText("Path"), "acme/new");
    await user.click(within(form).getByRole("button", { name: "Register" }));
    expect(client.registerRepository).toHaveBeenCalledWith({ path: "acme/new" });
  });

  it("connects a GitLab project with a token that is not shown", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    const form = await screen.findByRole("form", { name: "Register a repository" });
    expect(within(form).queryByLabelText("Access token")).toBeNull();
    await user.selectOptions(within(form).getByLabelText("Code host"), "gitlab");
    expect(within(form).getByText(/scopes api and write_repository/)).toBeInTheDocument();
    const token = within(form).getByLabelText("Access token");
    expect(token).toHaveAttribute("type", "password");
    await user.type(within(form).getByLabelText("Path"), "acme/app");
    await user.type(token, " glpat-x ");
    await user.click(within(form).getByRole("button", { name: "Register" }));
    expect(client.registerRepository).toHaveBeenCalledWith({
      path: "acme/app",
      provider: "gitlab",
      token: "glpat-x",
    });
    await waitFor(() => expect(token).toHaveValue(""));

    await user.type(within(form).getByLabelText("Path"), "acme/two");
    await user.type(token, "glpat-y");
    await user.type(
      within(form).getByLabelText("Server address (empty for gitlab.com)"),
      "https://gitlab.example.com",
    );
    await user.click(within(form).getByRole("button", { name: "Register" }));
    expect(client.registerRepository).toHaveBeenLastCalledWith({
      path: "acme/two",
      provider: "gitlab",
      token: "glpat-y",
      base_url: "https://gitlab.example.com",
    });
  });

  it("replaces the token of a GitLab connection and says why one is refused", async () => {
    const name = "gitlab.com/acme/app";
    const replaceRepositoryToken = vi
      .fn()
      .mockRejectedValueOnce(refusal(422, "the token cannot read acme/app"))
      .mockResolvedValueOnce(repo());
    const client = makeClient({
      listRepositories: vi.fn(() =>
        Promise.resolve([
          repo(),
          repo({ id: "r4", provider: "gitlab", host: "gitlab.com", path: "acme/app" }),
        ]),
      ),
      replaceRepositoryToken,
    });
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: `Replace token ${name}` }));
    expect(screen.queryByRole("button", { name: "Replace token github.com/acme/api" })).toBeNull();
    const form = screen.getByRole("form", { name: `Replace the token of ${name}` });
    await user.type(within(form).getByLabelText("Access token"), "glpat-z");
    await user.click(within(form).getByRole("button", { name: "Save token" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("cannot read acme/app");
    await user.click(within(form).getByRole("button", { name: "Save token" }));
    await waitFor(() => expect(form).not.toBeInTheDocument());
    expect(replaceRepositoryToken).toHaveBeenLastCalledWith("r4", "glpat-z");
  });

  it("AC-1: shows the API's reason for a refused registration", async () => {
    const client = makeClient({
      registerRepository: vi.fn(() =>
        Promise.reject(refusal(422, "the GitHub App is not installed on acme/new")),
      ),
    });
    renderView(client);
    const user = userEvent.setup();
    const form = await screen.findByRole("form", { name: "Register a repository" });
    await user.type(within(form).getByLabelText("Path"), "acme/new");
    await user.click(within(form).getByRole("button", { name: "Register" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "the GitHub App is not installed on acme/new",
    );
  });

  it("AC-1: deactivates a repository after a confirm", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    await user.click(
      await screen.findByRole("button", { name: "Deactivate github.com/acme/api" }),
    );
    expect(client.deactivateRepository).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Confirm deactivate github.com/acme/api" }));
    expect(client.deactivateRepository).toHaveBeenCalledWith("r1");
  });

  it("lets an admin turn workspace documents on for a repository's runs", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    const name = "Workspace documents in runs on github.com/acme/api";
    const off = await screen.findByRole("switch", { name });
    expect(off).not.toBeChecked();
    await user.click(off);
    expect(client.setWorkspaceDocuments).toHaveBeenCalledWith("r1", true);
    await waitFor(() => expect(client.listRepositories).toHaveBeenCalledTimes(2));
  });

  it("shows a member whether workspace documents are on, without a switch", async () => {
    renderView(
      makeClient({
        me: role("member"),
        listRepositories: vi.fn(() => Promise.resolve([repo({ workspace_documents: true }), web])),
      }),
    );
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    const row = (await screen.findByRole("rowheader", { name: "github.com/acme/api" })).closest(
      "tr",
    ) as HTMLElement;
    expect(within(row).getByText("On")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("AC-2: shows each board's routes with targets as host/owner/name", async () => {
    renderView(makeClient());
    const board = await screen.findByRole("article", { name: "Board Payments board" });
    expect(within(board).getByText("jira · PAY")).toBeInTheDocument();
    expect(within(board).getByText("label backend and Jira component Payments")).toBeInTheDocument();
    expect(within(board).getByText("github.com/acme/api")).toBeInTheDocument();
    expect(within(board).getByText("github.com/acme/web")).toBeInTheDocument();
    expect(within(board).getByText("(secondary, develop)")).toBeInTheDocument();
    const native = screen.getByRole("article", { name: "Board Native" });
    expect(within(native).getByText(/No routes/)).toBeInTheDocument();
  });

  it("AC-2: adds a route to a native project board", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    const native = await screen.findByRole("article", { name: "Board Native" });
    await user.click(within(native).getByRole("button", { name: "Add route to Native" }));
    const form = within(native).getByRole("form", { name: "Add a route to Native" });
    await user.clear(within(form).getByLabelText("Priority"));
    await user.type(within(form).getByLabelText("Priority"), "5");
    await user.type(within(form).getByLabelText(/Labels/), "ui, frontend");
    await user.selectOptions(within(form).getByLabelText("Repository"), "r2");
    await user.click(within(form).getByRole("button", { name: "Save route" }));

    expect(client.createRoute).toHaveBeenCalledWith({
      project_id: "p1",
      priority: 5,
      match: { labels: ["ui", "frontend"] },
      targets: [{ repository_connection_id: "r2", role: "primary", base_branch: null }],
    });
    // inactive repositories are not offered as targets
    await waitFor(() => expect(within(native).queryByRole("form")).toBeNull());
    expect(client.getRouteMap).toHaveBeenCalledTimes(2);
  });

  it("AC-2: edits a route, keeping its other match keys and secondary targets", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit priority 10 route" }));
    const form = screen.getByRole("form", { name: "Edit priority 10 route" });
    expect(within(form).queryByRole("option", { name: "github.com/acme/old" })).toBeNull();
    await user.clear(within(form).getByLabelText(/Labels/));
    await user.type(within(form).getByLabelText(/Labels/), "api");
    await user.type(within(form).getByLabelText("Base branch (optional)"), "release");
    await user.click(within(form).getByRole("button", { name: "Save route" }));

    expect(client.updateRoute).toHaveBeenCalledWith("rt1", {
      priority: 10,
      match: { labels: ["api"], jira_component: "Payments" },
      targets: [
        { repository_connection_id: "r1", role: "primary", base_branch: "release" },
        { repository_connection_id: "r2", role: "secondary", base_branch: "develop" },
      ],
    });
  });

  it("AC-2: shows the API's reason when a route change is refused", async () => {
    const client = makeClient({
      updateRoute: vi.fn(() => Promise.reject(refusal(422, "a route names each repository once"))),
    });
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit priority 10 route" }));
    const form = screen.getByRole("form", { name: "Edit priority 10 route" });
    await user.click(within(form).getByRole("button", { name: "Save route" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "a route names each repository once",
    );
  });

  it("AC-2: removes a route after a confirm", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Remove priority 10 route" }));
    await user.click(screen.getByRole("button", { name: "Confirm remove priority 10 route" }));
    expect(client.deleteRoute).toHaveBeenCalledWith("rt1");
  });

  it("AC-3: the dry run shows the chosen repository", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    const form = screen.getByRole("form", { name: "Dry run" });
    await user.type(within(form).getByLabelText(/Tracker item/), "jira:PAY-7");
    await user.click(within(form).getByRole("button", { name: "Resolve" }));
    expect(client.resolveRoute).toHaveBeenCalledWith("jira:PAY-7");
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Goes to github.com/acme/api by the priority 10 route.",
    );
  });

  it("AC-3: the dry run shows the resolver's reason when nothing is chosen", async () => {
    const client = makeClient({
      resolveRoute: vi.fn(() =>
        Promise.resolve({
          pm_connection_id: "b1",
          decision: {
            outcome: "ambiguous",
            route_id: null,
            targets: [],
            route_ids: ["a", "b"],
            reason: "two routes match at priority 10",
          },
          route: null,
        }),
      ),
    });
    renderView(client);
    const user = userEvent.setup();
    const form = screen.getByRole("form", { name: "Dry run" });
    await user.type(within(form).getByLabelText(/Tracker item/), "jira:PAY-7");
    await user.click(within(form).getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Ambiguous: two routes match at priority 10",
    );
  });

  it("AC-3: the dry run shows an unknown item's refusal", async () => {
    const client = makeClient({
      resolveRoute: vi.fn(() => Promise.reject(refusal(404, "tracker ref not found"))),
    });
    renderView(client);
    const user = userEvent.setup();
    const form = screen.getByRole("form", { name: "Dry run" });
    await user.type(within(form).getByLabelText(/Tracker item/), "jira:NOPE-1");
    await user.click(within(form).getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("tracker ref not found");
  });

  it("AC-4: a member sees the map read-only, with no controls", async () => {
    renderView(makeClient({ me: role("member") }));
    await screen.findByText("github.com/acme/web", { selector: "li" });
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    expect(screen.getByRole("rowheader", { name: "github.com/acme/api" })).toBeInTheDocument();
    expect(screen.queryByRole("form", { name: "Register a repository" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Deactivate|Add route|Edit|Remove/ })).toBeNull();
    // the dry run is a read, so members keep it
    expect(screen.getByRole("form", { name: "Dry run" })).toBeInTheDocument();
  });
});
