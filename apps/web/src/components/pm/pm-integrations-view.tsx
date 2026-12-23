"use client";

import {
  Activity,
  ArrowRight,
  Cable,
  Check,
  GitMerge,
  Inbox,
  KeyRound,
  Loader2,
  Plug,
  PlugZap,
  Plus,
  RefreshCw,
  Save,
  ShieldAlert,
  SlidersHorizontal,
  Trash2,
  Unplug,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";

import { useRegisterCommands } from "@/components/command-palette";
import { toast } from "@/components/ui/toast";
import { ApiError, apiClient, type ScfApiClient } from "@/lib/api/client";
import {
  useCreatePmConnection,
  useDisconnectPmConnection,
  usePatchPmConnection,
  usePmConnection,
  usePmConnections,
  usePmLinks,
  useTestPmConnection,
} from "@/lib/api/pm";
import {
  PM_CONFLICT_POLICIES,
  PM_PROVIDERS,
  PM_STATUS_CATEGORIES,
  PM_SYNC_DIRECTIONS,
  PM_SYNC_STATES,
  type PmConflictPolicy,
  type PmConnection,
  type PmConnectionConfigInput,
  type PmConnectionWithSecret,
  type PmHealthResult,
  type PmProvider,
  type PmSyncDirection,
} from "@/lib/api/types";
import { rich, t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import {
  conflictPolicyHint,
  conflictPolicyLabel,
  connectionStatusMeta,
  isConnectionEnabled,
  providerLabel,
  relativeTime,
  rowsToStatusMap,
  statusCategoryLabel,
  statusMapToRows,
  summarizeLinks,
  syncDirectionHint,
  syncDirectionLabel,
  syncStateMeta,
  type StatusMapRow,
  type Tone,
} from "./pm-meta";
import { makesItsOwnSecret, ProviderWebhookDialog } from "./provider-webhook-dialog";
import { WebhookSecretDialog } from "./webhook-secret-dialog";

const FIELD =
  "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const TONE_BADGE: Record<Tone, string> = {
  success: "border-success/40 bg-success/10 text-success",
  warning: "border-warning/40 bg-warning/10 text-warning",
  danger: "border-danger/40 bg-danger/10 text-danger",
  info: "border-spark/40 bg-spark/15 text-foreground",
  muted: "border-border bg-muted text-muted-foreground",
};

const TONE_DOT: Record<Tone, string> = {
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-danger",
  info: "bg-spark",
  muted: "bg-muted-foreground",
};

function mutationMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403)
      return t("You don't have permission to change PM integrations.");
    if (error.status === 409)
      return t("A connection for that project already exists.");
    if (error.status === 404) return t("That connection no longer exists.");
    const detail = (error.body as { detail?: unknown } | null)?.detail;
    if (error.status === 422 && typeof detail === "string") return detail;
    if (error.status === 400)
      return t("Some details look invalid. Check the fields and try again.");
  }
  return t("Something went wrong. Please try again.");
}

export interface PmIntegrationsViewProps {
  client?: ScfApiClient;
}

type ViewMode = "detail" | "new";

/**
 * PM integrations (F18) — the workspace's external project-management control
 * plane. A rail of connected Jira / Linear adapters on the left; on the right,
 * the selected connection's connect details, live sync health, a status-map
 * editor, and a conflict inbox — or the connect form when adding one. Ember is
 * spent on a single primary per view: "Connect a PM tool" in the empty state,
 * "Connect" in the form, and "Save mapping" once the status map is edited.
 */
export function PmIntegrationsView({
  client = apiClient,
}: PmIntegrationsViewProps) {
  const connectionsQuery = usePmConnections(client);
  const connections = useMemo(
    () => connectionsQuery.data ?? [],
    [connectionsQuery.data],
  );

  const [mode, setMode] = useState<ViewMode>("detail");
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const effectiveId =
    mode === "new" ? null : (selectedId ?? connections[0]?.id ?? null);

  const select = useCallback((id: string) => {
    setSelectedId(id);
    setMode("detail");
  }, []);

  const openNew = useCallback(() => setMode("new"), []);
  const closeNew = useCallback(() => setMode("detail"), []);

  const [created, setCreated] = useState<PmConnectionWithSecret | null>(null);
  const onConnected = useCallback((conn: PmConnectionWithSecret) => {
    setSelectedId(conn.id);
    setMode("detail");
    setCreated(conn);
  }, []);

  // Keyboard-first: open the connect form from the command palette.
  const openNewRef = useRef(openNew);
  useEffect(() => {
    openNewRef.current = openNew;
  }, [openNew]);
  const commands = useMemo(
    () => [
      {
        id: "pm-new-connection",
        label: t("Connect a PM tool"),
        group: t("Integrations"),
        icon: <Plus />,
        run: () => openNewRef.current(),
      },
    ],
    [],
  );
  useRegisterCommands("pm-integrations", commands);

  if (connectionsQuery.isLoading) {
    return <ScreenSkeleton />;
  }
  if (connectionsQuery.isError) {
    return <ScreenError onRetry={() => void connectionsQuery.refetch()} />;
  }

  const empty = connections.length === 0;

  return (
    <div
      data-testid="pm-view"
      className="mx-auto flex w-full max-w-6xl flex-col gap-6"
    >
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex items-start gap-3">
          <span className="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-border bg-muted/60 text-primary">
            <Cable className="h-5 w-5" aria-hidden />
          </span>
          <div>
            <h1 className="font-display text-xl font-semibold tracking-tight">
              {t("PM integrations")}
            </h1>
            <p className="text-sm text-muted-foreground">
              {t("Bring issues from your project management tool onto an SCF board.")}
            </p>
          </div>
        </div>
        {!empty ? (
          <button
            type="button"
            data-testid="pm-new-open"
            onClick={openNew}
            className="inline-flex h-9 items-center gap-2 rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Plus className="h-4 w-4" aria-hidden />
            {t("New connection")}
          </button>
        ) : null}
      </header>

      {empty && mode !== "new" ? (
        <EmptyState onConnect={openNew} />
      ) : mode === "new" ? (
        <ConnectionForm
          client={client}
          onCancel={empty ? undefined : closeNew}
          onConnected={onConnected}
        />
      ) : (
        <div className="grid gap-6 lg:grid-cols-[18rem_minmax(0,1fr)]">
          <ConnectionRail
            connections={connections}
            activeId={effectiveId}
            onSelect={select}
          />
          {effectiveId ? (
            <ConnectionDetail
              key={effectiveId}
              connectionId={effectiveId}
              client={client}
            />
          ) : null}
        </div>
      )}

      {created && makesItsOwnSecret(created.provider) ? (
        <ProviderWebhookDialog
          connection={created}
          client={client}
          errorMessage={mutationMessage}
          onClose={() => setCreated(null)}
        />
      ) : created ? (
        <WebhookSecretDialog
          connection={created}
          created={created}
          client={client}
          errorMessage={mutationMessage}
          onClose={() => setCreated(null)}
        />
      ) : null}
    </div>
  );
}

// --- Connection rail ------------------------------------------------------- //

function ConnectionRail({
  connections,
  activeId,
  onSelect,
}: {
  connections: PmConnection[];
  activeId: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <nav
      aria-label={t("PM connections")}
      data-testid="pm-rail"
      className="flex flex-col gap-1.5"
    >
      {connections.map((conn) => {
        const active = conn.id === activeId;
        const meta = connectionStatusMeta(conn.status);
        return (
          <button
            key={conn.id}
            type="button"
            data-testid={`pm-conn-${conn.id}`}
            data-active={active}
            aria-current={active ? "true" : undefined}
            onClick={() => onSelect(conn.id)}
            className={cn(
              "flex items-center gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              active
                ? "border-border bg-card shadow-sm"
                : "border-transparent hover:border-border hover:bg-accent/50",
            )}
          >
            <ProviderTile provider={conn.provider} />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm font-medium text-foreground">
                {conn.name}
              </span>
              <span className="block truncate font-mono text-[11px] text-muted-foreground">
                {conn.external_project_key}
              </span>
            </span>
            <span
              className={cn("h-2 w-2 shrink-0 rounded-full", TONE_DOT[meta.tone])}
              aria-label={meta.label}
              title={meta.label}
            />
          </button>
        );
      })}
    </nav>
  );
}

function ProviderTile({
  provider,
  className,
}: {
  provider: PmProvider;
  className?: string;
}) {
  return (
    <span
      className={cn(
        "flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-border bg-muted/60 font-display text-sm font-semibold text-primary",
        className,
      )}
      aria-hidden
    >
      {providerLabel(provider).charAt(0).toUpperCase()}
    </span>
  );
}

// --- Connection detail ----------------------------------------------------- //

function ConnectionDetail({
  connectionId,
  client,
}: {
  connectionId: string;
  client: ScfApiClient;
}) {
  const detailQuery = usePmConnection(connectionId, client);
  const patch = usePatchPmConnection(client);
  const disconnect = useDisconnectPmConnection(client);
  const test = useTestPmConnection(client);

  const detail = detailQuery.data;

  const [rows, setRows] = useState<StatusMapRow[]>([]);
  const [seeded, setSeeded] = useState(false);
  const [mapError, setMapError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [replacingSecret, setReplacingSecret] = useState(false);

  // Seed the status-map editor from the loaded config exactly once, so a
  // background refetch never clobbers an in-progress edit.
  if (!seeded && detail) {
    setSeeded(true);
    setRows(statusMapToRows(detail.status_map));
  }

  const savedMap = detail?.status_map ?? {};
  const draftMap = useMemo(() => rowsToStatusMap(rows), [rows]);
  const mapDirty = useMemo(
    () => JSON.stringify(draftMap) !== JSON.stringify(savedMap),
    [draftMap, savedMap],
  );

  const saveMap = useCallback(() => {
    if (!mapDirty || patch.isPending) return;
    setMapError(null);
    patch.mutate(
      { connectionId, body: { status_map: draftMap } },
      {
        onSuccess: () => toast.success(t("Status mapping saved.")),
        onError: (err) => setMapError(mutationMessage(err)),
      },
    );
  }, [mapDirty, patch, connectionId, draftMap]);

  const runTest = useCallback(() => {
    if (test.isPending) return;
    test.mutate(connectionId);
  }, [test, connectionId]);

  // Keyboard-first detail actions.
  const saveRef = useRef(saveMap);
  const testRef = useRef(runTest);
  useEffect(() => {
    saveRef.current = saveMap;
    testRef.current = runTest;
  }, [saveMap, runTest]);
  const commands = useMemo(
    () => [
      {
        id: `pm-test-${connectionId}`,
        label: t("Test PM connection"),
        group: t("Integrations"),
        icon: <RefreshCw />,
        run: () => testRef.current(),
      },
      {
        id: `pm-save-map-${connectionId}`,
        label: t("Save PM status mapping"),
        group: t("Integrations"),
        icon: <Save />,
        run: () => saveRef.current(),
      },
    ],
    [connectionId],
  );
  useRegisterCommands(`pm-detail-${connectionId}`, commands);

  if (detailQuery.isLoading) {
    return <DetailSkeleton />;
  }
  if (detailQuery.isError || !detail) {
    return (
      <DetailError onRetry={() => void detailQuery.refetch()} />
    );
  }

  const meta = connectionStatusMeta(detail.status);
  const enabled = isConnectionEnabled(detail.status);
  const rollup = summarizeLinks(detail.link_counts);

  const onPatch = (
    body: { sync_direction?: PmSyncDirection; conflict_policy?: PmConflictPolicy; enabled?: boolean },
  ) => {
    setActionError(null);
    patch.mutate(
      { connectionId, body },
      {
        onSuccess: () => {
          if (body.enabled !== undefined) {
            toast.success(body.enabled ? t("Sync enabled.") : t("Sync paused."));
          } else if (body.sync_direction !== undefined) {
            toast.success(t("Sync direction updated."));
          } else if (body.conflict_policy !== undefined) {
            toast.success(t("Conflict policy updated."));
          }
        },
        onError: (err) => setActionError(mutationMessage(err)),
      },
    );
  };

  return (
    <div data-testid="pm-detail" className="flex min-w-0 flex-col gap-6">
      {/* Header */}
      <section className="flex flex-col gap-4 rounded-xl border border-border bg-card p-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="flex items-start gap-3">
            <ProviderTile provider={detail.provider} className="h-10 w-10" />
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="font-display text-lg font-semibold tracking-tight">
                  {detail.name}
                </h2>
                <StatusBadge
                  testid="pm-status-badge"
                  tone={meta.tone}
                  label={meta.label}
                />
              </div>
              <p className="mt-0.5 text-sm text-muted-foreground">
                {providerLabel(detail.provider)}
                <span aria-hidden> · </span>
                <span className="font-mono text-xs">
                  {detail.external_project_key}
                </span>
                {detail.account_label ? (
                  <>
                    <span aria-hidden> · </span>
                    {detail.account_label}
                  </>
                ) : null}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Toggle
              testid="pm-enable-toggle"
              checked={enabled}
              disabled={patch.isPending}
              onChange={(next) => onPatch({ enabled: next })}
              label={enabled ? t("Sync enabled") : t("Sync paused")}
            />
            <button
              type="button"
              data-testid="pm-test"
              onClick={runTest}
              disabled={test.isPending}
              className="inline-flex h-9 items-center gap-2 rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
            >
              {test.isPending ? (
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
              ) : (
                <RefreshCw className="h-4 w-4" aria-hidden />
              )}
              {t("Test connection")}
            </button>
            {detail.provider !== "generic" ? (
              <button
                type="button"
                data-testid="pm-webhook-secret-new"
                onClick={() => setReplacingSecret(true)}
                className="inline-flex h-9 items-center gap-2 rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <KeyRound className="h-4 w-4" aria-hidden />
                {makesItsOwnSecret(detail.provider)
                  ? t("Set up webhook")
                  : t("New webhook secret")}
              </button>
            ) : null}
            <button
              type="button"
              data-testid="pm-disconnect"
              onClick={() => {
                setActionError(null);
                disconnect.mutate(connectionId, {
                  onSuccess: () => toast.success(t("Connection disconnected.")),
                  onError: (err) => setActionError(mutationMessage(err)),
                });
              }}
              disabled={disconnect.isPending || detail.status === "disabled"}
              className="inline-flex h-9 items-center gap-2 rounded-md border border-danger/40 px-3 text-sm font-medium text-danger transition-colors hover:bg-danger/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
            >
              <Unplug className="h-4 w-4" aria-hidden />
              {t("Disconnect")}
            </button>
          </div>
        </div>

        {actionError ? (
          <p role="alert" className="text-sm text-danger">
            {actionError}
          </p>
        ) : null}

        <dl className="grid grid-cols-2 gap-x-6 gap-y-3 border-t border-border pt-4 sm:grid-cols-4">
          <Meta label={t("Last checked")} value={relativeTime(detail.last_health_at)} />
          <Meta
            label={t("Last full sync")}
            value={relativeTime(detail.last_full_sync_at)}
          />
          <Meta
            label={t("Credential")}
            value={detail.has_credential ? t("Stored") : t("Missing")}
            tone={detail.has_credential ? undefined : "danger"}
          />
          <Meta
            label={t("Webhook")}
            value={detail.has_webhook_secret ? t("Verified") : t("Not set")}
            tone={detail.has_webhook_secret ? undefined : "muted"}
          />
        </dl>
      </section>

      {replacingSecret && makesItsOwnSecret(detail.provider) ? (
        <ProviderWebhookDialog
          connection={detail}
          client={client}
          errorMessage={mutationMessage}
          onClose={() => setReplacingSecret(false)}
        />
      ) : replacingSecret ? (
        <WebhookSecretDialog
          connection={detail}
          client={client}
          errorMessage={mutationMessage}
          onClose={() => setReplacingSecret(false)}
        />
      ) : null}

      {/* Sync health */}
      <Card
        icon={<Activity className="h-5 w-5" aria-hidden />}
        title={t("Sync health")}
        description={t("Live link state, direction and conflict policy for this connection.")}
      >
        <div
          data-testid="pm-health-strip"
          className="grid grid-cols-2 gap-2 sm:grid-cols-5"
        >
          {PM_SYNC_STATES.map((state) => {
            const stateMeta = syncStateMeta(state);
            const count = detail.link_counts?.[state] ?? 0;
            return (
              <div
                key={state}
                data-testid={`pm-health-${state}`}
                className="flex flex-col gap-1 rounded-lg border border-border bg-muted/30 px-3 py-2.5"
              >
                <span className="flex items-center gap-1.5">
                  <span
                    className={cn(
                      "h-1.5 w-1.5 rounded-full",
                      TONE_DOT[stateMeta.tone],
                    )}
                    aria-hidden
                  />
                  <span className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
                    {stateMeta.label}
                  </span>
                </span>
                <span className="font-display text-xl font-semibold tabular-nums text-foreground">
                  {count}
                </span>
              </div>
            );
          })}
        </div>

        <p className="text-xs text-muted-foreground">
          {rollup.total === 0
            ? t("No tasks linked yet. Links appear as tasks sync with the provider.")
            : rollup.total === 1 ? rollup.conflicts > 0 ? t(
              "{synced} of {total} linked task in sync · {conflicts} awaiting resolution.",
              { synced: rollup.synced, total: rollup.total, conflicts: rollup.conflicts },
            ) : t(
              "{synced} of {total} linked task in sync.",
              { synced: rollup.synced, total: rollup.total },
            ) : rollup.conflicts > 0 ? t(
              "{synced} of {total} linked tasks in sync · {conflicts} awaiting resolution.",
              { synced: rollup.synced, total: rollup.total, conflicts: rollup.conflicts },
            ) : t(
              "{synced} of {total} linked tasks in sync.",
              { synced: rollup.synced, total: rollup.total },
            )}
        </p>

        {test.isSuccess && test.data ? (
          <HealthResult data={test.data} />
        ) : test.isError ? (
          <p
            role="alert"
            data-testid="pm-health-error"
            className="rounded-md border border-danger/40 bg-danger/10 px-3 py-2 text-xs text-danger"
          >
            {t("The health probe failed. The provider may be unreachable — try again.")}
          </p>
        ) : null}

        <div className="grid gap-4 border-t border-border pt-4 sm:grid-cols-2">
          <Field label={t("Sync direction")} hint={syncDirectionHint(detail.sync_direction)}>
            <select
              aria-label={t("Sync direction")}
              value={detail.sync_direction}
              disabled={patch.isPending}
              onChange={(e) =>
                onPatch({ sync_direction: e.target.value as PmSyncDirection })
              }
              className={FIELD}
            >
              {PM_SYNC_DIRECTIONS.map((d) => (
                <option key={d} value={d}>
                  {syncDirectionLabel(d)}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label={t("Conflict policy")}
            hint={conflictPolicyHint(detail.conflict_policy)}
          >
            <select
              aria-label={t("Conflict policy")}
              value={detail.conflict_policy}
              disabled={patch.isPending}
              onChange={(e) =>
                onPatch({ conflict_policy: e.target.value as PmConflictPolicy })
              }
              className={FIELD}
            >
              {PM_CONFLICT_POLICIES.map((p) => (
                <option key={p} value={p}>
                  {conflictPolicyLabel(p)}
                </option>
              ))}
            </select>
          </Field>
        </div>
      </Card>

      {/* Status map editor */}
      <Card
        icon={<SlidersHorizontal className="h-5 w-5" aria-hidden />}
        title={t("Status mapping")}
        description={t("Map the provider's workflow states onto SCF's board categories.")}
      >
        <div data-testid="pm-statusmap" className="flex flex-col gap-2">
          {rows.length === 0 ? (
            <p
              data-testid="pm-statusmap-empty"
              className="rounded-md border border-dashed border-border bg-muted/40 px-3 py-4 text-sm text-muted-foreground"
            >
              {rich(
                "No status mappings yet. Add a row to map a provider state (e.g. {span}) onto an SCF category.",
                { span: <span className="font-mono text-xs">{t("In Review")}</span> },
              )}
            </p>
          ) : (
            <ul className="flex flex-col gap-2">
              {rows.map((row, index) => (
                <li
                  key={index}
                  data-testid="pm-map-row"
                  className="grid grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)_auto] items-center gap-2"
                >
                  <input
                    aria-label={t("Provider status {index}", { index: index + 1 })}
                    value={row.external}
                    onChange={(e) =>
                      setRows((prev) =>
                        prev.map((r, i) =>
                          i === index ? { ...r, external: e.target.value } : r,
                        ),
                      )
                    }
                    placeholder={t("Provider status")}
                    className={cn(FIELD, "font-mono text-xs")}
                  />
                  <ArrowRight
                    className="h-4 w-4 shrink-0 text-muted-foreground"
                    aria-hidden
                  />
                  <select
                    aria-label={t("SCF category {index}", { index: index + 1 })}
                    value={row.category}
                    onChange={(e) =>
                      setRows((prev) =>
                        prev.map((r, i) =>
                          i === index ? { ...r, category: e.target.value } : r,
                        ),
                      )
                    }
                    className={FIELD}
                  >
                    {PM_STATUS_CATEGORIES.map((c) => (
                      <option key={c} value={c}>
                        {statusCategoryLabel(c)}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    aria-label={t("Remove mapping {index}", { index: index + 1 })}
                    onClick={() =>
                      setRows((prev) => prev.filter((_, i) => i !== index))
                    }
                    className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-md border border-border text-muted-foreground transition-colors hover:border-danger/40 hover:text-danger focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <Trash2 className="h-4 w-4" aria-hidden />
                  </button>
                </li>
              ))}
            </ul>
          )}

          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <button
              type="button"
              data-testid="pm-map-add"
              onClick={() =>
                setRows((prev) => [...prev, { external: "", category: "unstarted" }])
              }
              className="inline-flex h-9 items-center gap-2 rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <Plus className="h-4 w-4" aria-hidden />
              {t("Add mapping")}
            </button>
            <div className="flex items-center gap-3">
              <span
                data-testid="pm-map-dirty"
                role="status"
                aria-live="polite"
                className="text-xs text-muted-foreground"
              >
                {patch.isPending
                  ? t("Saving…")
                  : mapDirty
                    ? t("Unsaved changes")
                    : t("All changes saved")}
              </span>
              <button
                type="button"
                data-testid="pm-map-save"
                onClick={saveMap}
                disabled={!mapDirty || patch.isPending}
                className="inline-flex h-9 items-center gap-2 rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
              >
                <Save className="h-4 w-4" aria-hidden />
                {t("Save mapping")}
              </button>
            </div>
          </div>
          {mapError ? (
            <p role="alert" className="text-sm text-danger">
              {mapError}
            </p>
          ) : null}
        </div>
      </Card>

      {/* Conflict inbox */}
      <ConflictInbox
        connectionId={connectionId}
        conflictPolicy={detail.conflict_policy}
        client={client}
      />
    </div>
  );
}

function HealthResult({ data }: { data: PmHealthResult }) {
  const ok = data.status === "connected";
  return (
    <div
      data-testid="pm-health-result"
      className={cn(
        "flex flex-col gap-1 rounded-md border px-3 py-2 text-xs",
        ok
          ? "border-success/40 bg-success/10 text-foreground"
          : "border-danger/40 bg-danger/10 text-foreground",
      )}
    >
      <span className="flex items-center gap-2 font-medium">
        {ok ? (
          <Check className="h-3.5 w-3.5 text-success" aria-hidden />
        ) : (
          <ShieldAlert className="h-3.5 w-3.5 text-danger" aria-hidden />
        )}
        {ok
          ? t("Connected in {latency_ms}ms", { latency_ms: Math.round(data.latency_ms) })
          : t("Probe failed")}
        {data.account ? (
          <span className="text-muted-foreground">· {data.account}</span>
        ) : null}
      </span>
      {ok && data.granted_scopes.length > 0 ? (
        <span className="font-mono text-[11px] text-muted-foreground">
          {data.granted_scopes.join(" · ")}
        </span>
      ) : null}
      {!ok && data.error ? (
        <span className="text-muted-foreground">{data.error}</span>
      ) : null}
    </div>
  );
}

// --- Conflict inbox -------------------------------------------------------- //

function ConflictInbox({
  connectionId,
  conflictPolicy,
  client,
}: {
  connectionId: string;
  conflictPolicy: PmConflictPolicy;
  client: ScfApiClient;
}) {
  const conflictsQuery = usePmLinks(connectionId, "conflict", client);
  const conflicts = conflictsQuery.data ?? [];

  return (
    <Card
      icon={<GitMerge className="h-5 w-5" aria-hidden />}
      title={t("Conflict inbox")}
      description={t(
        "Links that changed on both sides. Policy: {conflictPolicy}.",
        { conflictPolicy: conflictPolicyLabel(conflictPolicy) },
      )}
    >
      {conflictsQuery.isLoading ? (
        <div
          data-testid="pm-conflicts-loading"
          aria-busy="true"
          className="flex flex-col gap-2"
        >
          <div className="h-14 animate-pulse rounded-lg border border-border bg-muted/40" />
          <div className="h-14 animate-pulse rounded-lg border border-border bg-muted/40" />
        </div>
      ) : conflictsQuery.isError ? (
        <div
          data-testid="pm-conflicts-error"
          role="status"
          className="flex items-center justify-between gap-3 rounded-md border border-dashed border-border px-3 py-4 text-sm text-muted-foreground"
        >
          <span>{t("Couldn't load conflicts.")}</span>
          <button
            type="button"
            onClick={() => void conflictsQuery.refetch()}
            className="inline-flex h-8 items-center rounded-md border border-border px-3 text-xs font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t("Retry")}
          </button>
        </div>
      ) : conflicts.length === 0 ? (
        <div
          data-testid="pm-conflicts-empty"
          className="flex flex-col items-center gap-2 rounded-lg border border-dashed border-border px-6 py-10 text-center"
        >
          <Inbox className="h-7 w-7 text-muted-foreground" aria-hidden />
          <p className="text-sm font-medium text-foreground">{t("Inbox zero")}</p>
          <p className="max-w-sm text-xs text-muted-foreground">
            {rich(
              "No conflicts to resolve. Both-sides edits that clash under the {span} policy land here for a human call.",
              { span: <span className="font-medium">{t("manual")}</span> },
            )}
          </p>
        </div>
      ) : (
        <ul data-testid="pm-conflict-list" className="flex flex-col gap-2">
          {conflicts.map((link) => {
            const fields = Object.keys(link.conflict_detail ?? {});
            return (
              <li
                key={link.id}
                data-testid="pm-conflict-row"
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-warning/30 bg-warning/5 px-3 py-2.5"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-sm font-medium text-foreground">
                      {link.external_key}
                    </span>
                    <span className="rounded-full border border-warning/40 bg-warning/10 px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide text-warning">
                      {t("Conflict")}
                    </span>
                  </div>
                  <p className="mt-0.5 truncate text-xs text-muted-foreground">
                    {rich(
                      "SCF task {scf_task_id}{span}detected {last_synced_at}",
                      {
                        scf_task_id: <span className="font-mono">
                      {link.scf_task_id.slice(0, 8)}
                    </span>,
                        span: <span aria-hidden> · </span>,
                        last_synced_at: relativeTime(link.last_synced_at),
                      },
                    )}
                    {fields.length > 0 ? (
                      <>
                        <span aria-hidden> · </span>
                        {fields.length === 1 ? t("{count} field:", { count: fields.length }) : t("{count} fields:", { count: fields.length })}{" "}
                        <span className="font-mono">{fields.join(", ")}</span>
                      </>
                    ) : null}
                  </p>
                </div>
                <a
                  href={link.external_url}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md border border-border px-3 text-xs font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {t("Open in {provider}", { provider: providerLabel(link.provider) })}
                  <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                </a>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}

// --- Connect form ---------------------------------------------------------- //

interface ConnectForm {
  provider: PmProvider;
  name: string;
  externalProjectKey: string;
  externalBaseUrl: string;
  projectId: string;
  authType: "oauth" | "api_token";
  apiToken: string;
  apiTokenEmail: string;
  apiKey: string;
  syncDirection: PmSyncDirection;
  conflictPolicy: PmConflictPolicy;
}

function emptyForm(): ConnectForm {
  return {
    provider: "jira",
    name: "",
    externalProjectKey: "",
    externalBaseUrl: "",
    projectId: "",
    authType: "api_token",
    apiToken: "",
    apiTokenEmail: "",
    apiKey: "",
    syncDirection: "bidirectional",
    conflictPolicy: "external_wins",
  };
}

function ConnectionForm({
  client,
  onCancel,
  onConnected,
}: {
  client: ScfApiClient;
  onCancel?: () => void;
  onConnected: (conn: PmConnectionWithSecret) => void;
}) {
  const create = useCreatePmConnection(client);
  const [form, setForm] = useState<ConnectForm>(emptyForm);
  const [error, setError] = useState<string | null>(null);

  const patch = useCallback(
    <K extends keyof ConnectForm>(key: K, value: ConnectForm[K]) =>
      setForm((prev) => ({ ...prev, [key]: value })),
    [],
  );

  const isJira = form.provider === "jira";
  const isTrello = form.provider === "trello";
  const usesToken = form.authType === "api_token";

  const canConnect =
    form.name.trim().length > 0 &&
    form.externalProjectKey.trim().length > 0 &&
    form.projectId.trim().length > 0 &&
    (!isJira || form.externalBaseUrl.trim().length > 0) &&
    (!usesToken || form.apiToken.trim().length > 0) &&
    (!usesToken || !isJira || form.apiTokenEmail.trim().length > 0) &&
    (!usesToken || !isTrello || form.apiKey.trim().length > 0) &&
    !create.isPending;

  const submit = useCallback(() => {
    if (!canConnect) return;
    setError(null);
    const body: PmConnectionConfigInput = {
      provider: form.provider,
      name: form.name.trim(),
      project_id: form.projectId.trim(),
      external_project_key: form.externalProjectKey.trim(),
      external_base_url: form.externalBaseUrl.trim() || null,
      auth_type: form.authType,
      api_token: usesToken ? form.apiToken.trim() : null,
      api_token_email:
        usesToken && isJira ? form.apiTokenEmail.trim() : null,
      ...(usesToken && isTrello ? { api_key: form.apiKey.trim() } : {}),
      sync_direction: form.syncDirection,
      conflict_policy: form.conflictPolicy,
    };
    create.mutate(body, {
      onSuccess: (conn) => {
        toast.success(t("Connected to {name}.", { name: conn.name }));
        onConnected(conn);
      },
      onError: (err) => setError(mutationMessage(err)),
    });
  }, [canConnect, form, usesToken, isJira, isTrello, create, onConnected]);

  return (
    <Card
      icon={<PlugZap className="h-5 w-5" aria-hidden />}
      title={t("Connect a PM tool")}
      description={t("Link a project so its issues appear on an SCF board.")}
    >
      <form
        data-testid="pm-form"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          submit();
        }}
        className="flex flex-col gap-4"
      >
        <Field label={t("Provider")}>
          <SegmentedProvider
            value={form.provider}
            onChange={(p) => patch("provider", p)}
          />
        </Field>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label={t("Connection name")} required>
            <input
              aria-label={t("Connection name")}
              value={form.name}
              onChange={(e) => patch("name", e.target.value)}
              placeholder={t("Platform · Jira")}
              className={FIELD}
            />
          </Field>
          <Field label={t("External project key")} required hint={t("e.g. ENG")}>
            <input
              aria-label={t("External project key")}
              value={form.externalProjectKey}
              onChange={(e) => patch("externalProjectKey", e.target.value)}
              placeholder={t("ENG")}
              className={cn(FIELD, "font-mono text-xs")}
            />
          </Field>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label={t("SCF project")}
            required
            hint={t("the board project to sync")}
          >
            <input
              aria-label={t("SCF project")}
              value={form.projectId}
              onChange={(e) => patch("projectId", e.target.value)}
              placeholder={t("project id")}
              className={cn(FIELD, "font-mono text-xs")}
            />
          </Field>
          {isJira ? (
            <Field label={t("Jira site URL")} required>
              <input
                aria-label={t("Jira site URL")}
                value={form.externalBaseUrl}
                onChange={(e) => patch("externalBaseUrl", e.target.value)}
                placeholder={t("https://acme.atlassian.net")}
                className={cn(FIELD, "font-mono text-xs")}
              />
            </Field>
          ) : (
            <div className="hidden sm:block" aria-hidden />
          )}
        </div>

        <Field label={t("Authentication")}>
          <SegmentedAuth
            value={form.authType}
            onChange={(a) => patch("authType", a)}
          />
        </Field>

        {usesToken ? (
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label={t("API token")} required>
              <input
                aria-label={t("API token")}
                type="password"
                value={form.apiToken}
                onChange={(e) => patch("apiToken", e.target.value)}
                placeholder="•••••••••••••"
                className={cn(FIELD, "font-mono text-xs")}
              />
            </Field>
            {isJira ? (
              <Field label={t("Account email")} required hint={t("for Jira basic auth")}>
                <input
                  aria-label={t("Account email")}
                  type="email"
                  value={form.apiTokenEmail}
                  onChange={(e) => patch("apiTokenEmail", e.target.value)}
                  placeholder={t("you@acme.com")}
                  className={FIELD}
                />
              </Field>
            ) : null}
            {isTrello ? (
              <Field label={t("API key")} required hint={t("of the app the token is for")}>
                <input
                  aria-label={t("API key")}
                  value={form.apiKey}
                  onChange={(e) => patch("apiKey", e.target.value)}
                  className={cn(FIELD, "font-mono text-xs")}
                />
              </Field>
            ) : null}
          </div>
        ) : (
          <p
            data-testid="pm-oauth-note"
            className="rounded-md border border-dashed border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground"
          >
            {t("OAuth saves a pending connection; you'll finish authorization with the provider before the first sync runs.")}
          </p>
        )}

        <div className="grid gap-4 border-t border-border pt-4 sm:grid-cols-2">
          <Field label={t("Sync direction")}>
            <select
              aria-label={t("Sync direction")}
              value={form.syncDirection}
              onChange={(e) =>
                patch("syncDirection", e.target.value as PmSyncDirection)
              }
              className={FIELD}
            >
              {PM_SYNC_DIRECTIONS.map((d) => (
                <option key={d} value={d}>
                  {syncDirectionLabel(d)}
                </option>
              ))}
            </select>
          </Field>
          <Field label={t("Conflict policy")}>
            <select
              aria-label={t("Conflict policy")}
              value={form.conflictPolicy}
              onChange={(e) =>
                patch("conflictPolicy", e.target.value as PmConflictPolicy)
              }
              className={FIELD}
            >
              {PM_CONFLICT_POLICIES.map((p) => (
                <option key={p} value={p}>
                  {conflictPolicyLabel(p)}
                </option>
              ))}
            </select>
          </Field>
        </div>

        {error ? (
          <p role="alert" className="text-sm text-danger">
            {error}
          </p>
        ) : null}

        <div className="flex items-center justify-end gap-3">
          {onCancel ? (
            <button
              type="button"
              data-testid="pm-form-cancel"
              onClick={onCancel}
              className="inline-flex h-9 items-center rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Cancel")}
            </button>
          ) : null}
          <button
            type="submit"
            data-testid="pm-connect"
            disabled={!canConnect}
            className="inline-flex h-9 items-center gap-2 rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
          >
            {create.isPending ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
            ) : (
              <Plug className="h-4 w-4" aria-hidden />
            )}
            {t("Connect")}
          </button>
        </div>
      </form>
    </Card>
  );
}

function SegmentedProvider({
  value,
  onChange,
}: {
  value: PmProvider;
  onChange: (p: PmProvider) => void;
}) {
  return (
    <div
      role="radiogroup"
      aria-label={t("Provider")}
      className="inline-flex items-center gap-1 self-start rounded-md border border-border bg-muted/40 p-0.5"
    >
      {/* `generic` needs a mapping that only the API takes. */}
      {PM_PROVIDERS.filter((p) => p !== "generic").map((p) => {
        const active = p === value;
        return (
          <button
            key={p}
            type="button"
            role="radio"
            aria-checked={active}
            data-testid={`pm-provider-${p}`}
            onClick={() => onChange(p)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded px-3 py-1 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              active
                ? "bg-background text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {providerLabel(p)}
          </button>
        );
      })}
    </div>
  );
}

function SegmentedAuth({
  value,
  onChange,
}: {
  value: "oauth" | "api_token";
  onChange: (a: "oauth" | "api_token") => void;
}) {
  const options: { value: "oauth" | "api_token"; label: string }[] = [
    { value: "api_token", label: t("API token") },
    { value: "oauth", label: t("OAuth") },
  ];
  return (
    <div
      role="radiogroup"
      aria-label={t("Authentication")}
      className="inline-flex items-center gap-1 self-start rounded-md border border-border bg-muted/40 p-0.5"
    >
      {options.map((o) => {
        const active = o.value === value;
        return (
          <button
            key={o.value}
            type="button"
            role="radio"
            aria-checked={active}
            data-testid={`pm-auth-${o.value}`}
            onClick={() => onChange(o.value)}
            className={cn(
              "inline-flex items-center rounded px-3 py-1 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              active
                ? "bg-background text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {o.label}
          </button>
        );
      })}
    </div>
  );
}

// --- Shared primitives ----------------------------------------------------- //

function Toggle({
  checked,
  disabled,
  onChange,
  label,
  testid,
}: {
  checked: boolean;
  disabled?: boolean;
  onChange: (next: boolean) => void;
  label: string;
  testid?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      data-testid={testid}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn(
        "inline-flex h-9 items-center gap-2 rounded-md border px-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50",
        checked
          ? "border-success/40 bg-success/10 text-success"
          : "border-border text-muted-foreground hover:bg-accent hover:text-accent-foreground",
      )}
    >
      <span
        className={cn(
          "h-2 w-2 rounded-full",
          checked ? "bg-success" : "bg-muted-foreground",
        )}
        aria-hidden
      />
      {label}
    </button>
  );
}

function StatusBadge({
  tone,
  label,
  testid,
}: {
  tone: Tone;
  label: string;
  testid?: string;
}) {
  return (
    <span
      data-testid={testid}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium",
        TONE_BADGE[tone],
      )}
    >
      <span className={cn("h-1.5 w-1.5 rounded-full", TONE_DOT[tone])} aria-hidden />
      {label}
    </span>
  );
}

function Meta({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone?: Tone;
}) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </dt>
      <dd
        className={cn(
          "text-sm text-foreground",
          tone === "danger" && "text-danger",
          tone === "muted" && "text-muted-foreground",
        )}
      >
        {value}
      </dd>
    </div>
  );
}

function Card({
  icon,
  title,
  description,
  children,
}: {
  icon: ReactNode;
  title: string;
  description: string;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-4 rounded-xl border border-border bg-card p-5">
      <div className="flex items-start gap-3">
        <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-md border border-border bg-muted/60 text-primary">
          {icon}
        </span>
        <div>
          <h2 className="font-display text-base font-semibold tracking-tight">
            {title}
          </h2>
          <p className="text-sm text-muted-foreground">{description}</p>
        </div>
      </div>
      {children}
    </section>
  );
}

function Field({
  label,
  required,
  hint,
  children,
}: {
  label: string;
  required?: boolean;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <label className="flex flex-col gap-1.5">
      <span className="flex items-baseline justify-between gap-2">
        <span className="text-sm font-medium text-foreground">
          {label}
          {required ? (
            <span className="ml-0.5 text-danger" aria-hidden>
              *
            </span>
          ) : null}
        </span>
        {hint ? (
          <span className="text-[11px] text-muted-foreground">{hint}</span>
        ) : null}
      </span>
      {children}
    </label>
  );
}

// --- Top-level + inline states --------------------------------------------- //

function EmptyState({ onConnect }: { onConnect: () => void }) {
  return (
    <div
      data-testid="pm-empty"
      className="flex flex-col items-center justify-center gap-4 rounded-xl border border-dashed border-border px-6 py-20 text-center"
    >
      <span className="flex h-12 w-12 items-center justify-center rounded-xl border border-border bg-muted/60 text-primary">
        <Cable className="h-6 w-6" aria-hidden />
      </span>
      <div className="flex flex-col gap-1">
        <p className="font-display text-lg font-semibold tracking-tight">
          {t("No PM tools connected")}
        </p>
        <p className="max-w-md text-sm text-muted-foreground">
          {t("Connect a tool to bring its issues onto your SCF board. The tool keeps owning them.")}
        </p>
      </div>
      <button
        type="button"
        data-testid="pm-empty-connect"
        onClick={onConnect}
        className="inline-flex h-9 items-center gap-2 rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <Plus className="h-4 w-4" aria-hidden />
        {t("Connect a PM tool")}
      </button>
    </div>
  );
}

function ScreenSkeleton() {
  return (
    <div
      data-testid="pm-skeleton"
      aria-busy="true"
      className="mx-auto flex w-full max-w-6xl flex-col gap-6"
    >
      <div className="h-12 w-72 animate-pulse rounded-lg bg-muted" />
      <div className="grid gap-6 lg:grid-cols-[18rem_minmax(0,1fr)]">
        <div className="flex flex-col gap-2">
          <div className="h-14 animate-pulse rounded-lg border border-border bg-card" />
          <div className="h-14 animate-pulse rounded-lg border border-border bg-card" />
          <div className="h-14 animate-pulse rounded-lg border border-border bg-card" />
        </div>
        <div className="flex flex-col gap-6">
          <div className="h-40 animate-pulse rounded-xl border border-border bg-card" />
          <div className="h-56 animate-pulse rounded-xl border border-border bg-card" />
        </div>
      </div>
    </div>
  );
}

function ScreenError({ onRetry }: { onRetry: () => void }) {
  return (
    <div
      data-testid="pm-error"
      role="status"
      className="mx-auto flex w-full max-w-6xl flex-col items-center justify-center gap-3 rounded-xl border border-dashed border-border px-6 py-16 text-center"
    >
      <ShieldAlert className="h-8 w-8 text-muted-foreground" aria-hidden />
      <div className="flex flex-col gap-1">
        <p className="text-sm font-medium text-foreground">
          {t("PM integrations unavailable")}
        </p>
        <p className="max-w-sm text-xs text-muted-foreground">
          {t("The integrations service is unreachable. Your connections are safe — try again in a moment.")}
        </p>
      </div>
      <button
        type="button"
        onClick={onRetry}
        className="inline-flex h-9 items-center rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {t("Retry")}
      </button>
    </div>
  );
}

function DetailSkeleton() {
  return (
    <div
      data-testid="pm-detail-skeleton"
      aria-busy="true"
      className="flex flex-col gap-6"
    >
      <div className="h-40 animate-pulse rounded-xl border border-border bg-card" />
      <div className="h-56 animate-pulse rounded-xl border border-border bg-card" />
    </div>
  );
}

function DetailError({ onRetry }: { onRetry: () => void }) {
  return (
    <div
      data-testid="pm-detail-error"
      role="status"
      className="flex flex-col items-center justify-center gap-3 rounded-xl border border-dashed border-border px-6 py-16 text-center"
    >
      <ShieldAlert className="h-7 w-7 text-muted-foreground" aria-hidden />
      <p className="text-sm font-medium text-foreground">
        {t("Couldn't load this connection")}
      </p>
      <button
        type="button"
        onClick={onRetry}
        className="inline-flex h-9 items-center rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {t("Retry")}
      </button>
    </div>
  );
}
