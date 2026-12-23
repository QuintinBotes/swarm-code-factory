"use client";

/**
 * Workspace data (`/settings/workspace`, #1067): export everything the workspace
 * holds, set how long run details are kept, or delete the workspace. Admins only;
 * the API refuses anyone else.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Lock } from "lucide-react";
import { useState, type FormEvent, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import { ApiError, apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { WorkspaceRetention } from "@/lib/api/types";
import { downloadBlob } from "@/lib/download";

const RETENTION_KEY = ["workspace", "retention"] as const;

const FIELD =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export function WorkspaceDataView({ client = apiClient }: { client?: ScfApiClient }) {
  const me = useCurrentUser(client);
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
          Workspace data
        </h1>
        <p className="text-sm text-muted-foreground">
          Export what this workspace holds, set how long run details are kept, or delete the
          workspace.
        </p>
      </div>
      {me.isLoading ? (
        <Loading label="Loading your access…">
          <Skeleton className="h-12 w-full" />
        </Loading>
      ) : me.isError || !me.data ? (
        <ErrorState
          title="Your access didn't load"
          description={errorDetail(me.error)}
          onRetry={() => void me.refetch()}
        />
      ) : me.data.role !== "admin" ? (
        <EmptyState
          icon={<Lock aria-hidden />}
          title="An admin does this"
          description="Only an admin can export or delete this workspace, or set how long its run details are kept. Ask one of yours."
        />
      ) : (
        <>
          <ExportSection client={client} />
          <RetentionSection client={client} />
          <DeletionSection client={client} />
        </>
      )}
    </div>
  );
}

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section
      aria-labelledby={id}
      className="flex flex-col items-start gap-3 rounded-lg border border-border bg-card p-4 text-sm text-muted-foreground"
    >
      <h2 id={id} className="font-semibold text-foreground">
        {title}
      </h2>
      {children}
    </section>
  );
}

function Refusal({ children }: { children: ReactNode }) {
  return (
    <div
      role="alert"
      className="rounded-md border border-danger/40 bg-danger/10 px-3 py-2 text-foreground"
    >
      {children}
    </div>
  );
}

// --- Export ----------------------------------------------------------------- //

/** Whether the file has its last line: the API can fail after it began to answer. */
async function isComplete(file: Blob): Promise<boolean> {
  const tail = (await file.slice(-200).text()).trimEnd();
  try {
    return (JSON.parse(tail.slice(tail.lastIndexOf("\n") + 1)) as { end?: unknown }).end === true;
  } catch {
    return false;
  }
}

function ExportSection({ client }: { client: ScfApiClient }) {
  // shortcut: the browser holds the whole file before it is saved, so that a failed or
  // incomplete one is reported; make it a plain download link if exports outgrow that.
  const run = useMutation({
    mutationFn: async () => {
      const file = await client.exportWorkspace();
      if (!(await isComplete(file))) {
        throw new Error("The file arrived incomplete, so it wasn't saved. Try again.");
      }
      downloadBlob(file, "workspace-export.ndjson");
    },
  });
  return (
    <Section id="export-heading" title="Export">
      <p>
        Downloads one file with this workspace&apos;s records and spec files, one JSON object per
        line. It is for reading or moving data: SCF can&apos;t restore a workspace from it. The
        audit log records each export.
      </p>
      <p>
        Left out: chats with the world model and the questions people asked a connected database,
        stored secrets and keys, the search index, and repository checkouts.
      </p>
      <Button type="button" disabled={run.isPending} onClick={() => run.mutate()}>
        {run.isPending ? "Exporting…" : "Export workspace"}
      </Button>
      <p role="status">
        {run.isPending
          ? "Preparing the file. Keep this tab open; a large workspace takes a while."
          : run.isSuccess
            ? "Export finished: workspace-export.ndjson is in your downloads."
            : null}
      </p>
      {run.error ? <Refusal>The export failed. {errorDetail(run.error)}</Refusal> : null}
    </Section>
  );
}

// --- Retention -------------------------------------------------------------- //

/** Also the deletion's source of the workspace's name. */
const useRetention = (client: ScfApiClient) =>
  useQuery({ queryKey: RETENTION_KEY, queryFn: () => client.getRetention() });

function RetentionSection({ client }: { client: ScfApiClient }) {
  const setting = useRetention(client);
  return (
    <Section id="retention-heading" title="How long run details are kept">
      <p>
        Deletes the events, recordings and steps of a run this many days after it finished. The
        run, its decisions and its evidence always stay, but its steps are no longer shown and it
        can&apos;t be replayed.
      </p>
      <p>
        The worker deletes once a day, at 03:30 UTC. What it deletes can&apos;t be brought back.
      </p>
      {setting.isLoading ? (
        <Loading label="Loading the setting…" className="w-full">
          <Skeleton className="h-12 w-full" />
        </Loading>
      ) : !setting.data ? (
        <ErrorState
          title="The setting didn't load"
          description={errorDetail(setting.error)}
          onRetry={() => void setting.refetch()}
          className="w-full"
        />
      ) : (
        <RetentionForm setting={setting.data} client={client} />
      )}
    </Section>
  );
}

function RetentionForm({ setting, client }: { setting: WorkspaceRetention; client: ScfApiClient }) {
  const queryClient = useQueryClient();
  const [days, setDays] = useState(setting.run_log_days?.toString() ?? "");
  const save = useMutation({
    // Read again first: the API sets both values, and this page changes only one.
    mutationFn: async () =>
      client.putRetention({
        run_log_days: days === "" ? null : Number(days),
        index_days: (await client.getRetention()).index_days,
      }),
    onSuccess: (saved) => queryClient.setQueryData(RETENTION_KEY, { ...setting, ...saved }),
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate();
  };
  const kept = setting.run_log_days;
  return (
    <form
      aria-labelledby="retention-heading"
      onSubmit={submit}
      className="flex flex-col items-start gap-3"
    >
      <p className="text-foreground">
        {kept === null
          ? "Now: kept until you set a number of days."
          : `Now: deleted ${kept} ${kept === 1 ? "day" : "days"} after a run finished.`}
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-xs">
          Days to keep them
          <input
            type="number"
            min={1}
            max={3650}
            step={1}
            value={days}
            onChange={(e) => {
              setDays(e.target.value);
              save.reset();
            }}
            aria-describedby="retention-hint"
            className={`${FIELD} w-32`}
          />
        </label>
        <Button type="submit" variant="outline" disabled={save.isPending}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
      </div>
      <p id="retention-hint" className="text-xs">
        1 to 3650. Leave it empty to keep them.
      </p>
      {setting.index_days !== null ? (
        <p className="text-xs">
          The search content of a source that no longer syncs is also deleted, after{" "}
          {setting.index_days} days. That is set through the API, and saving here keeps it.
        </p>
      ) : null}
      <p role="status">
        {save.isSuccess ? "Saved." : null}
      </p>
      {save.error ? <Refusal>Not saved. {errorDetail(save.error)}</Refusal> : null}
    </form>
  );
}

// --- Deletion --------------------------------------------------------------- //

const UNFINISHED: Record<string, string> = {
  workflow_runs: "Workflow runs",
  agent_runs: "Agent runs",
  knowledge_syncs: "Knowledge syncs",
  deployments: "Deployments",
};

function DeletionRefusal({ error }: { error: unknown }) {
  const status = error instanceof ApiError ? error.status : null;
  if (status === 422) return <Refusal>That is not this workspace&apos;s exact name.</Refusal>;
  if (status === 503) {
    return (
      <Refusal>The worker can&apos;t be reached, so nothing was deleted. Try again later.</Refusal>
    );
  }
  const body = error instanceof ApiError ? (error.body as { detail?: unknown } | null) : null;
  const work = Object.entries(status === 409 ? (body?.detail ?? {}) : {}).filter(
    ([kind]) => kind in UNFINISHED,
  );
  return (
    <Refusal>
      <p>Nothing was deleted. {errorDetail(error)}</p>
      {work.length > 0 ? (
        <ul className="list-disc pl-5">
          {work.map(([kind, count]) => (
            <li key={kind}>
              {UNFINISHED[kind]}: {String(count)}
            </li>
          ))}
        </ul>
      ) : null}
    </Refusal>
  );
}

function DeletionSection({ client }: { client: ScfApiClient }) {
  const workspace = useRetention(client);
  const [name, setName] = useState("");
  const remove = useMutation({ mutationFn: () => client.deleteWorkspace(name) });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    remove.mutate();
  };
  return (
    <Section id="deletion-heading" title="Delete this workspace">
      <p>
        <strong className="text-foreground">This can&apos;t be undone.</strong> It deletes every
        record of this workspace, with its users, stored secrets, chats, spec files and search
        index. Export it first if you may need the data.
      </p>
      <p>
        The audit log stays. So does what is outside SCF, such as branches, pull requests and
        backups.
      </p>
      <p>
        It is refused while a run, a knowledge sync or a deployment is unfinished: pause the factory
        and cancel that work first.
      </p>
      {remove.isSuccess ? (
        // Focused, because the form that had the focus is gone.
        <p
          role="status"
          tabIndex={-1}
          ref={(node) => node?.focus()}
          className="text-foreground outline-none"
        >
          The deletion was requested, and the worker does it now. When it ends, nobody can sign in
          to this workspace any more. If it fails, the workspace stays and the audit log says why:
          then ask again.
        </p>
      ) : workspace.isLoading ? (
        <Loading label="Loading the workspace's name…" className="w-full">
          <Skeleton className="h-12 w-full" />
        </Loading>
      ) : !workspace.data ? (
        <ErrorState
          title="The workspace's name didn't load"
          description={errorDetail(workspace.error)}
          onRetry={() => void workspace.refetch()}
          className="w-full"
        />
      ) : (
        <form
          aria-labelledby="deletion-heading"
          onSubmit={submit}
          className="flex flex-col items-start gap-3"
        >
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1 text-xs">
              <span>
                Type{" "}
                <strong className="whitespace-pre-wrap text-foreground">
                  {workspace.data.workspace_name}
                </strong>{" "}
                to delete it
              </span>
              <input
                required
                autoComplete="off"
                value={name}
                onChange={(e) => {
                  setName(e.target.value);
                  remove.reset();
                }}
                aria-describedby="deletion-hint"
                className={`${FIELD} w-64`}
              />
            </label>
            {/* Not `destructive`: its white on red is too faint to read in the dark theme. */}
            <Button
              type="submit"
              variant="outline"
              className="border-danger"
              disabled={!name || remove.isPending}
            >
              {remove.isPending ? "Requesting…" : "Delete workspace"}
            </Button>
          </div>
          <p id="deletion-hint" className="text-xs">
            Exactly as written, capitals included.
          </p>
          {remove.error ? <DeletionRefusal error={remove.error} /> : null}
        </form>
      )}
    </Section>
  );
}
