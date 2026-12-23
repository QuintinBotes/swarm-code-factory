"use client";

/** Shared drives and cloud storage as knowledge sources (#780), and changing the key of one. */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";

import { errorDetail } from "@/components/world/world-format";
import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { DriveKind, KnowledgeSourceSummary } from "@/lib/api/types";

import { t } from "@/lib/i18n";

import { EveryoneCanRead } from "./board-source";
import { FIELD, RefreshOptions, SOURCES_KEY } from "./web-source";

interface DriveField {
  name: string;
  label: string;
  /** Part of the key, so never shown again; a user name is shown while it is typed. */
  key?: "name" | "secret" | "file";
  hint?: string;
  optional?: boolean;
}

const DRIVES: Record<DriveKind, { label: string; hint: string; fields: DriveField[] }> = {
  webdav: {
    get label() { return t("Nextcloud or another WebDAV server"); },
    get hint() { return t("One folder and the folders in it."); },
    fields: [
      { name: "url", get label() { return t("Address of the folder"); }, get hint() { return t("https://"); } },
      { name: "user", get label() { return t("User name"); }, key: "name" },
      { name: "password", get label() { return t("App password"); }, key: "secret" },
    ],
  },
  s3: {
    get label() { return t("Amazon S3 or another S3 service"); },
    get hint() {
      return t("One bucket, or what begins with a prefix in it. Use a key that can only read it.");
    },
    fields: [
      { name: "url", get label() { return t("Address of the service"); }, get hint() { return t("https://s3.eu-west-1.amazonaws.com"); } },
      { name: "region", get label() { return t("Region"); }, get hint() { return t("eu-west-1"); }, optional: true },
      { name: "bucket", get label() { return t("Bucket"); } },
      { name: "prefix", get label() { return t("Prefix"); }, get hint() { return t("docs/"); }, optional: true },
      { name: "access_key", get label() { return t("Access key"); }, key: "name" },
      { name: "secret_key", get label() { return t("Secret key"); }, key: "secret" },
    ],
  },
  notion: {
    get label() { return t("Notion"); },
    get hint() {
      return t("The pages that were shared with an internal integration of yours.");
    },
    fields: [{ name: "token", get label() { return t("Integration secret"); }, key: "secret" }],
  },
  gdrive: {
    get label() { return t("Google Drive"); },
    get hint() {
      return t("One folder that was shared with a service account, and the folders in it.");
    },
    fields: [
      { name: "folder", get label() { return t("Id of the folder"); }, get hint() { return t("What follows /folders/ in its address"); } },
      { name: "key", get label() { return t("Key file of the service account (JSON)"); }, key: "file" },
    ],
  },
};
const KINDS = Object.keys(DRIVES) as DriveKind[];

function Fields({
  id,
  fields,
  values,
  onChange,
}: {
  id: string;
  fields: DriveField[];
  values: Record<string, string>;
  onChange: (name: string, value: string) => void;
}) {
  return fields.map(({ name, label, key, hint, optional }) => (
    <div key={name} className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
      <label htmlFor={`${id}-${name}`} className="text-sm font-medium text-foreground">
        {label}
        {optional ? <span className="font-normal text-muted-foreground">{" "}{t("(optional)")}</span> : null}
      </label>
      {key === "file" ? (
        <input
          id={`${id}-${name}`}
          type="file"
          accept=".json,application/json"
          required={!values[name]}
          onChange={async (event) => {
            const file = event.target.files?.[0];
            onChange(name, file ? await file.text() : "");
          }}
          className={FIELD}
        />
      ) : (
        <input
          id={`${id}-${name}`}
          type={key === "secret" ? "password" : "text"}
          autoComplete={key ? "new-password" : "off"}
          value={values[name] ?? ""}
          onChange={(event) => onChange(name, event.target.value)}
          placeholder={hint}
          required={!optional}
          className={FIELD}
        />
      )}
    </div>
  ));
}

/** What was typed, without the optional fields that were left empty. */
function filled(fields: DriveField[], values: Record<string, string>): Record<string, string> {
  return Object.fromEntries(
    fields
      .map(({ name, key }) => [name, key ? values[name] : values[name]?.trim()])
      .filter(([, value]) => value),
  );
}

/** Admin only. */
export function DriveSourceForm({ client }: { client: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const queryClient = useQueryClient();
  const [kind, setKind] = useState<DriveKind | "">("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [refresh, setRefresh] = useState("1440");
  const [agreed, setAgreed] = useState(false);
  const fields = kind ? DRIVES[kind].fields : [];
  const drive = () => ({ connector: kind as DriveKind, ...filled(fields, values) });
  const check = useMutation({ mutationFn: () => client.checkDrive(drive()) });
  const create = useMutation({
    mutationFn: () =>
      client.createDriveKnowledgeSource(drive(), refresh ? Number(refresh) : null),
    onSuccess: () => {
      setKind("");
      setValues({});
      setAgreed(false);
      check.reset();
      return queryClient.invalidateQueries({ queryKey: SOURCES_KEY });
    },
  });
  if (!isAdmin) return null;
  const complete = fields.every(({ name, optional }) => optional || values[name]?.trim());
  const failed = create.error ?? check.error;

  return (
    <form
      aria-labelledby="knowledge-drive-source"
      onSubmit={(event) => {
        event.preventDefault();
        if (kind && agreed) create.mutate();
      }}
      className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex w-full flex-col gap-1">
        <h3 id="knowledge-drive-source" className="text-sm font-medium text-foreground">
          {t("Add a shared drive or cloud storage")}
        </h3>
        <p className="text-xs text-muted-foreground">
          {t(
            "{hint} SCF only reads.",
            {
              hint: kind ? DRIVES[kind].hint : t("The documents in a folder, a bucket or a Notion workspace."),
            },
          )}
        </p>
      </div>
      <div className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
        <label htmlFor="knowledge-drive-kind" className="text-sm font-medium text-foreground">
          {t("Service")}
        </label>
        <select
          id="knowledge-drive-kind"
          value={kind}
          onChange={(event) => {
            setKind(event.target.value as DriveKind | "");
            // What was typed for one service is never sent to another.
            setValues({});
            check.reset();
            create.reset();
          }}
          required
          className={FIELD}
        >
          <option value="">{t("Choose a service")}</option>
          {KINDS.map((value) => (
            <option key={value} value={value}>
              {DRIVES[value].label}
            </option>
          ))}
        </select>
      </div>
      {kind ? (
        <>
          <Fields
            key={kind}
            id="knowledge-drive"
            fields={fields}
            values={values}
            onChange={(name, value) => {
              setValues((before) => ({ ...before, [name]: value }));
              check.reset();
            }}
          />
          <div className="flex flex-col gap-1">
            <label
              htmlFor="knowledge-drive-refresh"
              className="text-sm font-medium text-foreground"
            >
              {t("Read the drive again")}
            </label>
            <select
              id="knowledge-drive-refresh"
              value={refresh}
              onChange={(event) => setRefresh(event.target.value)}
              className={FIELD}
            >
              <RefreshOptions current={null} />
            </select>
          </div>
          <EveryoneCanRead agreed={agreed} onChange={setAgreed} />
          <Button
            type="button"
            variant="outline"
            disabled={!complete || check.isPending}
            aria-busy={check.isPending}
            onClick={() => check.mutate()}
          >
            {check.isPending ? t("Checking…") : t("Check")}
          </Button>
          <Button
            type="submit"
            disabled={!complete || !agreed || create.isPending}
            aria-busy={create.isPending}
          >
            {create.isPending ? t("Adding…") : t("Add drive")}
          </Button>
        </>
      ) : null}
      <div aria-live="polite" className="w-full text-xs">
        {failed ? (
          <span role="alert" className="text-danger">
            {errorDetail(failed)}
          </span>
        ) : check.data ? (
          <div className="text-muted-foreground">
            {check.data.names.length === 0 ? (
              t("SCF can get in, and found no document it can read.")
            ) : (
              <>
                {t("SCF can get in. The first documents:")}
                <ul className="list-disc pl-5">
                  {check.data.names.map((name, index) => (
                    <li key={index} className="break-all">
                      {name}
                    </li>
                  ))}
                </ul>
              </>
            )}
          </div>
        ) : create.data ? (
          <span className="text-muted-foreground">
            {t("Added {name}. Its row shows how the first sync goes.", { name: create.data.name })}
          </span>
        ) : null}
      </div>
    </form>
  );
}

/** In the row of a drive, for an admin: another key, such as after the old one was withdrawn. */
export function DriveKey({
  source,
  client,
}: {
  source: KnowledgeSourceSummary;
  client: ScfApiClient;
}) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [open, setOpen] = useState(false);
  const change = useMutation({
    mutationFn: (key: Record<string, string>) => client.changeDriveKey(source.id, key),
    onSuccess: () => {
      setValues({});
      setOpen(false);
    },
  });
  if (!source.drive) return null;
  const fields = DRIVES[source.drive].fields.filter(({ key }) => key);

  const save = (event: FormEvent) => {
    event.preventDefault();
    change.mutate(filled(fields, values));
  };
  return (
    <div className="mt-1 whitespace-normal text-xs">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        aria-expanded={open}
        aria-label={t("Change the key of {name}", { name: source.name })}
        onClick={() => {
          setOpen(!open);
          setValues({});
          change.reset();
        }}
      >
        {t("Change key")}
      </Button>
      {open ? (
        <form
          aria-label={t("New key of {name}", { name: source.name })}
          onSubmit={save}
          className="mt-1 flex min-w-56 flex-col gap-2"
        >
          <Fields
            id={`drive-key-${source.id}`}
            fields={fields}
            values={values}
            onChange={(name, value) => setValues((before) => ({ ...before, [name]: value }))}
          />
          <Button type="submit" size="sm" disabled={change.isPending}>
            {change.isPending ? t("Saving…") : t("Save key")}
          </Button>
        </form>
      ) : null}
      <div aria-live="polite">
        {change.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(change.error)}
          </span>
        ) : change.isSuccess ? (
          <span className="text-muted-foreground">{t("Saved. The next sync uses it.")}</span>
        ) : null}
      </div>
    </div>
  );
}
