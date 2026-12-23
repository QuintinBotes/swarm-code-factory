"use client";

/**
 * Databases (`/settings/databases`, #786): an admin connects a PostgreSQL
 * database and ticks what may be read; everyone sees what that is and asks
 * about it in chat. The API refuses the writes of anyone else regardless.
 */

import { useQuery } from "@tanstack/react-query";
import { Database } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import {
  EditDialog,
  EntryForm,
  SelectField,
  TextField,
  type FormProps,
} from "@/components/world/world-form";
import { errorDetail } from "@/components/world/world-format";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { DatabaseTable, WorldDatabaseIn, WorldDatabaseOut } from "@/lib/api/types";

import { rich, t } from "@/lib/i18n";


import { TableMeanings } from "./table-meanings";

const HEADING = "databases-heading";
/** Tables listed at once; the filter finds the rest. */
const SHOWN = 100;

export function DatabasesView({ client = apiClient }: { client?: ScfApiClient }) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const databases = useQuery({
    // Under "world", so that every change to it is read again.
    queryKey: ["world", "databases"],
    queryFn: () => client.listWorldDatabases(),
  });
  const items = databases.data?.items;
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1
            id={HEADING}
            tabIndex={-1}
            className="font-display text-xl font-semibold tracking-tight text-foreground focus:outline-none"
          >
            {t("Databases")}
          </h1>
          <p className="text-sm text-muted-foreground">
            {rich(
              "Your own PostgreSQL databases. Every member can ask about the tables and columns chosen here, in {link}. SCF only reads.",
              {
                link: <Link href="/chat" className="text-foreground underline underline-offset-4">
              {t("Chat")}
            </Link>,
              },
            )}
          </p>
        </div>
        {isAdmin ? (
          <EditDialog button={t("Connect a database")} client={client}>
            {(form) => <ConnectForm {...form} />}
          </EditDialog>
        ) : null}
      </div>
      {databases.isLoading ? (
        <Loading label={t("Loading databases…")}>
          <Skeleton className="h-24 w-full" />
        </Loading>
      ) : databases.isError ? (
        <ErrorState
          title={t("Databases didn't load")}
          description={errorDetail(databases.error)}
          onRetry={() => void databases.refetch()}
        />
      ) : items?.length === 0 ? (
        <EmptyState
          icon={<Database aria-hidden />}
          title={t("No database is connected")}
          description={
            isAdmin ? t("Connect one with a login that can only read.") : t("An admin can connect one.")
          }
        />
      ) : (
        <ul className="flex flex-col gap-4">
          {items?.map((item) => (
            <DatabaseCard key={item.id} item={item} isAdmin={isAdmin} client={client} />
          ))}
        </ul>
      )}
    </div>
  );
}

function DatabaseCard({
  item,
  isAdmin,
  client,
}: {
  item: WorldDatabaseOut;
  isAdmin: boolean;
  client: ScfApiClient;
}) {
  return (
    <li className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 break-words">
          <h2 className="font-semibold text-foreground">{item.name}</h2>
          {isAdmin ? (
            <p className="text-muted-foreground">
              {item.database}{" "}{item.tls === "disable" ? rich(
                "on {host}:{port}, as {username}, without encryption · at most {row_limit} rows",
                {
                  host: item.host,
                  port: item.port,
                  username: item.username,
                  row_limit: item.row_limit,
                },
              ) : rich(
                "on {host}:{port}, as {username} · at most {row_limit} rows",
                {
                  host: item.host,
                  port: item.port,
                  username: item.username,
                  row_limit: item.row_limit,
                },
              )}
            </p>
          ) : null}
        </div>
        {isAdmin ? (
          <div className="flex flex-wrap gap-2">
            <EditDialog
              button={t("Choose what may be read")}
              ariaLabel={t("Choose what may be read in {name}", { name: item.name })}
              client={client}
            >
              {(form) => <TablesForm {...form} item={item} client={client} />}
            </EditDialog>
            <EditDialog button={t("Change")} ariaLabel={t("Change {name}", { name: item.name })} client={client}>
              {(form) => <ChangeForm {...form} item={item} />}
            </EditDialog>
            <EditDialog
              button={t("Remove")}
              ariaLabel={t("Remove {name}", { name: item.name })}
              client={client}
              focusAfter={HEADING}
            >
              {({ onSubmit, ...form }) => (
                <EntryForm
                  {...form}
                  title={t("Remove {name}", { name: item.name })}
                  description={t("SCF forgets the connection and its password. The database itself doesn't change. Rows that saved chats show stay in those chats.")}
                  submitLabel={t("Remove")}
                  onSubmit={() => onSubmit((api) => api.removeWorldDatabase(item.id))}
                >
                  {null}
                </EntryForm>
              )}
            </EditDialog>
          </div>
        ) : null}
      </div>
      {item.tables.length === 0 ? (
        <p className="text-muted-foreground">{t("Nothing in it may be read yet.")}</p>
      ) : (
        <TableMeanings item={item} client={client} />
      )}
    </li>
  );
}

// --- Where it is ----------------------------------------------------------- //

type Place = Omit<WorldDatabaseIn, "port" | "name"> & { port: string };

function PlaceFields({
  place,
  onChange,
}: {
  place: Place;
  onChange: (place: Place) => void;
}) {
  const set = (part: Partial<Place>) => onChange({ ...place, ...part });
  return (
    <>
      <TextField
        label={t("Host")}
        required
        maxLength={255}
        value={place.host}
        onChange={(host) => set({ host })}
      />
      <TextField
        label={t("Port")}
        type="number"
        min={1}
        max={65535}
        required
        value={place.port}
        onChange={(port) => set({ port })}
      />
      <TextField
        label={t("Database")}
        required
        maxLength={255}
        value={place.database}
        onChange={(database) => set({ database })}
      />
      <TextField
        label={t("User")}
        required
        maxLength={255}
        autoComplete="off"
        value={place.username}
        onChange={(username) => set({ username })}
      />
      <TextField
        label={t("Password")}
        type="password"
        required
        maxLength={1000}
        autoComplete="new-password"
        value={place.password}
        onChange={(password) => set({ password })}
      />
      <SelectField
        label={t("Encryption")}
        value={place.tls}
        options={[
          ["verify-full", t("On, and the certificate is checked")],
          ["disable", t("Off, only for a host the operator listed")],
        ]}
        onChange={(tls) => set({ tls: tls as Place["tls"] })}
      />
    </>
  );
}

function ConnectForm({ onSubmit, ...form }: FormProps) {
  const [name, setName] = useState("");
  const [place, setPlace] = useState<Place>({
    host: "",
    port: "5432",
    database: "",
    username: "",
    password: "",
    tls: "verify-full",
  });
  return (
    <EntryForm
      {...form}
      title={t("Connect a database")}
      description={t("Use a login that can only read. SCF refuses a superuser.")}
      submitLabel={t("Connect")}
      onSubmit={() =>
        onSubmit((client) =>
          client.connectWorldDatabase({ ...place, name, port: Number(place.port) }),
        )
      }
    >
      <TextField label={t("Name")} required maxLength={80} value={name} onChange={setName} />
      <PlaceFields place={place} onChange={setPlace} />
      <details className="text-sm text-muted-foreground">
        <summary className="cursor-pointer">{t("Make such a login")}</summary>
        <pre className="mt-2 overflow-x-auto rounded-md bg-muted p-3 text-xs text-foreground">
          {`CREATE ROLE scf_reader LOGIN PASSWORD '…';
GRANT CONNECT ON DATABASE your_database TO scf_reader;
GRANT USAGE ON SCHEMA public TO scf_reader;
GRANT SELECT ON public.your_table TO scf_reader;`}
        </pre>
      </details>
    </EntryForm>
  );
}

function ChangeForm({ item, onSubmit, ...form }: FormProps & { item: WorldDatabaseOut }) {
  const [name, setName] = useState(item.name);
  const [rows, setRows] = useState(String(item.row_limit));
  const [place, setPlace] = useState<Place | null>(null);
  return (
    <EntryForm
      {...form}
      title={t("Change {name}", { name: item.name })}
      description={t("Another host, port or database starts with nothing that may be read.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((client) =>
          client.updateWorldDatabase(item.id, {
            name,
            row_limit: Number(rows),
            ...(place ? moved(place, item) : {}),
          }),
        )
      }
    >
      <TextField label={t("Name")} required maxLength={80} value={name} onChange={setName} />
      <TextField
        label={t("Rows a question gives at most")}
        type="number"
        min={1}
        max={1000}
        required
        value={rows}
        onChange={setRows}
      />
      <label className="flex items-center gap-2 text-sm text-foreground">
        <input
          type="checkbox"
          checked={place !== null}
          onChange={(event) =>
            setPlace(
              event.target.checked
                ? {
                    host: item.host ?? "",
                    port: String(item.port ?? 5432),
                    database: item.database ?? "",
                    username: item.username ?? "",
                    password: "",
                    tls: item.tls ?? "verify-full",
                  }
                : null,
            )
          }
        />
        {t("Change the connection or its password")}
      </label>
      {place ? <PlaceFields place={place} onChange={setPlace} /> : null}
    </EntryForm>
  );
}

/** Only what is different, so that a new password alone keeps what may be read. */
function moved(place: Place, item: WorldDatabaseOut) {
  const { password, ...where } = { ...place, port: Number(place.port) };
  return {
    password,
    ...Object.fromEntries(
      Object.entries(where).filter(([key, value]) => item[key as keyof typeof where] !== value),
    ),
  };
}

// --- What may be read ------------------------------------------------------ //

type Ticks = Record<string, string[]>;

function TablesForm({
  item,
  client,
  onSubmit,
  ...form
}: FormProps & { item: WorldDatabaseOut; client: ScfApiClient }) {
  const catalogue = useQuery({
    queryKey: ["world", "databases", item.id, "catalogue"],
    queryFn: () => client.getWorldDatabaseCatalogue(item.id),
    retry: false,
    gcTime: 0,
  });
  const [filter, setFilter] = useState("");
  const [ticks, setTicks] = useState<Ticks>(() =>
    Object.fromEntries(
      item.tables.map((table) => [table.table, table.columns.map((column) => column.name)]),
    ),
  );
  const all = catalogue.data?.tables ?? [];
  const found = all.filter((table) =>
    table.table.toLowerCase().includes(filter.trim().toLowerCase()),
  );
  // One that is gone can't be read, so it isn't sent back.
  const there = new Map(all.map((table) => [table.table, table.columns.map((c) => c.name)]));
  const chosen = Object.entries(ticks)
    .map(([table, columns]) => ({
      table,
      columns: columns.filter((column) => there.get(table)?.includes(column)),
    }))
    .filter(({ columns }) => columns.length > 0);
  return (
    <EntryForm
      {...form}
      error={catalogue.isError ? errorDetail(catalogue.error) : form.error}
      isPending={form.isPending || !catalogue.data}
      title={t("What may be read in {name}", { name: item.name })}
      description={t("Every member can read what you tick here. For a join, tick the columns at both its ends.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((api) => api.updateWorldDatabase(item.id, { tables: chosen }))
      }
    >
      {catalogue.isLoading ? <p className="text-sm">{t("Reading the list of tables…")}</p> : null}
      {catalogue.data ? (
        <>
          <TextField label={t("Find a table")} value={filter} onChange={setFilter} />
          {catalogue.data.cut ? (
            <p className="text-sm text-foreground">
              {t("There are more tables than can be listed. Give the login fewer.")}
            </p>
          ) : null}
          <ul className="flex flex-col gap-2">
            {found.slice(0, SHOWN).map((table) => (
              <TableTicks
                key={table.table}
                table={table}
                ticked={ticks[table.table] ?? []}
                onChange={(columns) => setTicks({ ...ticks, [table.table]: columns })}
              />
            ))}
          </ul>
          <p className="text-sm text-muted-foreground" role="status">
            {found.length > SHOWN ? t(
                "The first {shown} of {count} tables. {count2} may be read.",
                { shown: SHOWN, count: found.length, count2: chosen.length },
              ) : t("{count} tables. {count2} may be read.", { count: found.length, count2: chosen.length })}
          </p>
        </>
      ) : null}
    </EntryForm>
  );
}

function TableTicks({
  table,
  ticked,
  onChange,
}: {
  table: DatabaseTable;
  ticked: string[];
  onChange: (columns: string[]) => void;
}) {
  return (
    <li className="rounded-md border border-border px-3 py-2 text-sm">
      <details>
        <summary className="cursor-pointer break-words text-foreground">
          {table.table}{" "}
          <span className="text-muted-foreground">
            {t("{count} of {count2} columns", { count: ticked.length, count2: table.columns.length })}
          </span>
        </summary>
        <fieldset className="mt-2 flex flex-col gap-1">
          <legend className="sr-only">{t("Columns of {table}", { table: table.table })}</legend>
          {table.view ? (
            <p className="text-foreground">
              {t("This is a view. It runs whatever its owner put in it.")}
            </p>
          ) : null}
          <label className="flex items-center gap-2 font-medium text-foreground">
            <input
              type="checkbox"
              checked={ticked.length === table.columns.length}
              onChange={(event) =>
                onChange(event.target.checked ? table.columns.map((c) => c.name) : [])
              }
            />
            {t("All columns")}
          </label>
          {table.columns.map((column) => (
            <label key={column.name} className="flex items-center gap-2 text-foreground">
              <input
                type="checkbox"
                checked={ticked.includes(column.name)}
                onChange={(event) =>
                  onChange(
                    event.target.checked
                      ? [...ticked, column.name]
                      : ticked.filter((name) => name !== column.name),
                  )
                }
              />
              {column.name} <span className="text-muted-foreground">{column.type}</span>
            </label>
          ))}
        </fieldset>
      </details>
    </li>
  );
}
