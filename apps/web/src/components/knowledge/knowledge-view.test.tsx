import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type {
  KnowledgeDocumentResponse,
  KnowledgePassage,
  KnowledgeReading,
  KnowledgeSearchRequest,
  KnowledgeSearchResponse,
  KnowledgeSourceSummary,
} from "@/lib/api/types";

import { KnowledgeView } from "./knowledge-view";

function source(over: Partial<KnowledgeSourceSummary> = {}): KnowledgeSourceSummary {
  return {
    id: "s1",
    name: "forge repo",
    kind: "repo",
    uri: "github.com/o/forge",
    tracker: null,
    drive: null,
    syncable: false,
    sync_mode: "full",
    sync_status: null,
    sync_error: null,
    last_synced_at: "2026-11-01T00:00:00Z",
    last_synced_commit: "0123456789abcdef0123456789abcdef01234567",
    freshness_sla_minutes: 60,
    stale: true,
    chunk_count: 340,
    embedded_chunk_count: 12,
    newest_chunk_at: "2026-11-01T00:00:00Z",
    refresh_minutes: null,
    next_refresh_at: null,
    failures: 0,
    ...over,
  };
}

function reading(over: Partial<KnowledgeReading> = {}): KnowledgeReading {
  return {
    pages_per_day: 0,
    versions_kept: 5,
    read_scans: false,
    read_recordings: false,
    pages_today: 0,
    cost_usd: 0,
    documents: {},
    model_configured: true,
    ...over,
  };
}

const tracker = source({
  id: "s2",
  name: "forge tracker",
  kind: "url",
  uri: "https://github.com/o/forge",
  tracker: "github",
  syncable: true,
  last_synced_at: null,
  last_synced_commit: null,
  stale: false,
  freshness_sla_minutes: null,
  chunk_count: 0,
  embedded_chunk_count: 0,
  newest_chunk_at: null,
});

function passage(over: Partial<KnowledgePassage> = {}): KnowledgePassage {
  return {
    id: "c1",
    source_id: "s1",
    source_uri: "github.com/o/forge",
    path: "docs/rotation.md",
    content: "Tokens rotate daily.",
    chunk_type: "markdown",
    score: 0.0325,
    rerank_score: null,
    metadata: { source_kind: "repo" },
    source: "repo:github.com/o/forge:docs/rotation.md",
    ...over,
  };
}

const hostile =
  '<script>window.pwned = true</script> **bold** [click](javascript:alert(1)) <img src=x onerror="alert(1)">';

const searchResponse: KnowledgeSearchResponse = {
  results: [
    passage(),
    passage({
      id: "c2",
      source_id: "s2",
      source_uri: "https://github.com/o/forge",
      path: "issues/9",
      content: hostile,
      url: "https://github.com/o/forge/issues/9",
      metadata: { source_kind: "url" },
      source: "url:https://github.com/o/forge:issues/9",
    }),
    passage({
      id: "c3",
      path: `commits/${"c".repeat(40)}`,
      content: "Tune rotation policy",
      source: `repo:github.com/o/forge:commits/${"c".repeat(40)}`,
    }),
  ],
  legs: ["bm25"],
  vector_leg: "unconfigured",
  rerank: "off",
  next_offset: null,
};

const documentResponse: KnowledgeDocumentResponse = {
  source_id: "s1",
  source: "github.com/o/forge",
  path: "docs/rotation.md",
  passages: [
    passage({ id: "d1", content: "docs/rotation.md › Rotation\n# Rotation\nTokens rotate daily." }),
  ],
  tokens: 12,
  total_chunks: 3,
  truncated: true,
  next_cursor: "1.v1",
};

function makeClient(over: Record<string, unknown> = {}): ScfApiClient {
  return {
    me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role: "member" })),
    listKnowledgeSources: vi.fn(() => Promise.resolve([source(), tracker])),
    syncKnowledgeSource: vi.fn(() => Promise.resolve({ status: "enqueued", source_id: "s1" })),
    searchKnowledge: vi.fn(() => Promise.resolve(searchResponse)),
    getKnowledgeDocument: vi.fn(() => Promise.resolve(documentResponse)),
    getSourceReading: vi.fn(() => Promise.resolve(reading())),
    listPmConnections: vi.fn(() => Promise.resolve([])),
    getKnowledgeHistory: vi.fn(() => Promise.resolve({ days: 365 })),
    listWorldDocuments: vi.fn(() => Promise.resolve({ items: [], next_cursor: null })),
    ...over,
  } as unknown as ScfApiClient;
}

function renderView(client: ScfApiClient, extra?: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return render(
    <>
      <KnowledgeView client={client} />
      {extra}
    </>,
    { wrapper },
  );
}

/** Shows the role once the shared `/auth/me` query resolves: the table re-renders with it. */
function RoleProbe({ client }: { client: ScfApiClient }) {
  return <span data-testid="role-probe">{useCurrentUser(client).data?.role ?? ""}</span>;
}

const asAdmin = () =>
  vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role: "admin" }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

async function searchFor(query: string) {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Search knowledge"), query);
  await user.click(screen.getByRole("button", { name: "Search" }));
  await screen.findByTestId("knowledge-legs");
  return user;
}

describe("KnowledgeView", () => {
  it("lists sources with embedding coverage and a stale badge", async () => {
    const client = makeClient();
    renderView(client);

    const row = (await screen.findByText("forge repo", { selector: "div" })).closest("tr") as HTMLElement;
    expect(within(row).getByText("12 of 340 embedded")).toBeInTheDocument();
    expect(
      within(row).getByRole("meter", { name: "Embedding coverage for forge repo" }),
    ).toHaveAttribute("aria-valuenow", "4");
    expect(within(row).getByText("Stale")).toBeInTheDocument();
    expect(within(row).getByText("0123456789ab")).toBeInTheDocument();

    const trackerRow = screen.getByText("forge tracker", { selector: "div" }).closest("tr") as HTMLElement;
    expect(within(trackerRow).queryByText("Stale")).toBeNull();
    expect(within(trackerRow).getByText(/github tracker/)).toBeInTheDocument();
    expect(within(trackerRow).getByText("Never")).toBeInTheDocument();
    expect(within(trackerRow).getByText("0 of 0 embedded")).toBeInTheDocument();
  });

  it("never shows Sync now to a member once /auth/me has resolved", async () => {
    const client = makeClient();
    renderView(client, <RoleProbe client={client} />);
    await screen.findByText("forge tracker", { selector: "div" }); // a syncable row: an admin would see the button
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    expect(screen.queryByRole("button", { name: /Sync/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Delete/ })).toBeNull();
  });

  it("lets an admin delete a source after confirming, until the worker has removed it", async () => {
    const listKnowledgeSources = vi
      .fn()
      .mockResolvedValueOnce([source(), tracker])
      .mockResolvedValue([tracker]);
    const client = makeClient({
      me: asAdmin(),
      listKnowledgeSources,
      deleteKnowledgeSource: vi.fn(() => Promise.resolve({ status: "enqueued", source_id: "s1" })),
    });
    renderView(client);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Delete forge repo" }));
    expect(client.deleteKnowledgeSource).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Confirm delete forge repo" }));

    expect(client.deleteKnowledgeSource).toHaveBeenCalledWith("s1");
    await waitFor(() => expect(screen.queryByText("forge repo", { selector: "div" })).toBeNull());
    expect(screen.getByText("forge tracker", { selector: "div" })).toBeInTheDocument();
  });

  it("says why a source was not deleted, and keeps it", async () => {
    const client = makeClient({
      me: asAdmin(),
      deleteKnowledgeSource: vi.fn(() =>
        Promise.reject(
          new ApiError(409, "DELETE /knowledge/sources/s1 failed with 409", {
            detail: "sync run r1 of this source is running",
          }),
        ),
      ),
    });
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Delete forge repo" }));
    await user.click(screen.getByRole("button", { name: "Confirm delete forge repo" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "sync run r1 of this source is running",
    );
    expect(screen.getByRole("button", { name: "Confirm delete forge repo" })).toBeEnabled();
  });

  const jira = { ...tracker, id: "s4", name: "jira tracker", tracker: "jira", syncable: false };

  it("offers Sync now to an admin only on syncable rows and refreshes the row", async () => {
    const listKnowledgeSources = vi
      .fn()
      .mockResolvedValueOnce([source(), tracker, jira])
      .mockResolvedValue([
        source(),
        { ...tracker, last_synced_at: "2026-11-02T00:00:00Z", chunk_count: 5, embedded_chunk_count: 5 },
        jira,
      ]);
    const client = makeClient({ me: asAdmin(), listKnowledgeSources });
    renderView(client);

    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Sync now forge tracker" });
    const repoRow = screen.getByText("forge repo", { selector: "div" }).closest("tr") as HTMLElement;
    expect(within(repoRow).queryByRole("button", { name: /Sync/ })).toBeNull(); // the endpoint can't sync it by id
    const jiraRow = screen.getByText("jira tracker", { selector: "div" }).closest("tr") as HTMLElement;
    expect(within(jiraRow).queryByRole("button", { name: /Sync/ })).toBeNull(); // a url source, but not syncable
    await user.click(button);

    expect(client.syncKnowledgeSource).toHaveBeenCalledWith("s2");
    expect(await screen.findByText("5 of 5 embedded")).toBeInTheDocument();
    expect(listKnowledgeSources).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Sync requested")).toBeInTheDocument();
  });

  it("keeps each row's sync state its own, busy and named while pending", async () => {
    const pending = deferred<unknown>();
    const second = { ...tracker, id: "s3", name: "docs tracker" };
    const client = makeClient({
      me: asAdmin(),
      listKnowledgeSources: vi.fn(() => Promise.resolve([source(), tracker, second])),
      syncKnowledgeSource: vi.fn(() => pending.promise),
    });
    renderView(client);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Sync now forge tracker" }));

    const busy = screen.getByRole("button", { name: "Syncing… forge tracker" });
    expect(busy).toHaveAttribute("aria-busy", "true");
    expect(busy).toBeDisabled();
    const other = screen.getByRole("button", { name: "Sync now docs tracker" });
    expect(other).toHaveAttribute("aria-busy", "false");
    expect(other).toBeEnabled();

    await act(async () => pending.resolve({ status: "enqueued", source_id: "s2" }));
    const trackerRow = busy.closest("tr") as HTMLElement;
    const docsRow = other.closest("tr") as HTMLElement;
    expect(await within(trackerRow).findByText("Sync requested")).toBeInTheDocument();
    expect(within(docsRow).queryByText("Sync requested")).toBeNull();
  });

  it("lets an admin add a local checkout as a source, then sync it by id", async () => {
    const local = source({ id: "s5", name: "app", uri: "example-app", syncable: true });
    const listKnowledgeSources = vi
      .fn()
      .mockResolvedValueOnce([source()])
      .mockResolvedValue([source(), local]);
    const client = makeClient({
      me: asAdmin(),
      listKnowledgeSources,
      createLocalKnowledgeSource: vi.fn(() => Promise.resolve(local)),
    });
    renderView(client);
    const user = userEvent.setup();

    await user.type(await screen.findByLabelText("Checkout path"), "example-app");
    await user.type(screen.getByLabelText("Name (optional)"), "app");
    await user.click(screen.getByRole("button", { name: "Add source" }));

    expect(client.createLocalKnowledgeSource).toHaveBeenCalledWith("example-app", "app");
    expect(await screen.findByText(/Added app\./)).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Sync now app" }));
    expect(client.syncKnowledgeSource).toHaveBeenCalledWith("s5");
    expect(screen.getByLabelText("Checkout path")).toHaveValue("");
  });

  it("shows why a local checkout was refused, and hides the form from a member", async () => {
    const refusing = makeClient({
      me: asAdmin(),
      createLocalKnowledgeSource: vi.fn(() =>
        Promise.reject(
          new ApiError(403, "POST /knowledge/sources failed with 403", {
            detail: "path is outside the workspace's sync directory",
          }),
        ),
      ),
    });
    const { unmount } = renderView(refusing);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Checkout path"), "../elsewhere");
    await user.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "path is outside the workspace's sync directory",
    );
    unmount();

    const member = makeClient();
    renderView(member, <RoleProbe client={member} />);
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    expect(screen.queryByLabelText("Checkout path")).toBeNull();
  });

  it("lets an admin add a feed and choose how often it is read", async () => {
    const feed = source({ id: "s7", name: "example.com/news.xml", kind: "url", syncable: true });
    const client = makeClient({
      me: asAdmin(),
      createWebKnowledgeSource: vi.fn(() => Promise.resolve(feed)),
    });
    renderView(client);
    const user = userEvent.setup();

    await user.type(await screen.findByLabelText("Web address"), "https://example.com/news.xml");
    await user.selectOptions(screen.getByLabelText("What is there"), "Feed (RSS or Atom)");
    await user.selectOptions(screen.getByLabelText("Read again"), "Hourly");
    await user.click(screen.getByRole("button", { name: "Add address" }));

    expect(client.createWebKnowledgeSource).toHaveBeenCalledWith(
      "https://example.com/news.xml",
      "feed",
      60,
    );
    expect(await screen.findByText(/Added example\.com\/news\.xml\./)).toBeInTheDocument();
  });

  it("adds a board's issues only once the person agrees that everyone can read them", async () => {
    const board = source({ id: "s9", name: "Platform issues", tracker: "jira", syncable: true });
    const connection = {
      id: "c1",
      provider: "jira",
      name: "Platform",
      external_project_key: "ENG",
      status: "connected",
    };
    const client = makeClient({
      me: asAdmin(),
      createBoardKnowledgeSource: vi.fn(() => Promise.resolve(board)),
      listPmConnections: vi.fn(() =>
        Promise.resolve([
          connection,
          { ...connection, id: "c2", provider: "trello", name: "Cards" },
          { ...connection, id: "c3", name: "Old", status: "disabled" },
        ]),
      ),
    });
    renderView(client);
    const user = userEvent.setup();

    const select = await screen.findByLabelText("Board");
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Choose a board",
      "Platform (ENG)",
    ]);
    await user.selectOptions(select, "c1");
    const add = screen.getByRole("button", { name: "Add board" });
    expect(add).toBeDisabled();
    await user.click(
      screen.getByRole("checkbox", { name: /Everyone in this workspace will be able to read/ }),
    );
    await user.click(add);

    expect(client.createBoardKnowledgeSource).toHaveBeenCalledWith("c1", 1440);
    expect(await screen.findByText(/Added Platform issues\./)).toBeInTheDocument();
  });

  it("checks a drive, adds it, and never shows what was typed for another service", async () => {
    const drive = source({ id: "s10", name: "papers", drive: "s3", syncable: true });
    const client = makeClient({
      me: asAdmin(),
      checkDrive: vi.fn(() => Promise.resolve({ names: ["team/plan.md"] })),
      createDriveKnowledgeSource: vi.fn(() => Promise.resolve(drive)),
    });
    const user = userEvent.setup();
    renderView(client);
    const kind = await screen.findByLabelText("Service");
    await user.selectOptions(kind, "webdav");
    await user.type(screen.getByLabelText("App password"), "first");
    await user.selectOptions(kind, "s3");
    await user.type(screen.getByLabelText("Address of the service"), "https://s3.example.com ");
    await user.type(screen.getByLabelText("Bucket"), "papers");
    const check = screen.getByRole("button", { name: "Check" });
    expect(check).toBeDisabled();
    await user.type(screen.getByLabelText("Access key"), "someone");
    const secret = screen.getByLabelText("Secret key");
    expect(secret).toHaveAttribute("type", "password");
    await user.type(secret, "second");
    const body = {
      connector: "s3",
      url: "https://s3.example.com",
      bucket: "papers",
      access_key: "someone",
      secret_key: "second",
    };

    await user.click(check);
    expect(client.checkDrive).toHaveBeenCalledWith(body);
    expect(await screen.findByText("team/plan.md")).toBeInTheDocument();
    const add = screen.getByRole("button", { name: "Add drive" });
    expect(add).toBeDisabled();
    await user.click(
      screen.getByRole("checkbox", { name: /Everyone in this workspace will be able to read/ }),
    );
    await user.click(add);
    expect(client.createDriveKnowledgeSource).toHaveBeenCalledWith(body, 1440);
    expect(await screen.findByText(/Added papers\./)).toBeInTheDocument();
    expect(screen.queryByLabelText("Secret key")).toBeNull();
  });

  it("gives a drive another key, and only a drive", async () => {
    const drive = source({ id: "s10", name: "Cloud", drive: "webdav", syncable: true });
    const client = makeClient({
      me: asAdmin(),
      listKnowledgeSources: vi.fn(() => Promise.resolve([source(), drive])),
      changeDriveKey: vi.fn(() => Promise.resolve()),
    });
    const user = userEvent.setup();
    renderView(client);
    await user.click(await screen.findByRole("button", { name: "Change the key of Cloud" }));
    expect(screen.getAllByRole("button", { name: /Change the key/ })).toHaveLength(1);
    const form = within(screen.getByRole("form", { name: "New key of Cloud" }));
    expect(form.queryByLabelText("Address of the folder")).toBeNull();
    await user.type(form.getByLabelText("User name"), "bob");
    await user.type(form.getByLabelText("App password"), "new");
    await user.click(form.getByRole("button", { name: "Save key" }));
    expect(client.changeDriveKey).toHaveBeenCalledWith("s10", { user: "bob", password: "new" });
    expect(await screen.findByText(/The next sync uses it/)).toBeInTheDocument();
  });

  it("shows why a source failed and when it is tried again, and changes how often", async () => {
    const failing = source({
      id: "s8",
      name: "example.com/guide",
      kind: "url",
      syncable: true,
      sync_status: "failed",
      sync_error: "the server said 503",
      refresh_minutes: 60,
      next_refresh_at: "2026-11-01T04:00:00Z",
      failures: 2,
    });
    const client = makeClient({
      me: asAdmin(),
      listKnowledgeSources: vi.fn(() => Promise.resolve([failing])),
      updateKnowledgeSource: vi.fn(() =>
        Promise.reject(new ApiError(422, "PATCH failed", { detail: "sync it once first" })),
      ),
    });
    renderView(client);
    const user = userEvent.setup();

    expect(await screen.findByText("Last sync failed: the server said 503")).toBeInTheDocument();
    expect(screen.getByText(/Failed 2 times in a row\. Next try/)).toBeInTheDocument();
    const often = await screen.findByLabelText("Read again example.com/guide");
    expect(often).toHaveValue("60");
    await user.selectOptions(often, "By hand");
    expect(client.updateKnowledgeSource).toHaveBeenCalledWith("s8", null);
    expect(await screen.findByRole("alert")).toHaveTextContent("sync it once first");
  });

  it("shows a member when a source is read next, without the choice", async () => {
    const client = makeClient({
      listKnowledgeSources: vi.fn(() =>
        Promise.resolve([
          source({
            syncable: true,
            refresh_minutes: 1440,
            next_refresh_at: "2026-11-01T04:00:00Z",
          }),
        ]),
      ),
    });
    renderView(client);
    expect(await screen.findByText(/^Next/, { selector: "p" })).toBeInTheDocument();
    expect(screen.queryByLabelText(/Read again/)).toBeNull();
    expect(screen.queryByLabelText("Web address")).toBeNull();
  });

  it("adds the issues and pull requests of a connected GitHub repository", async () => {
    const repo = (id: string, path: string, over = {}) => ({
      id,
      provider: "github",
      host: "github.com",
      path,
      repo_id: "1",
      installation_id: null,
      default_branch: "main",
      policy_profile_id: null,
      is_active: true,
      ...over,
    });
    const created = source({ id: "s6", name: "acme/widgets issues", tracker: "github" });
    const createIssuesKnowledgeSource = vi.fn(() => Promise.resolve(created));
    const client = makeClient({
      me: asAdmin(),
      createIssuesKnowledgeSource,
      listRepositories: vi.fn(() =>
        Promise.resolve([
          repo("r1", "acme/widgets"),
          repo("r2", "acme/old", { is_active: false }),
          repo("r3", "acme/elsewhere", { provider: "gitlab" }),
        ]),
      ),
    });
    renderView(client);
    const user = userEvent.setup();

    const what = await screen.findByLabelText("What to read");
    expect(within(what).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Files",
      "Issues and pull requests",
    ]);
    await user.selectOptions(what, "Issues and pull requests");
    expect(screen.queryByLabelText("Checkout path")).toBeNull();
    await screen.findByRole("option", { name: "acme/widgets" });
    expect(screen.queryByRole("option", { name: "acme/old" })).toBeNull();
    expect(screen.queryByRole("option", { name: "acme/elsewhere" })).toBeNull();
    await user.selectOptions(screen.getByLabelText("Repository"), "acme/widgets");
    await user.click(screen.getByRole("button", { name: "Add source" }));

    expect(createIssuesKnowledgeSource).toHaveBeenCalledWith("r1", undefined);
    expect(await screen.findByText(/Added acme\/widgets issues\./)).toBeInTheDocument();
  });

  it("shows why the last sync of a source failed", async () => {
    renderView(
      makeClient({
        listKnowledgeSources: vi.fn(() =>
          Promise.resolve([
            { ...tracker, sync_status: "failed", sync_error: "tracker_not_connected: no GitHub" },
          ]),
        ),
      }),
    );
    expect(
      await screen.findByText("Last sync failed: tracker_not_connected: no GitHub"),
    ).toBeInTheDocument();
  });

  it("shows a sync refusal on its row", async () => {
    const client = makeClient({
      me: asAdmin(),
      syncKnowledgeSource: vi.fn(() =>
        Promise.reject(
          new ApiError(404, "POST /knowledge/sync failed with 404", {
            detail: "knowledge source not found",
          }),
        ),
      ),
    });
    renderView(client);
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Sync now forge tracker" });
    await user.click(button);
    const trackerRow = button.closest("tr") as HTMLElement;
    expect(await within(trackerRow).findByRole("alert")).toHaveTextContent(
      "knowledge source not found",
    );
  });

  it("starts every source off, and lets an admin switch one on with its daily limit", async () => {
    const user = userEvent.setup();
    const setSourceReading = vi.fn((_id: string, pages: number) =>
      Promise.resolve(reading({ pages_per_day: pages })),
    );
    renderView(
      makeClient({
        me: asAdmin(),
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        setSourceReading,
      }),
    );
    const toggle = await screen.findByRole("switch", { name: "Read forge repo for facts" });
    expect(toggle).not.toBeChecked();
    expect(screen.getByText("Not read for facts")).toBeInTheDocument();
    const limit = screen.getByRole("spinbutton", { name: "pages a day for forge repo" });
    expect(limit).toHaveValue(100);

    await user.clear(limit);
    expect(toggle).toBeDisabled();
    await user.type(limit, "25");
    await user.click(toggle);
    expect(setSourceReading).toHaveBeenCalledWith("s1", 25, 5);
    expect(await screen.findByText("0 of 25 pages read today")).toBeInTheDocument();

    await user.clear(limit);
    await user.type(limit, "40");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(setSourceReading).toHaveBeenLastCalledWith("s1", 40, 5);
    expect(await screen.findByText("0 of 40 pages read today")).toBeInTheDocument();

    await user.click(toggle);
    expect(setSourceReading).toHaveBeenLastCalledWith("s1", 0, 5);
    expect(await screen.findByText("Not read for facts")).toBeInTheDocument();
  });

  it("lets an admin switch scans on once the source is read", async () => {
    const setSourceReading = vi.fn((_id: string, pages: number, _kept: number, also = {}) =>
      Promise.resolve(reading({ pages_per_day: pages, ...also })),
    );
    renderView(
      makeClient({
        me: asAdmin(),
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        setSourceReading,
      }),
    );
    const user = userEvent.setup();
    const name = "Read scans and pictures of forge repo";
    const read = await screen.findByRole("switch", { name: "Read forge repo for facts" });
    expect(screen.queryByRole("switch", { name })).toBeNull();
    await user.click(read);
    await user.click(await screen.findByRole("switch", { name }));
    expect(setSourceReading).toHaveBeenLastCalledWith("s1", 100, 5, { read_scans: true });
    await waitFor(() => expect(screen.getByRole("switch", { name })).toBeChecked());
  });

  it("lets an admin switch recordings on for what is added by hand", async () => {
    const setSourceReading = vi.fn((_id: string, pages: number, _kept: number, also = {}) =>
      Promise.resolve(reading({ pages_per_day: pages, ...also })),
    );
    renderView(
      makeClient({
        me: asAdmin(),
        listKnowledgeSources: vi.fn(() =>
          Promise.resolve([source(), source({ id: "s2", name: "Added by hand", uri: "scf:added" })]),
        ),
        getSourceReading: vi.fn(() => Promise.resolve(reading({ pages_per_day: 10 }))),
        setSourceReading,
      }),
    );
    await screen.findByRole("switch", { name: "Read scans and pictures of forge repo" });
    const [recordings, ...others] = await screen.findAllByRole("switch", { name: /^Write out/ });
    expect(others).toEqual([]);
    expect(recordings).toHaveAccessibleName("Write out recordings of Added by hand");
    await userEvent.setup().click(recordings!);
    expect(setSourceReading).toHaveBeenLastCalledWith("s2", 10, 5, { read_recordings: true });
  });

  it("shows a member the reading without a switch", async () => {
    const client = makeClient({
      listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
      getSourceReading: vi.fn(() =>
        Promise.resolve(reading({ pages_per_day: 100, pages_today: 7, cost_usd: 0.0123 })),
      ),
    });
    renderView(client, <RoleProbe client={client} />);
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    expect(await screen.findByText("7 of 100 pages read today")).toBeInTheDocument();
    expect(screen.getByText("$0.0123 so far")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();
    expect(screen.queryByRole("spinbutton")).not.toBeInTheDocument();
  });

  it("says when the daily limit stopped reading, and which documents failed and why", async () => {
    const user = userEvent.setup();
    const listWorldDocuments = vi.fn(() =>
      Promise.resolve({
        items: [{ id: "d1", path: "docs/a.md", status: "failed", error: "the model is down" }],
      }),
    );
    renderView(
      makeClient({
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        getSourceReading: vi.fn(() =>
          Promise.resolve(
            reading({ pages_per_day: 10, pages_today: 8, documents: { waiting: 3, failed: 1 } }),
          ),
        ),
        listWorldDocuments,
      }),
    );
    expect(
      await screen.findByText("The daily limit is reached. Reading goes on tomorrow (UTC)."),
    ).toBeInTheDocument();
    expect(screen.getByText("Documents left to read: 3")).toBeInTheDocument();
    await user.click(screen.getByText("1 could not be read"));
    expect(await screen.findByText(/the model is down/)).toBeInTheDocument();
    expect(listWorldDocuments).toHaveBeenCalledWith({ source: "s1", status: "failed" });
  });

  it("lets an admin set how many versions of a document are kept", async () => {
    const user = userEvent.setup();
    const setSourceReading = vi.fn((_id: string, pages: number, versions: number) =>
      Promise.resolve(reading({ pages_per_day: pages, versions_kept: versions })),
    );
    renderView(
      makeClient({
        me: asAdmin(),
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        setSourceReading,
      }),
    );
    const kept = await screen.findByRole("spinbutton", {
      name: "versions kept of each document of forge repo",
    });
    expect(kept).toHaveValue(5);
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();

    await user.clear(kept);
    await user.type(kept, "51");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.clear(kept);
    await user.type(kept, "2");
    await user.click(screen.getByRole("button", { name: "Save" }));
    // Reading stays off.
    expect(setSourceReading).toHaveBeenCalledWith("s1", 0, 2);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument(),
    );
  });

  it("deletes a document after asking, and brings it back with Undo", async () => {
    const user = userEvent.setup();
    let deletedAt: string | null = null;
    // The library below asks for every source's documents; this is about the row's own list.
    const listWorldDocuments = vi.fn((query: { source?: string }) =>
      Promise.resolve({
        items: !query.source ? [] : [
          {
            id: "d1",
            path: "docs/a.md",
            source_ref: "knowledge:s1/docs/a.md",
            version: 2,
            status: "done",
            error: null,
            created_at: "2026-12-01T00:00:00Z",
            deleted_at: deletedAt,
            can_restore: deletedAt !== null,
          },
        ],
      }),
    );
    const client = makeClient({
      listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
      getSourceReading: vi.fn(() => Promise.resolve(reading({ documents: { done: 1 } }))),
      listWorldDocuments,
      deleteWorldDocument: vi.fn(() => {
        deletedAt = "2026-12-02T00:00:00Z";
        return Promise.resolve({});
      }),
      restoreWorldDocument: vi.fn(() => {
        deletedAt = null;
        return Promise.resolve({});
      }),
    });
    renderView(client);

    await user.click(await screen.findByText("Documents"));
    expect(await screen.findByRole("link", { name: "docs/a.md" })).toHaveAttribute(
      "href",
      "/world/documents/d1",
    );
    expect(listWorldDocuments).toHaveBeenCalledWith({ source: "s1", latest: true, limit: 200 });

    await user.click(await screen.findByRole("button", { name: "Delete docs/a.md" }));
    expect(client.deleteWorldDocument).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Confirm delete docs/a.md" }));
    expect(client.deleteWorldDocument).toHaveBeenCalledWith("d1");

    await user.click(await screen.findByRole("button", { name: "Undo deleting docs/a.md" }));
    expect(client.restoreWorldDocument).toHaveBeenCalledWith("d1");
    expect(await screen.findByRole("button", { name: "Delete docs/a.md" })).toBeInTheDocument();
  });

  it("offers a viewer no deleting, and no Undo for a document its source no longer has", async () => {
    const user = userEvent.setup();
    const listed = (role: string) =>
      makeClient({
        me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        getSourceReading: vi.fn(() => Promise.resolve(reading({ documents: { done: 1 } }))),
        listWorldDocuments: vi.fn((query: { source?: string }) =>
          Promise.resolve({
            items: (query.source ? ["gone.md", "here.md"] : []).map((path) => ({
              id: path,
              path,
              source_ref: path,
              version: 1,
              status: "done",
              error: null,
              created_at: "2026-12-01T00:00:00Z",
              deleted_at: path === "gone.md" ? "2026-12-02T00:00:00Z" : null,
              can_restore: false,
            })),
          }),
        ),
      });
    const { unmount } = renderView(listed("member"));
    await user.click(await screen.findByText("Documents"));
    expect(await screen.findByRole("button", { name: "Delete here.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Undo|Delete gone/ })).not.toBeInTheDocument();
    unmount();

    const viewer = listed("viewer");
    renderView(viewer, <RoleProbe client={viewer} />);
    await user.click(await screen.findByText("Documents"));
    await screen.findByText("here.md");
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("viewer"));
    expect(screen.queryByRole("button", { name: /Delete/ })).not.toBeInTheDocument();
  });

  it("says that no model is configured, and why a limit was not saved", async () => {
    const user = userEvent.setup();
    renderView(
      makeClient({
        me: asAdmin(),
        listKnowledgeSources: vi.fn(() => Promise.resolve([source()])),
        getSourceReading: vi.fn(() =>
          Promise.resolve(reading({ pages_per_day: 10, model_configured: false })),
        ),
        setSourceReading: vi.fn(() => Promise.reject(new ApiError(403, "PUT failed with 403", { detail: "admins only" }))),
      }),
    );
    expect(
      await screen.findByText("No model is configured, so nothing is read."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("switch", { name: "Read forge repo for facts" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("admins only");
  });

  it("states which legs ran, unconfigured included, and filters by kind", async () => {
    const client = makeClient();
    renderView(client);
    const user = userEvent.setup();
    await user.selectOptions(screen.getByLabelText("Source kind"), "repo");
    await searchFor("rotation");

    const legs = screen.getByTestId("knowledge-legs");
    expect(legs).toHaveTextContent("Legs that ran: bm25");
    expect(legs).toHaveTextContent("vector leg: unconfigured (no embedder: keyword search only)");
    expect(legs).toHaveTextContent("reranker: off");
    expect(client.searchKnowledge).toHaveBeenCalledWith({
      query: "rotation",
      scope: { source_types: ["repo"] },
    });
  });

  it("filters by source, path and date, and shows the next page below the first", async () => {
    const searchKnowledge = vi.fn((req: KnowledgeSearchRequest) =>
      Promise.resolve(
        req.offset === undefined
          ? { ...searchResponse, results: [passage()], next_offset: 1 }
          : { ...searchResponse, results: [passage({ id: "c9", path: "docs/more.md" })] },
      ),
    );
    renderView(makeClient({ searchKnowledge }));
    const user = userEvent.setup();
    // The list of documents has a filter by source of its own.
    const form = within(screen.getByRole("region", { name: "Search" }));
    await form.findByRole("option", { name: "forge tracker" });
    await user.selectOptions(form.getByLabelText("Source"), "forge tracker");
    await user.type(screen.getByLabelText("File path"), "docs/");
    fireEvent.change(screen.getByLabelText("Indexed from"), { target: { value: "2026-11-01" } });
    fireEvent.change(screen.getByLabelText("Indexed until"), { target: { value: "2026-11-02" } });
    await searchFor("rotation");

    const scope = {
      source_ids: ["s2"],
      path_globs: ["docs/"],
      indexed_after: new Date(2026, 10, 1).toISOString(),
      // The last day counts whole.
      indexed_before: new Date(2026, 10, 3).toISOString(),
    };
    expect(searchKnowledge).toHaveBeenLastCalledWith({
      query: "rotation",
      scope,
      offset: undefined,
    });
    await user.click(await screen.findByRole("button", { name: "Show more results" }));
    expect(await screen.findByRole("button", { name: "docs/more.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "docs/rotation.md" })).toBeInTheDocument();
    expect(searchKnowledge).toHaveBeenLastCalledWith({ query: "rotation", scope, offset: 1 });
    expect(screen.queryByRole("button", { name: "Show more results" })).toBeNull();
  });

  it("reads a long document on to its end", async () => {
    const getKnowledgeDocument = vi.fn((_source: string, _path: string, part: { cursor?: string }) =>
      Promise.resolve(
        part.cursor
          ? {
              ...documentResponse,
              passages: [passage({ id: "d2", content: "The end." })],
              truncated: false,
              next_cursor: null,
            }
          : documentResponse,
      ),
    );
    renderView(makeClient({ getKnowledgeDocument }));
    const user = await searchFor("rotation");
    await user.click(screen.getByRole("button", { name: "docs/rotation.md" }));
    await user.click(await screen.findByRole("button", { name: "Read on" }));

    expect(await screen.findByText("The end.")).toBeInTheDocument();
    expect(screen.getByText(/# Rotation/)).toBeInTheDocument();
    expect(getKnowledgeDocument).toHaveBeenLastCalledWith("s1", "docs/rotation.md", { cursor: "1.v1" });
    expect(screen.queryByRole("button", { name: "Read on" })).toBeNull();
  });

  it("states a reranker fallback plainly", async () => {
    renderView(
      makeClient({
        searchKnowledge: vi.fn(() =>
          Promise.resolve({
            ...searchResponse,
            legs: ["bm25", "vector"],
            vector_leg: "configured",
            rerank: "fallback",
          }),
        ),
      }),
    );
    await searchFor("rotation");
    expect(screen.getByTestId("knowledge-legs")).toHaveTextContent(
      "Legs that ran: bm25 + vector · vector leg: configured · reranker: fallback (the reranker failed",
    );
  });

  it("renders hit text literally and labels tracker and commit content as external", async () => {
    const { container } = renderView(makeClient());
    await screen.findByText("forge repo", { selector: "div" });
    await searchFor("rotation");

    const results = screen.getByRole("list", { name: "Search results" });
    const items = within(results).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(within(items[0]).getByText("forge repo")).toBeInTheDocument();
    expect(within(items[0]).getByText("markdown")).toBeInTheDocument();
    expect(within(items[0]).getByText("score 0.033")).toBeInTheDocument();
    expect(within(items[0]).queryByText(/External content/)).toBeNull();

    expect(within(items[1]).getByText(hostile)).toBeInTheDocument();
    expect(container.querySelector("script, img, strong, a[href^='javascript']")).toBeNull();
    expect((window as unknown as { pwned?: boolean }).pwned).toBeUndefined();
    expect(within(items[1]).getByText("forge tracker")).toBeInTheDocument();
    expect(within(items[1]).getByText("External content (tracker item)")).toBeInTheDocument();
    expect(within(items[1]).getByRole("link", { name: "Open on GitHub issues/9" })).toHaveAttribute(
      "href",
      "https://github.com/o/forge/issues/9",
    );
    expect(within(items[0]).queryByRole("link")).toBeNull();
    expect(within(items[2]).getByText("External content (commit message)")).toBeInTheDocument();
  });

  it("labels MCP passages as external content", async () => {
    renderView(
      makeClient({
        searchKnowledge: vi.fn(() =>
          Promise.resolve({
            ...searchResponse,
            results: [
              passage({
                id: "m1",
                source_id: "s9",
                source_uri: "mcp://notion",
                path: "mcp://notion/page-1",
                metadata: { source_kind: "mcp" },
                source: "mcp:mcp://notion:mcp://notion/page-1",
              }),
            ],
          }),
        ),
      }),
    );
    await searchFor("rotation");
    const [item] = within(screen.getByRole("list", { name: "Search results" })).getAllByRole(
      "listitem",
    );
    expect(within(item).getByText("External content (MCP resource)")).toBeInTheDocument();
  });

  it("links a web passage to its page, and only to a web address", async () => {
    const web = (id: string, url: string) =>
      passage({
        id,
        path: "https://example.com/guide",
        metadata: { source_kind: "url", url },
      });
    renderView(
      makeClient({
        searchKnowledge: vi.fn(() =>
          Promise.resolve({
            ...searchResponse,
            results: [web("w1", "https://example.com/guide"), web("w2", "javascript:alert(1)")],
          }),
        ),
      }),
    );
    await searchFor("rotation");
    const [page, script] = within(
      screen.getByRole("list", { name: "Search results" }),
    ).getAllByRole("listitem");
    expect(within(page).getByText("External content (web page)")).toBeInTheDocument();
    expect(within(page).getByRole("link", { name: /Open original/ })).toHaveAttribute(
      "href",
      "https://example.com/guide",
    );
    expect(within(script).queryByRole("link")).toBeNull();
  });

  it("searches a past date, says so, and opens the document as it was then", async () => {
    const client = makeClient({
      searchKnowledge: vi.fn(() =>
        Promise.resolve({
          ...searchResponse,
          results: [passage()],
          history_starts: [
            { source_id: "s2", name: "forge tracker", starts_at: "2026-05-03T10:00:00Z" },
          ],
        }),
      ),
    });
    renderView(client);
    fireEvent.change(await screen.findByLabelText("On a past date (optional)"), {
      target: { value: "2026-04-01" },
    });
    const user = await searchFor("rotation");

    const at = new Date("2026-04-01T23:59:59.999").toISOString();
    expect(client.searchKnowledge).toHaveBeenCalledWith(expect.objectContaining({ at }));
    expect(await screen.findByText(/not what they say now/)).toBeInTheDocument();
    expect(screen.getByText(/History for forge tracker starts on .*2026/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "docs/rotation.md" }));
    await screen.findByRole("dialog");
    expect(client.getKnowledgeDocument).toHaveBeenCalledWith("s1", "docs/rotation.md", { at });
  });

  it("lets an admin, and nobody else, change how long history is kept", async () => {
    const client = makeClient({
      me: asAdmin(),
      setKnowledgeHistory: vi.fn((days: number) => Promise.resolve({ days })),
    });
    const { unmount } = renderView(client);
    const user = userEvent.setup();
    const days = await screen.findByLabelText("Days of history kept");
    expect(days).toHaveValue(365);
    await user.clear(days);
    await user.type(days, "90");
    await user.click(screen.getByRole("button", { name: "Save history" }));
    await waitFor(() => expect(client.setKnowledgeHistory).toHaveBeenCalledWith(90));
    unmount();

    const member = makeClient();
    renderView(member, <RoleProbe client={member} />);
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("member"));
    expect(screen.queryByLabelText("Days of history kept")).toBeNull();
  });

  it("renders document text literally (no HTML from the document view)", async () => {
    const client = makeClient({
      getKnowledgeDocument: vi.fn(() =>
        Promise.resolve({
          ...documentResponse,
          passages: [passage({ id: "d9", content: hostile })],
        }),
      ),
    });
    renderView(client);
    const user = await searchFor("rotation");
    await user.click(screen.getByRole("button", { name: "docs/rotation.md" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(hostile)).toBeInTheDocument();
    expect(dialog.querySelector("script, img, strong, a")).toBeNull();
    expect((window as unknown as { pwned?: boolean }).pwned).toBeUndefined();
  });

  it("opens the whole document, says it was truncated, and returns focus on close", async () => {
    const client = makeClient();
    renderView(client);
    await screen.findByText("forge repo", { selector: "div" });
    const user = await searchFor("rotation");

    const hit = screen.getByRole("button", { name: "docs/rotation.md" });
    await user.click(hit);

    const dialog = await screen.findByRole("dialog");
    expect(client.getKnowledgeDocument).toHaveBeenCalledWith("s1", "docs/rotation.md", {});
    expect(
      await within(dialog).findByText("Showing 1 of 3 chunks."),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/# Rotation/)).toBeInTheDocument();
    expect(dialog).toContainElement(document.activeElement as HTMLElement);

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(hit).toHaveFocus());
  });

  it("shows empty states for no sources and no matches", async () => {
    renderView(
      makeClient({
        listKnowledgeSources: vi.fn(() => Promise.resolve([])),
        searchKnowledge: vi.fn(() => Promise.resolve({ ...searchResponse, results: [] })),
      }),
    );
    expect(await screen.findByText("No knowledge sources yet")).toBeInTheDocument();
    await searchFor("nothing");
    expect(screen.getByText("No passages match")).toBeInTheDocument();
  });

  it("shows error states for sources, search and the document", async () => {
    const refused = (status: number, detail: string) => () =>
      Promise.reject(new ApiError(status, `failed with ${status}`, { detail }));
    const client = makeClient({
      listKnowledgeSources: vi.fn(refused(500, "database unavailable")),
      searchKnowledge: vi.fn(refused(503, "vector search is unconfigured")),
    });
    renderView(client);
    expect(await screen.findByText("Sources didn't load")).toBeInTheDocument();
    expect(screen.getByText("database unavailable")).toBeInTheDocument();

    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Search knowledge"), "rotation");
    await user.click(screen.getByRole("button", { name: "Search" }));
    expect(await screen.findByText("Search failed")).toBeInTheDocument();
    expect(screen.getByText("vector search is unconfigured")).toBeInTheDocument();
  });

  it("shows a document that fails to load", async () => {
    renderView(
      makeClient({
        getKnowledgeDocument: vi.fn(() =>
          Promise.reject(new ApiError(404, "failed with 404", { detail: "document not found" })),
        ),
      }),
    );
    const user = await searchFor("rotation");
    await user.click(screen.getByRole("button", { name: "docs/rotation.md" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Document didn't load")).toBeInTheDocument();
    expect(within(dialog).getByText("document not found")).toBeInTheDocument();
  });
});

describe("where in a file a result is from", () => {
  it("names the page, or the sheet and its cells, and the title of an added file", async () => {
    const results = [
      passage({ id: "p", path: "added/ab.md", metadata: { title: "Plan.pdf", page: 12 } }),
      passage({ id: "s", metadata: { sheet: "Budget", cells: "B4:F19" } }),
    ];
    renderView(
      makeClient({ searchKnowledge: vi.fn(() => Promise.resolve({ ...searchResponse, results })) }),
    );
    await searchFor("rotation");
    const list = screen.getByRole("list", { name: "Search results" });
    expect(within(list).getByRole("button", { name: "Plan.pdf" })).toBeInTheDocument();
    expect(within(list).getByText("page 12")).toBeInTheDocument();
    expect(within(list).getByText("Budget, B4:F19")).toBeInTheDocument();
  });

  it("opens a recording at the time of the result", async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    const at = (id: string, start: number, speaker: string) =>
      passage({ id, content: `words of ${id}`, metadata: { title: "Call.mp3", start, speaker } });
    const [first, late] = [at("a", 0, "Speaker 1"), at("b", 3725, "Speaker 2")];
    const getKnowledgeDocument = vi.fn((_s: string, _p: string, { cursor }: { cursor?: string } = {}) =>
      Promise.resolve({
        ...documentResponse,
        passages: [cursor ? late : first],
        next_cursor: cursor ? null : "1.x",
      }),
    );
    renderView(
      makeClient({
        searchKnowledge: vi.fn(() => Promise.resolve({ ...searchResponse, results: [late] })),
        getKnowledgeDocument,
      }),
    );
    const user = await searchFor("rotation");
    expect(screen.getByText("1:02:05, Speaker 2")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Call.mp3" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("words of b")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    expect((scrollIntoView.mock.contexts[0] as HTMLElement).textContent).toContain("1:02:05");
  });
});

describe("the library", () => {
  const note = {
    id: "d1",
    source_ref: "knowledge:s9/added/ab12.md",
    path: "added/ab12.md",
    title: "Billing",
    index_state: "pending",
    index_error: null,
    version: 1,
    status: "unread",
    error: null,
    created_at: "2026-12-01T00:00:00Z",
    deleted_at: null,
    can_restore: false,
  };

  it("adds pasted text and says when it is here already", async () => {
    const addDocumentText = vi
      .fn()
      .mockResolvedValueOnce({ created: true, document: note })
      .mockResolvedValueOnce({ created: false, document: note });
    renderView(makeClient({ addDocumentText }));
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Add document" });
    expect(button).toBeDisabled();

    await user.type(screen.getByLabelText("Or text"), "Acme runs billing.");
    await user.click(button);
    expect(await screen.findByText(/Billing is added/)).toBeInTheDocument();
    expect(addDocumentText).toHaveBeenCalledWith("Acme runs billing.", undefined);

    await user.type(screen.getByLabelText("Or text"), "Acme runs billing.");
    await user.click(button);
    expect(await screen.findByText(/Billing is here already/)).toBeInTheDocument();
  });

  it("adds a file, and shows why one is refused", async () => {
    const addDocumentFile = vi
      .fn()
      .mockRejectedValue(new ApiError(415, "failed", { detail: "this is not a text file" }));
    renderView(makeClient({ addDocumentFile }));
    const user = userEvent.setup();
    const file = new File(["hello"], "note.txt", { type: "text/plain" });
    await user.upload(await screen.findByLabelText("File"), file);
    await user.click(screen.getByRole("button", { name: "Add document" }));
    expect(await screen.findByText("this is not a text file")).toBeInTheDocument();
    expect(addDocumentFile).toHaveBeenCalledWith(file);
  });

  it("filters, pages and links each document", async () => {
    const listWorldDocuments = vi.fn(() => Promise.resolve({ items: [note], next_cursor: 50 }));
    renderView(makeClient({ listWorldDocuments }));
    const user = userEvent.setup();
    const link = await screen.findByRole("link", { name: "Billing" });
    expect(link).toHaveAttribute("href", "/world/documents/d1");
    expect(screen.getByText(/Not in search yet · Reading is off/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Older" }));
    await waitFor(() =>
      expect(listWorldDocuments).toHaveBeenLastCalledWith({ latest: true, limit: 50, offset: 50 }),
    );
    await user.selectOptions(await screen.findByLabelText("Kind"), "url");
    await waitFor(() =>
      expect(listWorldDocuments).toHaveBeenLastCalledWith({
        kind: "url",
        latest: true,
        limit: 50,
        offset: 0,
      }),
    );
  });

  it("says why a file could not be read", async () => {
    const unread = { ...note, index_state: "failed", index_error: "it is locked with a password" };
    renderView(
      makeClient({
        listWorldDocuments: vi.fn(() => Promise.resolve({ items: [unread], next_cursor: null })),
      }),
    );
    expect(
      await screen.findByText(/Could not be read: it is locked with a password/),
    ).toBeInTheDocument();
  });

  it("offers a viewer no form", async () => {
    const viewer = makeClient({
      me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role: "viewer" })),
    });
    renderView(viewer, <RoleProbe client={viewer} />);
    await waitFor(() => expect(screen.getByTestId("role-probe")).toHaveTextContent("viewer"));
    expect(screen.queryByRole("button", { name: "Add document" })).toBeNull();
  });
});
