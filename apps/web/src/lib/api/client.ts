/**
 * Typed SCF API client.
 *
 * A thin `fetch` wrapper that knows the SCF API surface. The backend routes
 * below are implemented; this client still surfaces a typed {@link ApiError}
 * (with `notImplemented` set for HTTP 501) as a residual safety net for any
 * route a given deployment has feature-flagged off or not yet enabled, so
 * callers can degrade gracefully instead of choking on an unexpected shape.
 */

import { resolveApiBaseUrl, toAbsoluteApiBase } from "./api-url";
import { deriveOnboardingProgress } from "./onboarding-progress";
import type {
  AgentRole,
  AgentRunResult,
  AgentRunSummary,
  AoSettingsOut,
  AoSettingsUpdateRequest,
  ApprovalContext,
  ApprovalCount,
  InboxCount,
  InboxItemState,
  InboxPage,
  BoardMap,
  BoardRouteOut,
  RepositoryAutonomy,
  RepositoryConnection,
  RepositoryCreate,
  ResolveOut,
  RouteCreate,
  RoutePatch,
  ApprovalDecisionRecord,
  ApprovalDecisionRequest,
  ApprovalRequest,
  ApprovalResolution,
  ApprovalSummary,
  AttestationListResponse,
  AttestationOut,
  AuditEntry,
  AuditListResponse,
  AuditQuery,
  AuditVocabulary,
  AutonomyLevel,
  BudgetStatus,
  BulkUpdate,
  ChangeList,
  CapacityReport,
  CFDSeries,
  ChainVerifyResult,
  ChatConversation,
  ChatConversationDetail,
  ChatConversationList,
  ChatEvent,
  ChatQuestion,
  ChatSettings,
  BurndownSeries,
  CompleteSprintRequest,
  Constitution,
  CycleLeadTimeReport,
  DeploymentDecisionRequest,
  DocumentAdded,
  DeploymentDetail,
  DeploymentListQuery,
  DeploymentRead,
  DeploymentRequestBody,
  CostSummary,
  CostSummaryQuery,
  CostTimeseries,
  CostTimeseriesQuery,
  EpicDTO,
  FactoryMetricsReport,
  FactoryPauseScope,
  FactoryStatus,
  FailedTask,
  RetentionSetting,
  WorkspaceRetention,
  GoalAlignment,
  HealthResponse,
  HeldOutScenario,
  IncidentDeclareRequest,
  IncidentDetailView,
  IncidentDTO,
  IncidentEventRequest,
  IncidentEventView,
  IncidentView,
  Installation,
  InstallPlan,
  InstallRequest,
  InstallResult,
  HelpGuide,
  HelpSearchResponse,
  KnowledgeDocumentResponse,
  KnowledgeHistorySettings,
  KnowledgeSearchRequest,
  KnowledgeSearchResponse,
  KnowledgeReading,
  KnowledgeSourceSummary,
  Listing,
  ListingDetail,
  ListingPublishRequest,
  MilestoneDTO,
  OidcConfig,
  OidcConfigInput,
  OnboardingProgress,
  PipelineRead,
  PostmortemView,
  PmConnection,
  PmConnectionConfigInput,
  PmConnectionDetail,
  PmConnectionPatch,
  PmConnectionWithSecret,
  PmHealthResult,
  PmLink,
  PmSyncState,
  PortfolioVelocity,
  Principal,
  ProjectAccess,
  ProjectSummary,
  ProjectTeamAccess,
  ProjectTeamAccessInput,
  ProjectVisibilityInput,
  PublicBenchmark,
  PullRequestStatus,
  PublicLeaderboard,
  RedTeamGateOut,
  Registry,
  RemediationPlanView,
  ReplayObjectiveInput,
  ReplayRunResult,
  Requirement,
  RetrievedChunk,
  RoleConfigListResponse,
  RoleConfigOut,
  RoleConfigUpsertRequest,
  RoleGrant,
  RoleGrantInput,
  RoleGrantQuery,
  RoutingPreviewRequest,
  RoutingPreviewResponse,
  RunTrace,
  RunEvidence,
  StationVisit,
  StartRunResult,
  SelfEvalRunAccepted,
  SelfEvalStatusOut,
  ServiceInfo,
  Team,
  TeamInput,
  TeamMember,
  TeamMemberInput,
  TeamRole,
  SpecDashboard,
  SpecDraft,
  SpecImport,
  SpecFacts,
  SpecManifest,
  SpecVersionDetail,
  SpecVersionDiff,
  SpecVersionSummary,
  Sprint,
  SprintDTO,
  SprintReport,
  ChangesOut,
  ConflictsOut,
  DatabaseCatalogue,
  DatabaseTableLinkIn,
  DatabaseTableLinkOut,
  DatabaseTableLinksOut,
  EntityListOut,
  EntityOut,
  EntityProfileOut,
  FactOut,
  ProposalDecisionIn,
  ProposalDecisionOut,
  ProposalListOut,
  TaskDTO,
  TaskStatus,
  ValidationReport,
  WebFormat,
  DriveInput,
  WorldChangeQuery,
  WorldClassEditIn,
  WorldActivityListOut,
  WorldAgreementOut,
  WorldAutoAcceptOut,
  WorldClassIn,
  WorldClassOut,
  WorldDatabaseEditIn,
  WorldDatabaseIn,
  WorldDatabaseOut,
  WorldDocumentOut,
  WorldDocumentPageOut,
  WorldDropsOut,
  WorldEntityQuery,
  WorldMergeOut,
  WorldMergesOut,
  WorldPhraseLinkOut,
  WorldProposalQuery,
  WorldRelationEditIn,
  WorldRelationIn,
  WorldRelationOut,
  WorldRuleDefinition,
  WorldRuleIn,
  WorldRuleMatchesOut,
  WorldRuleOut,
  WorldScenarioChangeIn,
  WorldScenarioDetailOut,
  WorldScenarioIn,
  WorldScenarioOut,
  WorldScenarioResultOut,
  WorldTimeQuery,
  WorldStatementIn,
  WorldVocabularyImportIn,
  WorldVocabularyImportOut,
  WorldVocabularyImportsOut,
  WorldVocabularyPackOut,
  WorldVocabularyPreviewOut,
  WorldVocabularyProblemOut,
  WorldVocabularySource,
  WorldWithdrawReason,
  VelocityDashboard,
  HrdDiscoverRequest,
  HrdDiscoverResponse,
  SamlTestResult,
  ScimTokenCreated,
  ScimTokenCreateRequest,
  ScimTokenInfo,
  SsoConfig,
  SsoConfigInput,
  CreateWorkflowDefinition,
  ForkWorkflowRequest,
  SaveWorkflowDraftRequest,
  WorkflowCatalog,
  WorkflowDefinitionDetail,
  WorkflowDefinitionSummary,
  WorkflowRevisionDetail,
  WorkflowRevisionSummary,
  WorkflowRunPage,
  WorkflowValidationIssue,
  WorldRemovalIn,
  WorldFactsOut,
  WorldJobOut,
  WorldJobsOut,
  WorldOneDecided,
  WorldQueueOut,
  WorldRemovalPreviewOut,
} from "./types";

/**
 * The base URL the client targets when none is passed to the constructor.
 *
 * Resolved at runtime (see {@link resolveApiBaseUrl}): an absolute
 * `NEXT_PUBLIC_API_URL` is used verbatim (byte-identical to the legacy default);
 * a relative one (e.g. `/api`) or an unset one derives the same origin the page
 * was served from in the browser, and keeps the static `http://localhost:8000`
 * default in SSR / on the local `next dev` server. This fixes browser REST calls
 * from a compose-deployed app, which the build-time `NEXT_PUBLIC_*` inlining
 * otherwise baked to `http://localhost:8000` (wrong host + mixed content).
 */
export const DEFAULT_API_BASE_URL = resolveApiBaseUrl();

/**
 * Fired on `window` when the browser's session ends: a request was answered 401,
 * or the visitor signed out. The session gate listens and shows the sign-in screen.
 */
export const SIGNED_OUT_EVENT = "scf:signed-out";

export class ApiError extends Error {
  readonly status: number;
  readonly body: unknown;
  /** True when the server answered 501 — a residual safety net for disabled or not-yet-enabled routes. */
  readonly notImplemented: boolean;

  constructor(status: number, message: string, body: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
    this.notImplemented = status === 501;
  }
}

export interface RequestOptions {
  method?: string;
  body?: unknown;
  /** A list gives the parameter once for each of its items. */
  query?: Record<string, string | string[] | number | boolean | undefined>;
  signal?: AbortSignal;
  /** Bearer token / API key forwarded as the `Authorization` header. */
  token?: string;
}

export interface ApiClientConfig {
  baseUrl?: string;
  /** Default auth token applied to every request unless overridden per-call. */
  token?: string;
  /** Injectable fetch (defaults to global `fetch`); handy for tests. */
  fetch?: typeof fetch;
}

function buildUrl(
  baseUrl: string,
  path: string,
  query?: RequestOptions["query"],
): string {
  // `new URL(path, base)` throws on a relative base (e.g. `/api`); normalise to
  // an absolute base first so a same-origin/relative base is joined safely.
  const absoluteBase = toAbsoluteApiBase(baseUrl);
  const url = new URL(
    path.replace(/^\//, ""),
    absoluteBase.endsWith("/") ? absoluteBase : `${absoluteBase}/`,
  );
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined) {
        for (const item of [value].flat()) {
          url.searchParams.append(key, String(item));
        }
      }
    }
  }
  return url.toString();
}

export class ScfApiClient {
  readonly baseUrl: string;
  /** Explicit per-instance token, if the caller pinned one (tests, SSR). */
  private readonly configuredToken?: string;
  private readonly fetchImpl: typeof fetch;

  constructor(config: ApiClientConfig = {}) {
    // Resolve fresh per instance (not the module-load `DEFAULT_API_BASE_URL`) so
    // the browser-constructed singleton derives the live same-origin base.
    this.baseUrl = config.baseUrl ?? resolveApiBaseUrl();
    this.configuredToken = config.token;
    // Bind to the global. `fetch` is stored on the instance and invoked as
    // `this.fetchImpl(...)`, which would otherwise call it with the client as
    // its receiver — and a real browser rejects that with
    // "TypeError: Failed to execute 'fetch' on 'Window': Illegal invocation",
    // failing every request. jsdom's `fetch` does not enforce the receiver, so
    // the unit suite cannot see this; `client-fetch-binding.test.ts` asserts the
    // receiver directly instead.
    this.fetchImpl = config.fetch ?? globalThis.fetch.bind(globalThis);
  }

  /**
   * The bearer token this client sends, only when one was pinned at construction
   * (tests, server-side callers). The browser holds none: it is signed in by the
   * session cookie, which same-origin requests and WebSockets carry by themselves.
   * The board WebSocket reads this getter for its `?token=`, so it adds none either.
   */
  get token(): string | undefined {
    return this.configuredToken;
  }

  async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const response = await this.send(path, options, "application/json");
    return (await parseBody(response)) as T;
  }

  /** The answer to a request, not read yet; an {@link ApiError} when it was refused. */
  private async send(path: string, options: RequestOptions, accept: string): Promise<Response> {
    const url = buildUrl(this.baseUrl, path, options.query);
    const headers: Record<string, string> = { Accept: accept };
    const token = options.token ?? this.token;
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    let body: BodyInit | undefined;
    if (options.body instanceof Blob) {
      body = options.body; // a file goes as it is
    } else if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.body);
    }

    const response = await this.fetchImpl(url, {
      method: options.method ?? "GET",
      headers,
      body,
      signal: options.signal,
    });

    if (response.status === 401 && typeof window !== "undefined") {
      window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
    }
    if (!response.ok) {
      throw new ApiError(
        response.status,
        `${options.method ?? "GET"} ${path} failed with ${response.status}`,
        await parseBody(response),
      );
    }
    return response;
  }

  // --- Service ------------------------------------------------------------ //

  info(): Promise<ServiceInfo> {
    return this.request<ServiceInfo>("/");
  }

  health(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/health");
  }

  /** The authenticated principal: in the browser, whoever the session cookie names. */
  me(options: Pick<RequestOptions, "signal"> = {}): Promise<Principal> {
    return this.request<Principal>("/auth/me", options);
  }

  /** End the browser session: the API revokes the cookie's key and clears the cookie. */
  async logout(): Promise<void> {
    await this.request<null>("/auth/logout", { method: "POST" });
  }

  /**
   * The address that starts sign-in: `loginPath` is the login address discovery
   * returned (relative to the API), `next` the app path to land on afterwards.
   */
  signInUrl(loginPath: string, next: string): string {
    return buildUrl(this.baseUrl, loginPath, { next });
  }

  // --- Board: tasks ------------------------------------------------------- //

  listTasks(query?: RequestOptions["query"]): Promise<TaskDTO[]> {
    return this.request<TaskDTO[]>("/board/tasks", { query });
  }

  getTask(taskId: string): Promise<TaskDTO> {
    return this.request<TaskDTO>(`/board/tasks/${taskId}`);
  }

  createTask(task: TaskDTO): Promise<TaskDTO> {
    return this.request<TaskDTO>("/board/tasks", { method: "POST", body: task });
  }

  updateTask(taskId: string, patch: Partial<TaskDTO>): Promise<TaskDTO> {
    return this.request<TaskDTO>(`/board/tasks/${taskId}`, {
      method: "PATCH",
      body: patch,
    });
  }

  setTaskStatus(taskId: string, status: TaskStatus): Promise<TaskDTO> {
    return this.request<TaskDTO>(`/board/tasks/${taskId}/status`, {
      method: "POST",
      body: { status },
    });
  }

  /** Apply one mutation per entry in a single call (spec: bulk actions). */
  bulkUpdateTasks(updates: BulkUpdate[]): Promise<TaskDTO[]> {
    return this.request<TaskDTO[]>("/board/tasks/bulk", {
      method: "POST",
      body: updates,
    });
  }

  // --- Board: other entities --------------------------------------------- //

  listEpics(query?: RequestOptions["query"]): Promise<EpicDTO[]> {
    return this.request<EpicDTO[]>("/board/epics", { query });
  }

  /** Create an epic (e.g. the standalone `/specs/new` entry, which creates its own epic). */
  createEpic(epic: EpicDTO): Promise<EpicDTO> {
    return this.request<EpicDTO>("/board/epics", { method: "POST", body: epic });
  }

  listSprints(query?: RequestOptions["query"]): Promise<SprintDTO[]> {
    return this.request<SprintDTO[]>("/board/sprints", { query });
  }

  listMilestones(query?: RequestOptions["query"]): Promise<MilestoneDTO[]> {
    return this.request<MilestoneDTO[]>("/board/milestones", { query });
  }

  listIncidents(query?: RequestOptions["query"]): Promise<IncidentDTO[]> {
    return this.request<IncidentDTO[]>("/board/incidents", { query });
  }

  // --- Incidents (F17 /incidents workflow surface) ------------------------ //

  /** Declare a manual incident (FSM starts at `incident_created`). */
  declareIncident(body: IncidentDeclareRequest): Promise<IncidentView> {
    return this.request<IncidentView>("/incidents", { method: "POST", body });
  }

  /** The incident queue (workspace-scoped; filter by project/state/severity). */
  listIncidentRecords(query?: RequestOptions["query"]): Promise<IncidentView[]> {
    return this.request<IncidentView[]>("/incidents", { query });
  }

  /** One incident's detail: summary + latest plan + event count. */
  getIncident(incidentId: string): Promise<IncidentDetailView> {
    return this.request<IncidentDetailView>(
      `/incidents/${encodeURIComponent(incidentId)}`,
    );
  }

  /** The ordered incident timeline (state changes, notes, remediation). */
  getIncidentTimeline(incidentId: string): Promise<IncidentEventView[]> {
    return this.request<IncidentEventView[]>(
      `/incidents/${encodeURIComponent(incidentId)}/timeline`,
    );
  }

  /** Drive the incident FSM with an event (WRITE-gated: human-in-the-loop). */
  sendIncidentEvent(
    incidentId: string,
    body: IncidentEventRequest,
  ): Promise<IncidentDetailView> {
    return this.request<IncidentDetailView>(
      `/incidents/${encodeURIComponent(incidentId)}/events`,
      { method: "POST", body },
    );
  }

  /** The latest proposed remediation runbook (404 when none proposed yet). */
  getRemediationPlan(incidentId: string): Promise<RemediationPlanView> {
    return this.request<RemediationPlanView>(
      `/incidents/${encodeURIComponent(incidentId)}/remediation`,
    );
  }

  /** The rendered postmortem + action items (404 until one is generated). */
  getPostmortem(incidentId: string): Promise<PostmortemView> {
    return this.request<PostmortemView>(
      `/incidents/${encodeURIComponent(incidentId)}/postmortem`,
    );
  }

  /** Publish the incident's postmortem (advances its status to published). */
  publishPostmortem(incidentId: string): Promise<PostmortemView> {
    return this.request<PostmortemView>(
      `/incidents/${encodeURIComponent(incidentId)}/postmortem/publish`,
      { method: "POST" },
    );
  }

  // --- Knowledge ---------------------------------------------------------- //

  searchKnowledge(req: KnowledgeSearchRequest): Promise<KnowledgeSearchResponse> {
    return this.request<KnowledgeSearchResponse>("/knowledge/search", {
      method: "POST",
      body: req,
    });
  }

  /** The workspace's sources with chunk counts, embedding coverage and freshness. */
  listKnowledgeSources(): Promise<KnowledgeSourceSummary[]> {
    return this.request<KnowledgeSourceSummary[]>("/knowledge/sources");
  }

  /** Create a source for a checkout under the workspace's sync directory (`root`). */
  createLocalKnowledgeSource(root: string, name?: string): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>("/knowledge/sources", {
      method: "POST",
      body: name ? { root, name } : { root },
    });
  }

  /** Create a source for a public web page or feed; its first sync starts at once. */
  createWebKnowledgeSource(
    url: string,
    format: WebFormat,
    refreshMinutes: number | null,
  ): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>("/knowledge/sources", {
      method: "POST",
      body: { url, format, refresh_minutes: refreshMinutes },
    });
  }

  /** Admin: read the issues of a connected GitLab or Jira board; its first sync starts at once. */
  createBoardKnowledgeSource(
    connectionId: string,
    refreshMinutes: number | null,
  ): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>("/knowledge/sources", {
      method: "POST",
      body: { pm_connection_id: connectionId, refresh_minutes: refreshMinutes },
    });
  }

  /** Admin: read a shared drive or cloud storage; its first sync starts at once. */
  createDriveKnowledgeSource(
    drive: DriveInput,
    refreshMinutes: number | null,
  ): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>("/knowledge/sources", {
      method: "POST",
      body: { drive, refresh_minutes: refreshMinutes },
    });
  }

  /** Admin: try the key of a drive, and name the first documents; nothing is kept. */
  checkDrive(drive: DriveInput): Promise<{ names: string[] }> {
    return this.request<{ names: string[] }>("/knowledge/sources/check", {
      method: "POST",
      body: { drive },
    });
  }

  /** Admin: give a drive another key in the place of the one it has. */
  changeDriveKey(sourceId: string, key: Record<string, string>): Promise<void> {
    return this.request<void>(`/knowledge/sources/${encodeURIComponent(sourceId)}/key`, {
      method: "PUT",
      body: { key },
    });
  }

  /** Choose how often a source is read again; null is only by hand. */
  updateKnowledgeSource(
    sourceId: string,
    refreshMinutes: number | null,
  ): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>(
      `/knowledge/sources/${encodeURIComponent(sourceId)}`,
      { method: "PATCH", body: { refresh_minutes: refreshMinutes } },
    );
  }

  /** Create a source for the issues and pull requests of a connected repository. */
  createIssuesKnowledgeSource(
    repositoryConnectionId: string,
    name?: string,
  ): Promise<KnowledgeSourceSummary> {
    return this.request<KnowledgeSourceSummary>("/knowledge/sources", {
      method: "POST",
      body: { repository_connection_id: repositoryConnectionId, content: "issues", name },
    });
  }

  /** Sync one source now (a tracker source is enqueued for the worker). */
  syncKnowledgeSource(sourceId: string): Promise<unknown> {
    return this.request<unknown>("/knowledge/sync", {
      method: "POST",
      body: { source_id: sourceId },
    });
  }

  /** Delete a source and its chunks; the worker does it, so the source stays listed until then. */
  deleteKnowledgeSource(sourceId: string): Promise<unknown> {
    return this.request<unknown>(`/knowledge/sources/${encodeURIComponent(sourceId)}`, {
      method: "DELETE",
    });
  }

  /** Whether a source's documents are read for facts, with today's use and the cost. */
  getSourceReading(sourceId: string): Promise<KnowledgeReading> {
    return this.request<KnowledgeReading>(
      `/knowledge/sources/${encodeURIComponent(sourceId)}/reading`,
    );
  }

  /**
   * Set how many pages of a source are read a day, 0 switching it off, and how many
   * versions of each document are kept, and whether its scans and recordings are read too (admin).
   */
  setSourceReading(
    sourceId: string,
    pagesPerDay: number,
    versionsKept: number,
    also: { read_scans?: boolean; read_recordings?: boolean } = {},
  ): Promise<KnowledgeReading> {
    return this.request<KnowledgeReading>(
      `/knowledge/sources/${encodeURIComponent(sourceId)}/reading`,
      {
        method: "PUT",
        body: { pages_per_day: pagesPerDay, versions_kept: versionsKept, ...also },
      },
    );
  }

  /** The documents read for facts, newest first; with `latest`, one version of each. */
  listWorldDocuments(query: {
    source?: string;
    status?: string;
    kind?: string;
    /** Part of the document's name. */
    q?: string;
    latest?: boolean;
    /** Only those that couldn't be read, oldest first. */
    failed?: boolean;
    limit?: number;
    offset?: number;
  }): Promise<{ items: WorldDocumentOut[]; next_cursor?: number | null }> {
    return this.request("/world/documents", { query });
  }

  /** Add a document from text; the same text is added once. */
  addDocumentText(text: string, title?: string): Promise<DocumentAdded> {
    return this.request("/knowledge/documents", { method: "POST", body: { text, title } });
  }

  /** Have an uploaded file that could not be read read again. */
  retryDocumentFile(id: string): Promise<WorldDocumentOut> {
    return this.request(`/knowledge/documents/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    });
  }

  /** Add a text, Markdown, HTML, CSV, PDF, Word, PowerPoint or Excel file. */
  addDocumentFile(file: File): Promise<DocumentAdded> {
    return this.request("/knowledge/documents/file", {
      method: "POST",
      query: { name: file.name },
      body: file,
    });
  }

  /** One version of a document, with its text. */
  getWorldDocument(id: string): Promise<WorldDocumentPageOut> {
    return this.request(`/world/documents/${encodeURIComponent(id)}`);
  }

  /** Every version of a document, newest first. */
  listWorldDocumentVersions(id: string): Promise<{ items: WorldDocumentOut[] }> {
    return this.request(`/world/documents/${encodeURIComponent(id)}/versions`);
  }

  /** Take a document out of search, with the facts that only it states. */
  deleteWorldDocument(id: string): Promise<unknown> {
    return this.request(`/world/documents/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  /** Undo deleting a document. */
  restoreWorldDocument(id: string): Promise<unknown> {
    return this.request(`/world/documents/${encodeURIComponent(id)}/restore`, {
      method: "POST",
    });
  }

  /** Say who a speaker in a recording is; null takes the name away. */
  nameSpeaker(id: string, label: string, name: string | null): Promise<unknown> {
    return this.request(
      `/world/documents/${encodeURIComponent(id)}/speakers/${encodeURIComponent(label)}`,
      { method: "PUT", body: { name } },
    );
  }

  /** One document's chunks in order (`source` is a source id, uri or `kind:uri`). */
  getKnowledgeDocument(
    source: string,
    path: string,
    { at, cursor }: { at?: string; cursor?: string } = {},
  ): Promise<KnowledgeDocumentResponse> {
    return this.request<KnowledgeDocumentResponse>("/knowledge/document", {
      query: { source, path, at, cursor },
    });
  }

  /** How many days documents that changed or went can be searched back. */
  getKnowledgeHistory(): Promise<KnowledgeHistorySettings> {
    return this.request<KnowledgeHistorySettings>("/knowledge/settings/history");
  }

  /** Set it (admin). What is older is deleted the next night. */
  setKnowledgeHistory(days: number): Promise<KnowledgeHistorySettings> {
    return this.request<KnowledgeHistorySettings>("/knowledge/settings/history", {
      method: "PUT",
      body: { days },
    });
  }

  // --- Help: the guides shipped with the running version ------------------- //

  searchHelp(q: string): Promise<HelpSearchResponse> {
    return this.request<HelpSearchResponse>("/help/search", { query: { q } });
  }

  getHelpGuide(page: string): Promise<HelpGuide> {
    return this.request<HelpGuide>("/help/guide", { query: { page } });
  }

  // --- Approvals (F36 unified /approvals router) -------------------------- //

  /** The approval inbox: workspace-scoped, critical risk first. */
  listApprovals(query?: RequestOptions["query"]): Promise<ApprovalSummary[]> {
    return this.request<ApprovalSummary[]>("/approvals", { query });
  }

  /** Pending-count badge; matches the inbox length by construction. */
  approvalCount(query?: RequestOptions["query"]): Promise<ApprovalCount> {
    return this.request<ApprovalCount>("/approvals/count", { query });
  }

  getApproval(approvalId: string): Promise<ApprovalRequest> {
    return this.request<ApprovalRequest>(`/approvals/${approvalId}`);
  }

  // --- Inbox (#389) -------------------------------------------------------- //

  /** Everything waiting on the member, oldest first. */
  listInbox(query?: RequestOptions["query"]): Promise<InboxPage> {
    return this.request<InboxPage>("/inbox", { query });
  }

  /** The member's open inbox count, for the navigation badge. */
  inboxCount(): Promise<InboxCount> {
    return this.request<InboxCount>("/inbox/count");
  }

  /** Mark an inbox item for the member only; `open` takes the mark back. */
  setInboxItemState(itemId: string, state: InboxItemState): Promise<void> {
    return this.request<void>(
      `/inbox/items/${encodeURIComponent(itemId)}/state`,
      { method: "PUT", body: { state } },
    );
  }

  // --- Governed runs (#616, #619) ------------------------------------------ //

  /** The workspace's governed runs, newest first. */
  listWorkflowRuns(query?: RequestOptions["query"]): Promise<WorkflowRunPage> {
    return this.request<WorkflowRunPage>("/workflow/runs", { query });
  }

  /** The trust marks of one governed run's change. */
  getRunEvidence(workflowRunId: string): Promise<RunEvidence> {
    return this.request<RunEvidence>(
      `/workflow/runs/${encodeURIComponent(workflowRunId)}/evidence`,
    );
  }

  /** The stations a line run visited, in order; none for any other run. */
  listRunStations(workflowRunId: string): Promise<StationVisit[]> {
    return this.request<StationVisit[]>(
      `/workflow/runs/${encodeURIComponent(workflowRunId)}/stations`,
    );
  }

  // --- Factory pause (#610) ------------------------------------------------ //

  /** Whether the factory runs for the caller's workspace, and what is paused. */
  factoryStatus(): Promise<FactoryStatus> {
    return this.request<FactoryStatus>("/factory/status");
  }

  /** Pause the workspace: no new runs, and runs in flight park (admin). */
  pauseFactory(reason: string): Promise<FactoryStatus> {
    return this.request<FactoryStatus>("/factory/pause", { method: "POST", body: { reason } });
  }

  /** Lift the pause at exactly this scope (admin). */
  resumeFactory(scope: FactoryPauseScope): Promise<FactoryStatus> {
    return this.request<FactoryStatus>("/factory/resume", { method: "POST", body: scope });
  }

  // --- Repositories and board routes (#427 / #373) ----------------------- //

  listRepositories(): Promise<RepositoryConnection[]> {
    return this.request<RepositoryConnection[]>("/integration/repositories");
  }

  /** Register a repository; the host is asked for its ids, so a refusal says why. */
  registerRepository(body: RepositoryCreate): Promise<RepositoryConnection> {
    return this.request<RepositoryConnection>("/integration/repositories", {
      method: "POST",
      body,
    });
  }

  /** Let runs on a repository read documents of the whole workspace, or stop that. */
  setWorkspaceDocuments(connectionId: string, allowed: boolean): Promise<RepositoryConnection> {
    return this.request<RepositoryConnection>(
      `/integration/repositories/${encodeURIComponent(connectionId)}`,
      { method: "PATCH", body: { workspace_documents: allowed } },
    );
  }

  /** Replace a GitLab connection's access token; one that can't read the project is refused. */
  replaceRepositoryToken(connectionId: string, token: string): Promise<RepositoryConnection> {
    return this.request<RepositoryConnection>(
      `/integration/repositories/${encodeURIComponent(connectionId)}`,
      { method: "PATCH", body: { token } },
    );
  }

  /** Deactivate a connection; runs that name it keep their history. */
  deactivateRepository(connectionId: string): Promise<RepositoryConnection> {
    return this.request<RepositoryConnection>(
      `/integration/repositories/${encodeURIComponent(connectionId)}`,
      { method: "DELETE" },
    );
  }

  /** Everything the workspace holds, as NDJSON, without its secrets (#949). */
  async exportWorkspace(): Promise<Blob> {
    return (await this.send("/workspace/export", {}, "application/x-ndjson")).blob();
  }

  getRetention(): Promise<WorkspaceRetention> {
    return this.request<WorkspaceRetention>("/workspace/retention");
  }

  putRetention(body: RetentionSetting): Promise<RetentionSetting> {
    return this.request<RetentionSetting>("/workspace/retention", { method: "PUT", body });
  }

  /** Delete the workspace and all it owns; `confirmName` is its exact name. */
  async deleteWorkspace(confirmName: string): Promise<void> {
    await this.request("/workspace/deletion", {
      method: "POST",
      body: { confirm_name: confirmName },
    });
  }

  /** Background tasks that failed for good and wait for an admin (#950). */
  listFailedTasks(): Promise<FailedTask[]> {
    return this.request<FailedTask[]>("/failed-tasks");
  }

  /** Send a failed task again; it may repeat work it already did. */
  retryFailedTask(id: string): Promise<FailedTask> {
    return this.request<FailedTask>(`/failed-tasks/${encodeURIComponent(id)}/retry`, {
      method: "POST",
      body: { acknowledge_repeat: true },
    });
  }

  /** Close a failed task without running it again. */
  discardFailedTask(id: string): Promise<FailedTask> {
    return this.request<FailedTask>(`/failed-tasks/${encodeURIComponent(id)}/discard`, {
      method: "POST",
    });
  }

  /** Every board with its routes in the order they are tried. */
  getRouteMap(): Promise<BoardMap[]> {
    return this.request<BoardMap[]>("/integration/routes/map");
  }

  createRoute(body: RouteCreate): Promise<BoardRouteOut> {
    return this.request<BoardRouteOut>("/integration/routes", { method: "POST", body });
  }

  updateRoute(routeId: string, body: RoutePatch): Promise<BoardRouteOut> {
    return this.request<BoardRouteOut>(
      `/integration/routes/${encodeURIComponent(routeId)}`,
      { method: "PATCH", body },
    );
  }

  deleteRoute(routeId: string): Promise<void> {
    return this.request<void>(`/integration/routes/${encodeURIComponent(routeId)}`, {
      method: "DELETE",
    });
  }

  /** Dry run: which route a tracker item (`provider:key`) would take; starts nothing. */
  resolveRoute(trackerRef: string): Promise<ResolveOut> {
    return this.request<ResolveOut>("/integration/routes/resolve", {
      method: "POST",
      body: { tracker_ref: trackerRef },
    });
  }

  /** The nine "must-show" review items, built by the gate's provider. */
  getApprovalContext(approvalId: string): Promise<ApprovalContext> {
    return this.request<ApprovalContext>(`/approvals/${approvalId}/context`);
  }

  /** A task's held-out scenarios, for people with write access. */
  listHeldOutScenarios(taskId: string): Promise<HeldOutScenario[]> {
    return this.request<HeldOutScenario[]>(`/tasks/${taskId}/held-out-scenarios`);
  }

  /** Approve or reject a drafted held-out scenario. */
  decideHeldOutScenario(
    taskId: string,
    scenarioId: string,
    decision: "approve" | "reject",
  ): Promise<HeldOutScenario> {
    return this.request<HeldOutScenario>(
      `/tasks/${taskId}/held-out-scenarios/${scenarioId}/${decision}`,
      { method: "POST" },
    );
  }

  /** The immutable per-approver decision trail. */
  listApprovalDecisions(approvalId: string): Promise<ApprovalDecisionRecord[]> {
    return this.request<ApprovalDecisionRecord[]>(
      `/approvals/${approvalId}/decisions`,
    );
  }

  /** Approve / reject / request changes / escalate a gate. */
  decideApproval(
    approvalId: string,
    body: ApprovalDecisionRequest,
  ): Promise<ApprovalResolution> {
    return this.request<ApprovalResolution>(`/approvals/${approvalId}/decision`, {
      method: "POST",
      body,
    });
  }

  // --- Red-Team Gate (GET /workflow/runs/{run_id}/red-team) --------------- //

  /**
   * The adversarial-review verdict + evidence for a workflow run — the badge
   * on the human approval gate's run-trace section. `latest` is `null` when
   * the run has not been scanned yet (never a 404).
   */
  getWorkflowRunRedTeam(workflowRunId: string): Promise<RedTeamGateOut> {
    return this.request<RedTeamGateOut>(
      `/workflow/runs/${encodeURIComponent(workflowRunId)}/red-team`,
    );
  }

  // --- Attested Changesets (read-only /attestations surface) -------------- //

  /** One workspace-scoped page of signed changeset attestations, newest first. */
  listAttestations(
    query?: RequestOptions["query"],
  ): Promise<AttestationListResponse> {
    return this.request<AttestationListResponse>("/attestations", { query });
  }

  /** One attestation by id (workspace-isolated; foreign ids 404). */
  getAttestation(attestationId: string): Promise<AttestationOut> {
    return this.request<AttestationOut>(
      `/attestations/${encodeURIComponent(attestationId)}`,
    );
  }

  /**
   * The attestation minted for a gate's linked workflow run. The API answers
   * 404 when none exists (unlinked gate, or the run was never attested —
   * e.g. the gate is still pending); that is a normal "not attested" state,
   * surfaced as `null` so the UI can render honest absence, while every other
   * failure still throws.
   */
  async getApprovalAttestation(
    approvalId: string,
  ): Promise<AttestationOut | null> {
    try {
      return await this.request<AttestationOut>(
        `/approvals/${encodeURIComponent(approvalId)}/attestation`,
      );
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        return null;
      }
      throw error;
    }
  }

  // --- Autonomy per repository (#624) -------------------------------------- //

  getRepositoryAutonomy(repositoryId: string): Promise<RepositoryAutonomy> {
    return this.request<RepositoryAutonomy>(
      `/repositories/${encodeURIComponent(repositoryId)}/autonomy`,
    );
  }

  /** Lower the level, or confirm the raise the factory proposes (admin). */
  setRepositoryAutonomy(
    repositoryId: string,
    level: AutonomyLevel,
  ): Promise<RepositoryAutonomy> {
    return this.request<RepositoryAutonomy>(
      `/repositories/${encodeURIComponent(repositoryId)}/autonomy`,
      { method: "PUT", body: { level } },
    );
  }

  // --- Spec engine / SDD lifecycle (F02 /spec + F23 dashboard) ------------ //

  /** One page of the workspace's specs. */
  listSpecs(query?: RequestOptions["query"]): Promise<SpecManifest[]> {
    return this.request<SpecManifest[]>("/spec/specs", { query });
  }

  /**
   * The spec-validation dashboard projection for a project: the constitution
   * plus every spec manifest with its rolled-up validation report. Backs the
   * SDD lifecycle view, gates and requirement->task->test traceability matrix.
   */
  getProjectSpecOverview(projectId: string): Promise<SpecDashboard> {
    return this.request<SpecDashboard>(
      `/projects/${encodeURIComponent(projectId)}/specs`,
    );
  }

  /** Read a single spec manifest by its deterministic uuid. */
  getSpecManifest(specId: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}`,
    );
  }

  /**
   * Persist a full spec manifest (Spec Studio's Guided mode save path).
   * Re-renders both `spec.md` and `manifest.yaml` to match, same as the
   * markdown/YAML save endpoints.
   */
  putSpecManifest(specId: string, manifest: SpecManifest): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}`,
      { method: "PUT", body: manifest },
    );
  }

  /** Create a draft spec for an epic (SDD lifecycle entry point). */
  createSpec(body: {
    epic_id: string;
    name: string;
    requirements?: Requirement[];
  }): Promise<SpecManifest> {
    return this.request<SpecManifest>("/spec/specs", { method: "POST", body });
  }

  /**
   * Read a spec's ``spec.md`` prose serialization — one of the two
   * first-class editable formats (kept in sync with `manifest.yaml`).
   */
  getSpecMarkdown(specId: string): Promise<string> {
    return this.request<string>(
      `/spec/specs/${encodeURIComponent(specId)}/markdown`,
    );
  }

  /** Save a spec edited as ``spec.md`` prose; re-renders `manifest.yaml` to match. */
  putSpecMarkdown(specId: string, content: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/markdown`,
      { method: "PUT", body: { content } },
    );
  }

  /**
   * Read a spec's ``manifest.yaml`` serialization — the precise machine/CI/agent
   * format (kept in sync with `spec.md`).
   */
  getSpecManifestYaml(specId: string): Promise<string> {
    return this.request<string>(
      `/spec/specs/${encodeURIComponent(specId)}/manifest`,
    );
  }

  /**
   * Save a spec edited (or created) as ``manifest.yaml``; re-renders `spec.md`
   * to match. Both formats are first-class: a spec can be created and edited
   * from either.
   */
  putSpecManifestYaml(specId: string, content: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/manifest`,
      { method: "PUT", body: { content } },
    );
  }

  /**
   * List a spec's version history, newest first. A version is recorded on
   * every save (Guided / Markdown / YAML), so this reflects every edit ever
   * made to the spec, not just lifecycle transitions.
   */
  listSpecVersions(specId: string): Promise<SpecVersionSummary[]> {
    return this.request<SpecVersionSummary[]>(
      `/spec/specs/${encodeURIComponent(specId)}/versions`,
    );
  }

  /** Read one version's full snapshot (manifest + both serializations). */
  getSpecVersion(specId: string, versionNumber: number): Promise<SpecVersionDetail> {
    return this.request<SpecVersionDetail>(
      `/spec/specs/${encodeURIComponent(specId)}/versions/${versionNumber}`,
    );
  }

  /** Diff two versions of a spec: line-level markdown + structured manifest. */
  diffSpecVersions(
    specId: string,
    fromVersion: number,
    toVersion: number,
  ): Promise<SpecVersionDiff> {
    return this.request<SpecVersionDiff>(
      `/spec/specs/${encodeURIComponent(specId)}/versions/${fromVersion}/diff/${toVersion}`,
    );
  }

  /** Add a question template for a person to answer. */
  clarifySpec(specId: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/clarify`,
      { method: "POST" },
    );
  }

  /** Write a plan template + placeholder ADR for a person to fill in. */
  planSpec(specId: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/plan`,
      { method: "POST" },
    );
  }

  /** Approve a spec — the human gate that advances it out of clarification. */
  approveSpec(specId: string, factIds?: string[]): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/approve`,
      { method: "POST", ...(factIds ? { body: { fact_ids: factIds } } : {}) },
    );
  }

  /** The world-model facts behind a spec's approval, or that would be behind it now (#775). */
  getSpecFacts(specId: string): Promise<SpecFacts> {
    return this.request<SpecFacts>(`/spec/specs/${encodeURIComponent(specId)}/facts`);
  }

  /** Reject a spec at the human gate — persists the decision + note (409 once approved). */
  rejectSpec(specId: string, note: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/reject`,
      { method: "POST", body: { note } },
    );
  }

  /** Request changes on a spec at the human gate — persists the decision + note (409 once approved). */
  requestSpecChanges(specId: string, note: string): Promise<SpecManifest> {
    return this.request<SpecManifest>(
      `/spec/specs/${encodeURIComponent(specId)}/request-changes`,
      { method: "POST", body: { note } },
    );
  }

  /** Generate implementation tasks from an *approved* spec (409 if not). */
  generateTasks(specId: string): Promise<TaskDTO[]> {
    return this.request<TaskDTO[]>(
      `/spec/specs/${encodeURIComponent(specId)}/tasks`,
      { method: "POST" },
    );
  }

  /** Validate a task against its spec (requirement-to-test traceability). */
  validateTask(taskId: string): Promise<ValidationReport> {
    return this.request<ValidationReport>(
      `/spec/tasks/${encodeURIComponent(taskId)}/validate`,
      { method: "POST" },
    );
  }

  /**
   * BYOK AI spec drafting (`ss-draft` / `ss-ai-panel`): draft a `spec.md` from
   * a one-line goal via the workspace's model router + `ModelClient`, seeded
   * with the project constitution when `project_id` is given. Draft-only —
   * nothing is persisted; the caller streams `spec_md` into the Guided or
   * Markdown editor for a human to refine and save.
   */
  draftSpec(body: {
    goal: string;
    epic_id?: string;
    project_id?: string;
  }): Promise<SpecDraft> {
    return this.request<SpecDraft>("/spec/draft", { method: "POST", body });
  }

  /**
   * `ss-import`: import an existing markdown or YAML spec (uploaded/pasted from
   * outside SCF) as a `spec.md` draft. Parse/normalize only — no model call.
   * Draft-only, like `draftSpec` — nothing is persisted; the caller reviews the
   * result in the Markdown/Guided editor before saving.
   */
  importSpec(body: {
    content: string;
    source_format?: "markdown" | "yaml" | "auto";
  }): Promise<SpecImport> {
    return this.request<SpecImport>("/spec/import", { method: "POST", body });
  }

  /** Read a project's constitution (404 if it was never initialised). */
  getConstitution(projectId: string): Promise<Constitution> {
    return this.request<Constitution>(
      `/spec/constitution/${encodeURIComponent(projectId)}`,
    );
  }

  // --- Onboarding / guided walkthrough ------------------------------------ //

  /**
   * Derived progress for the first-run guided walkthrough: how far the user has
   * advanced through the "spec -> run -> review PR -> merge" loop. Composed from
   * three existing router reads (specs, approvals, deployments) so the tour can
   * reflect real workspace state without a bespoke backend endpoint.
   */
  async getOnboardingProgress(projectId: string): Promise<OnboardingProgress> {
    const [dashboard, approvals, deployments] = await Promise.all([
      this.getProjectSpecOverview(projectId),
      this.listApprovals({ project_id: projectId }),
      this.listProjectDeployments(projectId),
    ]);
    return deriveOnboardingProgress(projectId, {
      specs: dashboard.specs ?? [],
      approvals,
      deployments,
    });
  }

  // --- Observability (run-trace viewer) ----------------------------------- //

  /** Assemble a step-level trace for one agent run (redacted, ordered). */
  getRunTrace(runId: string): Promise<RunTrace> {
    return this.request<RunTrace>(
      `/observability/runs/${encodeURIComponent(runId)}/trace`,
    );
  }

  /**
   * Time-Travel Runs: replay a persisted `RunRecording` cassette by
   * substitution and diff it against the tape. `runId` here is the
   * `RunRecording` id (a separate id space from the `AgentRunResult.run_id`
   * this viewer otherwise shows) — see `scf_api.routers.agent.replay_run`.
   */
  replayRun(
    runId: string,
    objective: ReplayObjectiveInput,
  ): Promise<ReplayRunResult> {
    return this.request<ReplayRunResult>(
      `/agent/runs/${encodeURIComponent(runId)}/replay`,
      { method: "POST", body: { objective } },
    );
  }

  // --- Agent runs ---------------------------------------------------------- //

  /** The workspace's runs, newest first. */
  getAgentRun(runId: string): Promise<AgentRunResult> {
    return this.request<AgentRunResult>(`/agent/runs/${encodeURIComponent(runId)}`);
  }

  listAgentRuns(query?: { limit?: number; offset?: number }): Promise<AgentRunSummary[]> {
    return this.request<AgentRunSummary[]>("/agent/runs", { query });
  }

  /** Start a run from a tracker issue; the server re-fetches the issue itself. */
  startRunFromTracker(trackerRef: string): Promise<StartRunResult> {
    return this.request<StartRunResult>("/agent/runs", {
      method: "POST",
      body: { tracker_ref: trackerRef },
    });
  }

  /** The run's pull request status and first merge blocker; 404 when it opened none. */
  getRunPullRequest(runId: string): Promise<PullRequestStatus> {
    return this.request<PullRequestStatus>(
      `/agent/runs/${encodeURIComponent(runId)}/pull-request`,
    );
  }

  /** The run's server-sent event stream; the session cookie authenticates it. */
  runEventsUrl(runId: string): string {
    return buildUrl(this.baseUrl, `/agent/runs/${encodeURIComponent(runId)}/events`);
  }

  // --- Cost & observability metrics (F38) --------------------------------- //

  /** Aggregate spend for a scope with a grouped breakdown (phase/provider/model). */
  getCostSummary(query?: CostSummaryQuery): Promise<CostSummary> {
    return this.request<CostSummary>("/cost/summary", {
      query: query as RequestOptions["query"],
    });
  }

  /** Bucketed spend over time, one series per group key. */
  getCostTimeseries(query?: CostTimeseriesQuery): Promise<CostTimeseries> {
    return this.request<CostTimeseries>("/cost/timeseries", {
      query: query as RequestOptions["query"],
    });
  }

  // --- Adaptive Orchestration settings (ao-settings-api) ------------------ //

  /** Every role's effective `{model_or_tier, effort}` (optionally project-scoped). */
  listAoRoleConfig(projectId?: string): Promise<RoleConfigListResponse> {
    return this.request<RoleConfigListResponse>("/ao/role-config", {
      query: projectId ? { project_id: projectId } : undefined,
    });
  }

  /** Pin a workspace- or project-scoped override for one role (admin). */
  upsertAoRoleConfig(
    role: AgentRole,
    body: RoleConfigUpsertRequest,
    projectId?: string,
  ): Promise<RoleConfigOut> {
    return this.request<RoleConfigOut>(
      `/ao/role-config/${encodeURIComponent(role)}`,
      {
        method: "PUT",
        body,
        query: projectId ? { project_id: projectId } : undefined,
      },
    );
  }

  /** Remove an override for one role, reverting to the next fallback (admin). */
  deleteAoRoleConfig(role: AgentRole, projectId?: string): Promise<RoleConfigOut> {
    return this.request<RoleConfigOut>(
      `/ao/role-config/${encodeURIComponent(role)}`,
      {
        method: "DELETE",
        query: projectId ? { project_id: projectId } : undefined,
      },
    );
  }

  /** Workspace-wide auto-route toggle, tier-model map, complexity thresholds. */
  getAoSettings(): Promise<AoSettingsOut> {
    return this.request<AoSettingsOut>("/ao/settings");
  }

  /** Update the workspace-wide Adaptive Orchestration settings (admin). */
  updateAoSettings(body: AoSettingsUpdateRequest): Promise<AoSettingsOut> {
    return this.request<AoSettingsOut>("/ao/settings", { method: "PUT", body });
  }

  /** What tier/model/strategy a sample task would get under this workspace's settings. */
  previewAoRouting(body: RoutingPreviewRequest): Promise<RoutingPreviewResponse> {
    return this.request<RoutingPreviewResponse>("/ao/routing-preview", {
      method: "POST",
      body,
    });
  }

  /** Self-Eval Gate facts: enforcement flag, private suite, recorded baseline. */
  getSelfEvalStatus(): Promise<SelfEvalStatusOut> {
    return this.request<SelfEvalStatusOut>("/ao/self-eval/status");
  }

  /**
   * Enqueue the worker-owned `scf.self_eval.run` task for this workspace
   * (admin, 202). The run itself is minutes-long and agent-driven — it scores
   * the private suite and records the baseline; this call only queues it.
   */
  runSelfEval(): Promise<SelfEvalRunAccepted> {
    return this.request<SelfEvalRunAccepted>("/ao/self-eval/runs", {
      method: "POST",
    });
  }

  /**
   * The in-process F38 metric registry as Prometheus text exposition. Returns
   * an empty string when observability is disabled (the registry is a no-op).
   * The caller parses it (see `observability-metrics.ts`).
   */
  getMetricsExposition(): Promise<string> {
    return this.request<string>("/observability/metrics");
  }

  /** The factory metrics, over the last 30 days unless the query says otherwise (#196). */
  getFactoryMetrics(): Promise<FactoryMetricsReport> {
    return this.request<FactoryMetricsReport>("/observability/analytics/factory");
  }

  /** The workspace's budgets and what is spent of each. */
  listBudgets(): Promise<BudgetStatus[]> {
    return this.request<BudgetStatus[]>("/observability/analytics/budgets");
  }

  /** The landed and closed changes of the last 30 days, newest first (#618). */
  listChanges(query?: RequestOptions["query"]): Promise<ChangeList> {
    return this.request<ChangeList>("/changes", { query });
  }

  // --- Marketplace (F32 integration marketplace) -------------------------- //

  /** The catalog: community skill profiles + MCP connectors (workspace-scoped). */
  listListings(query?: RequestOptions["query"]): Promise<Listing[]> {
    return this.request<Listing[]>("/marketplace/listings", { query });
  }

  /** One package with its full version history (manifest + provenance). */
  getListing(registrySlug: string, slug: string): Promise<ListingDetail> {
    return this.request<ListingDetail>(
      `/marketplace/listings/${encodeURIComponent(registrySlug)}/${encodeURIComponent(slug)}`,
    );
  }

  /** Dry-run an install: verification result, warnings, admin follow-ups. */
  previewInstall(body: InstallRequest): Promise<InstallPlan> {
    return this.request<InstallPlan>("/marketplace/preview", {
      method: "POST",
      body,
    });
  }

  /** Install a package into the workspace (admin). */
  installPackage(body: InstallRequest): Promise<InstallResult> {
    return this.request<InstallResult>("/marketplace/install", {
      method: "POST",
      body,
    });
  }

  /** Installed packages, with any available update surfaced per row. */
  listInstallations(): Promise<Installation[]> {
    return this.request<Installation[]>("/marketplace/installations");
  }

  /** Update an installation to `version` (or the latest compatible). */
  updateInstallation(
    installationId: string,
    version?: string,
  ): Promise<InstallResult> {
    return this.request<InstallResult>(
      `/marketplace/installations/${encodeURIComponent(installationId)}/update`,
      { method: "POST", query: version ? { version } : undefined },
    );
  }

  /** Registry sources the workspace can publish into (picker for the publish form). */
  listRegistries(): Promise<Registry[]> {
    return this.request<Registry[]>("/marketplace/registries");
  }

  /**
   * Author a package straight into the workspace's catalog — the in-app
   * counterpart to the offline `scf marketplace package` CLI step. Any
   * member may publish; the artifact is validated server-side before persist.
   */
  publishListing(body: ListingPublishRequest): Promise<ListingDetail> {
    return this.request<ListingDetail>("/marketplace/publish", {
      method: "POST",
      body,
    });
  }

  // --- Public benchmark leaderboard (F35 /public router) ------------------ //
  // Unauthenticated, read-only, payload-free. 404s (not disabled/enabled) when
  // `SCF_PUBLIC_LEADERBOARD_ENABLED` is off, same as every other route here.

  /** Every published benchmark suite, most recent first server-side. */
  listPublicBenchmarks(): Promise<PublicBenchmark[]> {
    return this.request<PublicBenchmark[]>("/public/benchmarks");
  }

  /** A suite's ranked, verified-first public leaderboard. */
  getPublicLeaderboard(slug: string, version: string): Promise<PublicLeaderboard> {
    return this.request<PublicLeaderboard>(
      `/public/leaderboard/${encodeURIComponent(slug)}/${encodeURIComponent(version)}`,
    );
  }

  // --- Audit log (F39 canonical /audit query surface) --------------------- //

  /** A cursor-paginated, redacted page of the immutable audit log. */
  listAudit(query?: AuditQuery): Promise<AuditListResponse> {
    return this.request<AuditListResponse>("/audit", {
      query: query as RequestOptions["query"],
    });
  }

  /** The filter vocabulary (actions / actor types / resources / outcomes). */
  getAuditVocabulary(): Promise<AuditVocabulary> {
    return this.request<AuditVocabulary>("/audit/actions");
  }

  /** One audit entry by id (workspace-isolated; foreign ids 404). */
  getAuditEntry(entryId: string): Promise<AuditEntry> {
    return this.request<AuditEntry>(`/audit/${encodeURIComponent(entryId)}`);
  }

  /** Re-walk the workspace's audit hash chain and return the integrity verdict. */
  verifyAuditChain(body?: {
    from_seq?: number;
    to_seq?: number;
  }): Promise<ChainVerifyResult> {
    return this.request<ChainVerifyResult>("/audit/verify", {
      method: "POST",
      body: body ?? {},
    });
  }

  /**
   * Stream the audit log as NDJSON (chain hashes included; re-verifiable
   * offline). Returns the raw body text — each line is one JSON entry.
   */
  exportAuditNdjson(query?: { from?: string; to?: string }): Promise<string> {
    return this.request<string>("/audit/export", {
      query: query as RequestOptions["query"],
    });
  }

  // --- Sprints & velocity (F26 sprint router) ----------------------------- //

  /** Every sprint for a project, newest scope first (GET /projects/{id}/sprints). */
  listProjectSprints(
    projectId: string,
    query?: RequestOptions["query"],
  ): Promise<Sprint[]> {
    return this.request<Sprint[]>(
      `/projects/${encodeURIComponent(projectId)}/sprints`,
      { query },
    );
  }

  /** Committed-vs-completed velocity + forecast over the last `n` sprints. */
  getVelocityDashboard(
    projectId: string,
    last?: number,
  ): Promise<VelocityDashboard> {
    return this.request<VelocityDashboard>(
      `/projects/${encodeURIComponent(projectId)}/velocity`,
      { query: last ? { last } : undefined },
    );
  }

  /** A sprint's day-by-day burndown (remaining vs ideal). */
  getSprintBurndown(sprintId: string): Promise<BurndownSeries> {
    return this.request<BurndownSeries>(
      `/sprints/${encodeURIComponent(sprintId)}/burndown`,
    );
  }

  /** The sprint report: velocity rollup + tasks bucketed by outcome. */
  getSprintReport(sprintId: string): Promise<SprintReport> {
    return this.request<SprintReport>(
      `/sprints/${encodeURIComponent(sprintId)}/report`,
    );
  }

  /** Start a planned sprint (baselines committed scope). WRITE-gated. */
  startSprint(sprintId: string): Promise<Sprint> {
    return this.request<Sprint>(
      `/sprints/${encodeURIComponent(sprintId)}/start`,
      { method: "POST" },
    );
  }

  /** Complete an active sprint, routing carryover. Returns its report. */
  completeSprint(
    sprintId: string,
    body: CompleteSprintRequest = {},
  ): Promise<SprintReport> {
    return this.request<SprintReport>(
      `/sprints/${encodeURIComponent(sprintId)}/complete`,
      { method: "POST", body },
    );
  }

  /** Each member's declared capacity vs. their assigned committed-task points. */
  getSprintCapacity(sprintId: string): Promise<CapacityReport> {
    return this.request<CapacityReport>(
      `/sprints/${encodeURIComponent(sprintId)}/capacity`,
    );
  }

  /** The sprint goal's keyword coverage across its current tasks (F40 PM depth). */
  getSprintGoalAlignment(sprintId: string): Promise<GoalAlignment> {
    return this.request<GoalAlignment>(
      `/sprints/${encodeURIComponent(sprintId)}/goal-alignment`,
    );
  }

  /** A project's Cumulative Flow Diagram over `[start, end]` (F40 PM depth). */
  getProjectCfd(
    projectId: string,
    start: string,
    end: string,
  ): Promise<CFDSeries> {
    return this.request<CFDSeries>(
      `/projects/${encodeURIComponent(projectId)}/cfd`,
      { query: { start, end } },
    );
  }

  /** A project's per-task cycle/lead time + averages (F40 PM depth). */
  getProjectCycleLeadTime(projectId: string): Promise<CycleLeadTimeReport> {
    return this.request<CycleLeadTimeReport>(
      `/projects/${encodeURIComponent(projectId)}/cycle-lead-time`,
    );
  }

  /**
   * Combined throughput/predictability trend across a set of projects
   * (F40 PM depth). `project_ids` is repeated (not comma-joined) per the
   * FastAPI `Query(list[UUID])` binding, so it's built into the path rather
   * than the scalar `query` map.
   */
  getPortfolioVelocity(
    projectIds: string[],
    last?: number,
  ): Promise<PortfolioVelocity> {
    const ids = projectIds
      .map((id) => `project_ids=${encodeURIComponent(id)}`)
      .join("&");
    return this.request<PortfolioVelocity>(
      `/portfolio/velocity?${ids}`,
      { query: last ? { last } : undefined },
    );
  }

  // --- Deployments & gates (F31 deployment-gates) ------------------------- //

  /** A project's promotion pipeline: ranked environments + what's live on each. */
  getDeploymentPipeline(projectId: string): Promise<PipelineRead> {
    return this.request<PipelineRead>(
      `/projects/${encodeURIComponent(projectId)}/pipeline`,
    );
  }

  /** Recent deployments for a project (optionally by environment / state). */
  listProjectDeployments(
    projectId: string,
    query?: DeploymentListQuery,
  ): Promise<DeploymentRead[]> {
    return this.request<DeploymentRead[]>(
      `/projects/${encodeURIComponent(projectId)}/deployments`,
      { query: query as RequestOptions["query"] },
    );
  }

  /** One deployment's detail: gate evaluation, per-check results, transitions. */
  getDeployment(deploymentId: string): Promise<DeploymentDetail> {
    return this.request<DeploymentDetail>(
      `/deployments/${encodeURIComponent(deploymentId)}`,
    );
  }

  /** Request a promotion of a commit to an environment (WRITE-gated). */
  requestDeployment(
    projectId: string,
    body: DeploymentRequestBody,
  ): Promise<DeploymentRead> {
    return this.request<DeploymentRead>(
      `/projects/${encodeURIComponent(projectId)}/deployments`,
      { method: "POST", body },
    );
  }

  /** Approve / reject / request-changes on a gated deployment (WRITE-gated). */
  decideDeployment(
    deploymentId: string,
    body: DeploymentDecisionRequest,
  ): Promise<DeploymentRead> {
    return this.request<DeploymentRead>(
      `/deployments/${encodeURIComponent(deploymentId)}/decision`,
      { method: "POST", body },
    );
  }

  /** Cancel an in-flight deployment (WRITE-gated). */
  cancelDeployment(deploymentId: string): Promise<DeploymentRead> {
    return this.request<DeploymentRead>(
      `/deployments/${encodeURIComponent(deploymentId)}/cancel`,
      { method: "POST" },
    );
  }

  /** Roll back a succeeded deployment (WRITE-gated). */
  rollbackDeployment(deploymentId: string): Promise<DeploymentRead> {
    return this.request<DeploymentRead>(
      `/deployments/${encodeURIComponent(deploymentId)}/rollback`,
      { method: "POST" },
    );
  }

  // --- Enterprise SSO + SCIM (F33 auth/sso admin routers) ----------------- //

  /** The workspace SAML configuration (admin-only; 404 when unconfigured). */
  getSsoConfig(workspaceId: string): Promise<SsoConfig> {
    return this.request<SsoConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso`,
    );
  }

  /** Create or replace the workspace SAML configuration (admin-only). */
  putSsoConfig(workspaceId: string, body: SsoConfigInput): Promise<SsoConfig> {
    return this.request<SsoConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso`,
      { method: "PUT", body },
    );
  }

  /** Enable SSO for the workspace. */
  enableSso(workspaceId: string): Promise<SsoConfig> {
    return this.request<SsoConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso/enable`,
      { method: "POST" },
    );
  }

  /** Disable SSO (break-glass guarded: 409 without a local admin). */
  disableSso(workspaceId: string): Promise<SsoConfig> {
    return this.request<SsoConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso/disable`,
      { method: "POST" },
    );
  }

  /** Delete the workspace SAML configuration entirely. */
  deleteSsoConfig(workspaceId: string): Promise<void> {
    return this.request<void>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso`,
      { method: "DELETE" },
    );
  }

  /** Validation-only SAML round trip (never mints a session). */
  testSsoConfig(
    workspaceId: string,
    samlResponse: string,
  ): Promise<SamlTestResult> {
    return this.request<SamlTestResult>(
      `/workspaces/${encodeURIComponent(workspaceId)}/sso/test`,
      { method: "POST", body: { saml_response: samlResponse } },
    );
  }

  /** SCIM provisioning tokens for the workspace (redacted). */
  listScimTokens(workspaceId: string): Promise<ScimTokenInfo[]> {
    return this.request<ScimTokenInfo[]>(
      `/workspaces/${encodeURIComponent(workspaceId)}/scim/tokens`,
    );
  }

  /** Issue a SCIM bearer token; the raw value is returned exactly once. */
  createScimToken(
    workspaceId: string,
    body: ScimTokenCreateRequest,
  ): Promise<ScimTokenCreated> {
    return this.request<ScimTokenCreated>(
      `/workspaces/${encodeURIComponent(workspaceId)}/scim/tokens`,
      { method: "POST", body },
    );
  }

  /** Revoke a SCIM token. */
  revokeScimToken(workspaceId: string, tokenId: string): Promise<void> {
    return this.request<void>(
      `/workspaces/${encodeURIComponent(workspaceId)}/scim/tokens/${encodeURIComponent(tokenId)}`,
      { method: "DELETE" },
    );
  }

  /** Home-realm discovery: does this email's domain route to SSO? */
  discoverSso(body: HrdDiscoverRequest): Promise<HrdDiscoverResponse> {
    return this.request<HrdDiscoverResponse>("/auth/saml/discover", {
      method: "POST",
      body,
    });
  }

  /** The workspace OIDC configuration (admin-only; 404 when unconfigured). */
  getOidcConfig(workspaceId: string): Promise<OidcConfig> {
    return this.request<OidcConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/oidc`,
    );
  }

  /** Create or replace the workspace OIDC configuration (admin-only). */
  putOidcConfig(
    workspaceId: string,
    body: OidcConfigInput,
  ): Promise<OidcConfig> {
    return this.request<OidcConfig>(
      `/workspaces/${encodeURIComponent(workspaceId)}/oidc`,
      { method: "PUT", body },
    );
  }

  // --- External PM adapters (F18 /integrations/pm router) ----------------- //

  /** Every external PM connection in the workspace (redaction-safe). */
  listPmConnections(): Promise<PmConnection[]> {
    return this.request<PmConnection[]>("/integrations/pm/connections");
  }

  /** One connection with its per-state link tallies. */
  getPmConnection(connectionId: string): Promise<PmConnectionDetail> {
    return this.request<PmConnectionDetail>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}`,
    );
  }

  /** Create (connect) an external PM adapter (admin-only); shows its webhook secret once. */
  createPmConnection(
    body: PmConnectionConfigInput,
  ): Promise<PmConnectionWithSecret> {
    return this.request<PmConnectionWithSecret>("/integrations/pm/connections", {
      method: "POST",
      body,
    });
  }

  /** Make a new webhook secret, shown once (admin-only); the old one stops working. */
  replacePmWebhookSecret(connectionId: string): Promise<PmConnectionWithSecret> {
    return this.request<PmConnectionWithSecret>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}/webhook-secret`,
      { method: "POST" },
    );
  }

  /** Keep the webhook secret that the provider made (admin-only); no answer has it. */
  enterPmWebhookSecret(connectionId: string, secret: string): Promise<PmConnection> {
    return this.request<PmConnection>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}/webhook-secret`,
      { method: "PUT", body: { secret } },
    );
  }

  /** Answer the provider's next request to set a webhook up, once (admin-only). */
  startPmWebhookSetup(connectionId: string): Promise<PmConnection> {
    return this.request<PmConnection>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}/webhook-setup`,
      { method: "POST" },
    );
  }

  /** Patch a connection's mapping / policy / enabled flag (admin-only). */
  patchPmConnection(
    connectionId: string,
    body: PmConnectionPatch,
  ): Promise<PmConnection> {
    return this.request<PmConnection>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}`,
      { method: "PATCH", body },
    );
  }

  /** Disconnect (disable + best-effort webhook unregister); links are retained. */
  disconnectPmConnection(connectionId: string): Promise<PmConnection> {
    return this.request<PmConnection>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}`,
      { method: "DELETE" },
    );
  }

  /** Live health probe against the provider (admin-only). */
  testPmConnection(connectionId: string): Promise<PmHealthResult> {
    return this.request<PmHealthResult>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}/test`,
      { method: "POST" },
    );
  }

  /** Durable task ↔ issue links, optionally filtered to a sync state. */
  listPmLinks(connectionId: string, state?: PmSyncState): Promise<PmLink[]> {
    return this.request<PmLink[]>(
      `/integrations/pm/connections/${encodeURIComponent(connectionId)}/links`,
      { query: state ? { state } : undefined },
    );
  }

  // --- Multi-team & RBAC (F30 authz routers) ------------------------------ //
  // Every route is implicitly scoped to the authenticated principal's
  // workspace (no workspace path param); the server enforces the escalation +
  // last-admin-lockout invariants and returns 403/409 on violation.

  /** Role grants in the workspace (filterable by principal / scope). */
  listRoleGrants(query?: RoleGrantQuery): Promise<RoleGrant[]> {
    return this.request<RoleGrant[]>("/access/grants", {
      query: query as RequestOptions["query"],
    });
  }

  /** Grant a role to a principal at a scope (WRITE-gated: `role.grant`). */
  createRoleGrant(body: RoleGrantInput): Promise<RoleGrant> {
    return this.request<RoleGrant>("/access/grants", { method: "POST", body });
  }

  /** Revoke a role grant (409 when it would remove the last workspace admin). */
  revokeRoleGrant(grantId: string): Promise<void> {
    return this.request<void>(
      `/access/grants/${encodeURIComponent(grantId)}`,
      { method: "DELETE" },
    );
  }

  /** Every team in the workspace (excludes archived by default server-side). */
  listTeams(query?: RequestOptions["query"]): Promise<Team[]> {
    return this.request<Team[]>("/teams", { query });
  }

  /** Create a team (WRITE-gated: `team.manage`). */
  createTeam(body: TeamInput): Promise<Team> {
    return this.request<Team>("/teams", { method: "POST", body });
  }

  /** A team's members with their team roles. */
  listTeamMembers(teamId: string): Promise<TeamMember[]> {
    return this.request<TeamMember[]>(
      `/teams/${encodeURIComponent(teamId)}/members`,
    );
  }

  /** Add a member to a team (WRITE-gated: `team.member.manage`). */
  addTeamMember(teamId: string, body: TeamMemberInput): Promise<TeamMember> {
    return this.request<TeamMember>(
      `/teams/${encodeURIComponent(teamId)}/members`,
      { method: "POST", body },
    );
  }

  /** Change a member's team role (lead / member). */
  setTeamMemberRole(
    teamId: string,
    userId: string,
    teamRole: TeamRole,
  ): Promise<TeamMember> {
    return this.request<TeamMember>(
      `/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(userId)}`,
      { method: "PATCH", body: { team_role: teamRole } },
    );
  }

  /** Remove a member from a team. */
  removeTeamMember(teamId: string, userId: string): Promise<void> {
    return this.request<void>(
      `/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(userId)}`,
      { method: "DELETE" },
    );
  }

  /** The projects the caller can see, oldest first. */
  listProjects(): Promise<ProjectSummary[]> {
    return this.request<ProjectSummary[]>("/projects");
  }

  /** A project's visibility + per-team access (404 when invisible/foreign). */
  getProjectAccess(projectId: string): Promise<ProjectAccess> {
    return this.request<ProjectAccess>(
      `/projects/${encodeURIComponent(projectId)}/access`,
    );
  }

  /** Set a project's visibility (WRITE-gated: `project.admin`). */
  setProjectVisibility(
    projectId: string,
    body: ProjectVisibilityInput,
  ): Promise<ProjectAccess> {
    return this.request<ProjectAccess>(
      `/projects/${encodeURIComponent(projectId)}/visibility`,
      { method: "PUT", body },
    );
  }

  /** Grant or update a team's access level on a project. */
  upsertProjectTeamAccess(
    projectId: string,
    body: ProjectTeamAccessInput,
  ): Promise<ProjectTeamAccess> {
    return this.request<ProjectTeamAccess>(
      `/projects/${encodeURIComponent(projectId)}/team-access`,
      { method: "POST", body },
    );
  }

  /** Remove a team's access on a project. */
  removeProjectTeamAccess(projectId: string, teamId: string): Promise<void> {
    return this.request<void>(
      `/projects/${encodeURIComponent(projectId)}/team-access/${encodeURIComponent(teamId)}`,
      { method: "DELETE" },
    );
  }

  // --- Workflow visual editor (F28 /workflow/editor router) --------------- //

  /** The registry palette: states, events, guards, effects, skills, modes. */
  getWorkflowCatalog(): Promise<WorkflowCatalog> {
    return this.request<WorkflowCatalog>("/workflow/editor/catalog");
  }

  /** Every workflow definition in the workspace (bundled + custom + forks). */
  listWorkflowDefinitions(): Promise<WorkflowDefinitionSummary[]> {
    return this.request<WorkflowDefinitionSummary[]>(
      "/workflow/editor/definitions",
    );
  }

  /** One definition with its published + draft revisions (graph + issues). */
  getWorkflowDefinition(name: string): Promise<WorkflowDefinitionDetail> {
    return this.request<WorkflowDefinitionDetail>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}`,
    );
  }

  /** Author a new custom workflow (admin). Seeds an initial draft. */
  createWorkflowDefinition(
    body: CreateWorkflowDefinition,
  ): Promise<WorkflowDefinitionDetail> {
    return this.request<WorkflowDefinitionDetail>(
      "/workflow/editor/definitions",
      { method: "POST", body },
    );
  }

  /** Fork a read-only bundled workflow into an editable copy (admin). */
  forkBundledWorkflow(name: string): Promise<WorkflowDefinitionDetail> {
    return this.request<WorkflowDefinitionDetail>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}/fork`,
      { method: "POST" },
    );
  }

  /** Copy a workspace definition (e.g. a marketplace line) to a new name (admin). */
  forkWorkflowDefinition(
    source: string,
    body: ForkWorkflowRequest,
  ): Promise<WorkflowDefinitionDetail> {
    return this.request<WorkflowDefinitionDetail>(
      `/workflow/editor/definitions/${encodeURIComponent(source)}/fork`,
      { method: "POST", body },
    );
  }

  /** Save the working graph as the draft; returns it re-validated server-side. */
  saveWorkflowDraft(
    name: string,
    body: SaveWorkflowDraftRequest,
  ): Promise<WorkflowRevisionDetail> {
    return this.request<WorkflowRevisionDetail>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}/draft`,
      { method: "PUT", body },
    );
  }

  /** Re-run validation on the saved draft; returns every issue (errors + warnings). */
  validateWorkflowDraft(name: string): Promise<WorkflowValidationIssue[]> {
    return this.request<WorkflowValidationIssue[]>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}/draft/validate`,
      { method: "POST" },
    );
  }

  /** Publish the draft as the new active revision (admin). 409 when errors remain. */
  publishWorkflow(name: string): Promise<WorkflowRevisionDetail> {
    return this.request<WorkflowRevisionDetail>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}/publish`,
      { method: "POST" },
    );
  }

  /** A definition's revision history (newest edits last; drafts + published). */
  listWorkflowRevisions(name: string): Promise<WorkflowRevisionSummary[]> {
    return this.request<WorkflowRevisionSummary[]>(
      `/workflow/editor/definitions/${encodeURIComponent(name)}/revisions`,
    );
  }

  // --- World model (bitemporal knowledge graph, /world router) ------------ //

  /** Search entities by name/label on both clocks (`at` / `as_of`). */
  listWorldEntities(query?: WorldEntityQuery): Promise<EntityListOut> {
    return this.request<EntityListOut>("/world/entities", {
      query: query as RequestOptions["query"],
    });
  }

  /** One entity's profile: names plus its subject- and object-side facts. */
  getWorldEntity(
    entityId: string,
    query?: WorldTimeQuery,
  ): Promise<EntityProfileOut> {
    return this.request<EntityProfileOut>(
      `/world/entities/${encodeURIComponent(entityId)}`,
      { query: query as RequestOptions["query"] },
    );
  }

  /** Record-axis events for an entity: asserted / invalidated (with reason). */
  getWorldEntityChanges(
    entityId: string,
    query?: WorldChangeQuery,
  ): Promise<ChangesOut> {
    return this.request<ChangesOut>(
      `/world/entities/${encodeURIComponent(entityId)}/changes`,
      { query: query as RequestOptions["query"] },
    );
  }

  /** Rename a thing or change its kind. */
  changeWorldEntity(
    entityId: string,
    body: { label?: string; type_key?: string },
  ): Promise<EntityOut> {
    return this.request(`/world/entities/${encodeURIComponent(entityId)}`, {
      method: "PATCH",
      body,
    });
  }

  /** Correct a fact: another takes its place. */
  correctWorldFact(factId: string, body: WorldStatementIn): Promise<FactOut> {
    return this.request(
      `/world/facts/${encodeURIComponent(factId)}/supersede`,
      { method: "POST", body },
    );
  }

  withdrawWorldFact(
    factId: string,
    body: { reason: WorldWithdrawReason },
  ): Promise<FactOut> {
    return this.request(`/world/facts/${encodeURIComponent(factId)}/retract`, {
      method: "POST",
      body,
    });
  }

  /** Who merged what, when and why, newest first. */
  listWorldMerges(query?: { offset?: number }): Promise<WorldMergesOut> {
    return this.request<WorldMergesOut>("/world/merges", {
      query: { ...query },
    });
  }

  /** Make one thing part of another. */
  mergeWorldEntities(body: {
    survivor_id: string;
    merged_id: string;
    reason: string;
  }): Promise<WorldMergeOut> {
    return this.request("/world/merges", { method: "POST", body });
  }

  undoWorldMerge(
    mergeId: string,
    body: { reason: string | null },
  ): Promise<WorldMergeOut> {
    return this.request(
      `/world/merges/${encodeURIComponent(mergeId)}/revert`,
      { method: "POST", body },
    );
  }

  /** What was read in documents and thrown out, newest first. */
  listWorldDrops(query?: { offset?: number }): Promise<WorldDropsOut> {
    return this.request<WorldDropsOut>("/world/drops", {
      query: { ...query },
    });
  }

  // --- Connected databases (/world/databases, #786) -------------------------- //

  listWorldDatabases(): Promise<{ items: WorldDatabaseOut[] }> {
    return this.request("/world/databases");
  }

  connectWorldDatabase(body: WorldDatabaseIn): Promise<WorldDatabaseOut> {
    return this.request("/world/databases", { method: "POST", body });
  }

  updateWorldDatabase(
    id: string,
    body: WorldDatabaseEditIn,
  ): Promise<WorldDatabaseOut> {
    return this.request(`/world/databases/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body,
    });
  }

  removeWorldDatabase(id: string): Promise<void> {
    return this.request(`/world/databases/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  }

  /** Every table and column that the login can read (admin). */
  getWorldDatabaseCatalogue(id: string): Promise<DatabaseCatalogue> {
    return this.request(
      `/world/databases/${encodeURIComponent(id)}/catalogue`,
    );
  }

  /** What the tables mean in the vocabulary, and what SCF suggests. */
  listWorldDatabaseLinks(id: string): Promise<DatabaseTableLinksOut> {
    return this.request(`/world/databases/${encodeURIComponent(id)}/links`);
  }

  /** Say what a table means, in place of what was said before. */
  linkWorldDatabaseTable(
    id: string,
    body: DatabaseTableLinkIn,
  ): Promise<DatabaseTableLinkOut> {
    return this.request(`/world/databases/${encodeURIComponent(id)}/links`, {
      method: "PUT",
      body,
    });
  }

  unlinkWorldDatabaseTable(id: string, linkId: string): Promise<void> {
    return this.request(
      `/world/databases/${encodeURIComponent(id)}/links/${encodeURIComponent(linkId)}`,
      { method: "DELETE" },
    );
  }

  // --- Chat with the world model (/world/chat, #773 and #774) --------------- //

  listConversations(): Promise<ChatConversationList> {
    return this.request("/world/conversations", { query: { limit: 200 } });
  }

  createConversation(): Promise<ChatConversation> {
    return this.request("/world/conversations", { method: "POST", body: {} });
  }

  getConversation(id: string): Promise<ChatConversationDetail> {
    return this.request(`/world/conversations/${encodeURIComponent(id)}`);
  }

  renameConversation(id: string, title: string): Promise<ChatConversation> {
    return this.request(`/world/conversations/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: { title },
    });
  }

  deleteConversation(id: string): Promise<void> {
    return this.request(`/world/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  getChatSettings(): Promise<ChatSettings> {
    return this.request("/world/settings/chat");
  }

  setChatSettings(body: ChatSettings): Promise<ChatSettings> {
    return this.request("/world/settings/chat", { method: "PUT", body });
  }

  /** Ask, and get each event of the answer as it arrives. Aborting `signal` stops the answer. */
  async *askChat(body: ChatQuestion, signal: AbortSignal): AsyncGenerator<ChatEvent> {
    const response = await this.send(
      "/world/chat",
      { method: "POST", body, signal },
      "text/event-stream",
    );
    if (!response.body) return;
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let rest = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      const blocks = (rest + decoder.decode(value, { stream: true })).split("\n\n");
      rest = blocks.pop() ?? "";
      for (const block of blocks) {
        const event = /^event: (.*)\ndata: (.*)$/.exec(block);
        if (event) yield { name: event[1], data: JSON.parse(event[2]) } as ChatEvent;
      }
    }
  }

  /** The address of an export, for a download link; the session cookie goes with it. */
  worldExportUrl(
    what: "facts" | "vocabulary",
    { format, ...time }: { format: "turtle" | "jsonld" } & WorldTimeQuery,
  ): string {
    return what === "facts"
      ? buildUrl(this.baseUrl, "/world/export", { format, ...time })
      : buildUrl(this.baseUrl, "/world/export/ontology", { format });
  }

  /** Functional conflicts and reasoning violations at a world time. */
  listWorldConflicts(query?: {
    at?: string;
    sort?: "oldest";
    limit?: number;
    offset?: number;
  }): Promise<ConflictsOut> {
    return this.request<ConflictsOut>("/world/conflicts", {
      query: query as RequestOptions["query"],
    });
  }

  /** Leave a contradiction be until its facts change. */
  dismissWorldConflict(key: string, query?: { at?: string }): Promise<unknown> {
    return this.request(`/world/conflicts/${encodeURIComponent(key)}/dismiss`, {
      method: "POST",
      query,
    });
  }

  /** What removing a fact for good takes with it (admin, signed in). */
  previewWorldRemoval(
    factId: string,
    alsoFactIds: string[] = [],
  ): Promise<WorldRemovalPreviewOut> {
    const also = alsoFactIds.map((id) => `also_fact_ids=${encodeURIComponent(id)}`);
    return this.request(
      `/world/facts/${encodeURIComponent(factId)}/removal?${also.join("&")}`,
    );
  }

  /** Remove a fact's content for good; 409 when what would go has changed. */
  removeWorldFact(factId: string, body: WorldRemovalIn): Promise<unknown> {
    return this.request(`/world/facts/${encodeURIComponent(factId)}/removal`, {
      method: "POST",
      body,
    });
  }

  /** How much waits for a person, by queue. */
  getWorldQueue(): Promise<WorldQueueOut> {
    return this.request("/world/queue");
  }

  /** Facts with their evidence, oldest first; `doubtful` ones have little confidence. */
  listWorldFacts(query: {
    doubtful?: boolean;
    limit?: number;
    offset?: number;
  }): Promise<WorldFactsOut> {
    return this.request("/world/facts", { query });
  }

  /** Say that a low-confidence fact is right, so that it leaves its queue. */
  confirmWorldFact(factId: string): Promise<unknown> {
    return this.request(`/world/facts/${encodeURIComponent(factId)}/confirm`, {
      method: "POST",
    });
  }

  /** The background work that runs, failed or waits. */
  listWorldJobs(query?: { offset?: number }): Promise<WorldJobsOut> {
    return this.request("/world/jobs", { query: { ...query } });
  }

  /** Start background work again, or stop it (admin). */
  changeWorldJob(
    job: Pick<WorldJobOut, "kind" | "id">,
    change: "retry" | "cancel",
  ): Promise<unknown> {
    return this.request(
      `/world/jobs/${job.kind}/${encodeURIComponent(job.id)}/${change}`,
      { method: "POST" },
    );
  }

  /** What changed in the world model and who did it, newest first. */
  listWorldActivity(query?: { offset?: number }): Promise<WorldActivityListOut> {
    return this.request("/world/activity", { query: { ...query } });
  }

  /** Decide up to 100 suggestions; one that fails leaves the rest be. */
  decideWorldProposals(
    decisions: { proposal_id: string; accept: boolean; reason?: string }[],
  ): Promise<{ items: WorldOneDecided[] }> {
    return this.request("/world/proposals/decisions", {
      method: "POST",
      body: { decisions },
    });
  }

  /** The proposal review queue, newest first, optionally by status. */
  listWorldProposals(query?: WorldProposalQuery): Promise<ProposalListOut> {
    return this.request<ProposalListOut>("/world/proposals", {
      query: query as RequestOptions["query"],
    });
  }

  /** What the words in documents mean in the vocabulary. */
  listWorldLinks(): Promise<{ items: WorldPhraseLinkOut[] }> {
    return this.request("/world/links");
  }

  /** Undo a link: the facts it gave go, and the documents' own words show again. */
  undoWorldLink(linkId: string): Promise<unknown> {
    return this.request(`/world/links/${encodeURIComponent(linkId)}`, {
      method: "DELETE",
    });
  }

  /** The rules people wrote. */
  listWorldRules(): Promise<{ items: WorldRuleOut[] }> {
    return this.request("/world/rules");
  }

  /** What a rule would match now. Keeps nothing. */
  previewWorldRule(body: {
    definition: WorldRuleDefinition;
    key?: string;
  }): Promise<WorldRuleMatchesOut> {
    return this.request("/world/rules/preview", { method: "POST", body });
  }

  createWorldRule(body: WorldRuleIn): Promise<WorldRuleOut> {
    return this.request("/world/rules", { method: "POST", body });
  }

  updateWorldRule(
    key: string,
    body: Omit<WorldRuleIn, "key">,
  ): Promise<WorldRuleOut> {
    return this.request(`/world/rules/${encodeURIComponent(key)}`, {
      method: "PUT",
      body,
    });
  }

  deleteWorldRule(key: string): Promise<void> {
    return this.request(`/world/rules/${encodeURIComponent(key)}`, {
      method: "DELETE",
    });
  }

  listWorldRuleMatches(
    key: string,
    query?: WorldTimeQuery,
  ): Promise<WorldRuleMatchesOut> {
    return this.request(`/world/rules/${encodeURIComponent(key)}/matches`, {
      query: query as RequestOptions["query"],
    });
  }

  /** The workspace's scenarios, the last changed first. */
  listWorldScenarios(): Promise<{ items: WorldScenarioOut[] }> {
    return this.request("/world/scenarios");
  }

  createWorldScenario(body: WorldScenarioIn): Promise<WorldScenarioDetailOut> {
    return this.request("/world/scenarios", { method: "POST", body });
  }

  getWorldScenario(id: string): Promise<WorldScenarioDetailOut> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}`);
  }

  updateWorldScenario(
    id: string,
    body: WorldScenarioIn,
  ): Promise<WorldScenarioDetailOut> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body,
    });
  }

  deleteWorldScenario(id: string): Promise<void> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  }

  /** Set all the changes of a scenario, in place of those before. */
  setWorldScenarioChanges(
    id: string,
    changes: WorldScenarioChangeIn[],
  ): Promise<WorldScenarioDetailOut> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}/changes`, {
      method: "PUT",
      body: { changes },
    });
  }

  getWorldScenarioResult(id: string): Promise<WorldScenarioResultOut> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}/result`);
  }

  /** Suggest its changes for real. Somebody else decides on each. */
  suggestWorldScenario(id: string): Promise<{ proposal_ids: string[] }> {
    return this.request(`/world/scenarios/${encodeURIComponent(id)}/suggest`, {
      method: "POST",
    });
  }

  /** How many model calls a day keeping the world model up may take; 0 is off. */
  getWorldUpkeep(): Promise<{ calls_per_day: number }> {
    return this.request("/world/settings/upkeep");
  }

  setWorldUpkeep(callsPerDay: number): Promise<unknown> {
    return this.request("/world/settings/upkeep", {
      method: "PUT",
      body: { calls_per_day: callsPerDay },
    });
  }

  /** How often people decide suggestions as SCF would have. */
  getWorldAgreement(): Promise<{ items: WorldAgreementOut[] }> {
    return this.request("/world/agreement");
  }

  /** Whether SCF accepts easy suggestions of each kind by itself. */
  getWorldAutoAccept(): Promise<{ items: WorldAutoAcceptOut[] }> {
    return this.request("/world/settings/auto-accept");
  }

  setWorldAutoAccept(kind: string, enabled: boolean): Promise<unknown> {
    return this.request("/world/settings/auto-accept", {
      method: "PUT",
      body: { kind, enabled },
    });
  }

  /** Accept or reject a proposal (people decide; never its proposer). */
  decideWorldProposal(
    proposalId: string,
    body: ProposalDecisionIn,
  ): Promise<ProposalDecisionOut> {
    return this.request<ProposalDecisionOut>(
      `/world/proposals/${encodeURIComponent(proposalId)}/decision`,
      { method: "POST", body },
    );
  }

  /** The vocabulary's kinds of things. */
  listWorldClasses(): Promise<{ items: WorldClassOut[] }> {
    return this.request("/world/ontology/classes");
  }

  createWorldClass(body: WorldClassIn): Promise<WorldClassOut> {
    return this.request("/world/ontology/classes", { method: "POST", body });
  }

  updateWorldClass(key: string, body: WorldClassEditIn): Promise<WorldClassOut> {
    return this.request(`/world/ontology/classes/${encodeURIComponent(key)}`, {
      method: "PUT",
      body,
    });
  }

  /** Remove a kind; one in use is refused (409) unless another replaces it. */
  deleteWorldClass(key: string, replaceWith?: string): Promise<void> {
    return this.request(`/world/ontology/classes/${encodeURIComponent(key)}`, {
      method: "DELETE",
      query: { replace_with: replaceWith },
    });
  }

  /** The vocabulary's relations. */
  listWorldRelations(): Promise<{ items: WorldRelationOut[] }> {
    return this.request("/world/ontology/relations");
  }

  createWorldRelation(body: WorldRelationIn): Promise<WorldRelationOut> {
    return this.request("/world/ontology/relations", { method: "POST", body });
  }

  updateWorldRelation(
    key: string,
    body: WorldRelationEditIn,
  ): Promise<WorldRelationOut> {
    return this.request(
      `/world/ontology/relations/${encodeURIComponent(key)}`,
      { method: "PUT", body },
    );
  }

  /** Remove a relation; one in use is refused (409) unless another replaces it. */
  deleteWorldRelation(key: string, replaceWith?: string): Promise<void> {
    return this.request(
      `/world/ontology/relations/${encodeURIComponent(key)}`,
      { method: "DELETE", query: { replace_with: replaceWith } },
    );
  }

  /** What is wrong with the vocabulary as a whole. */
  checkWorldVocabulary(): Promise<{ items: WorldVocabularyProblemOut[] }> {
    return this.request("/world/ontology/check");
  }

  listWorldVocabularyPacks(): Promise<{ items: WorldVocabularyPackOut[] }> {
    return this.request("/world/ontology/packs");
  }

  listWorldVocabularyImports(): Promise<WorldVocabularyImportsOut> {
    return this.request("/world/ontology/imports");
  }

  /** What importing a pack or a file would do. Changes nothing. */
  previewWorldVocabulary(
    body: WorldVocabularySource,
  ): Promise<WorldVocabularyPreviewOut> {
    return this.request("/world/ontology/imports/preview", {
      method: "POST",
      body,
    });
  }

  /** Import it as previewed; 409 when the vocabulary changed since. */
  importWorldVocabulary(
    body: WorldVocabularyImportIn,
  ): Promise<WorldVocabularyImportOut> {
    return this.request("/world/ontology/imports", { method: "POST", body });
  }

  /** Remove what an import added; 409 when any of it is in use. */
  takeOutWorldVocabulary(id: string): Promise<void> {
    return this.request(`/world/ontology/imports/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  }
}

async function parseBody(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) {
    return null;
  }
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** Process-wide default client (browser/server share the same base URL). */
export const apiClient = new ScfApiClient();
