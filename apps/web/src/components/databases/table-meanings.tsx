"use client";

/**
 * The tables that may be read, and what each means in the vocabulary (#786):
 * a kind of thing, the column with its name, and columns that give relations.
 * SCF suggests from names alone; a person decides.
 */

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  EditDialog,
  EntryForm,
  SelectField,
  TextField,
  type FormProps,
} from "@/components/world/world-form";
import { errorDetail } from "@/components/world/world-format";
import type { ScfApiClient } from "@/lib/api/client";
import type {
  DatabaseTable,
  DatabaseTableLinkOut,
  DatabaseTableLinkSuggestion,
  WorldDatabaseOut,
} from "@/lib/api/types";
import { useCanEditWorld, useWorldEdit, useWorldVocabulary } from "@/lib/api/world";
import { t } from "@/lib/i18n";

type Names = Record<"kinds" | "relations", Map<string, string>>;

export function TableMeanings({
  item,
  client,
}: {
  item: WorldDatabaseOut;
  client: ScfApiClient;
}) {
  const canEdit = useCanEditWorld(client);
  const vocabulary = useWorldVocabulary(client).data;
  const links = useQuery({
    queryKey: ["world", "databases", item.id, "links"],
    queryFn: () => client.listWorldDatabaseLinks(item.id),
  });
  const names: Names = {
    kinds: new Map(vocabulary?.classes.map((kind) => [kind.key, kind.label])),
    relations: new Map(vocabulary?.relations.map((one) => [one.key, one.label])),
  };
  const listId = `tables-${item.id}`;
  return (
    <>
      {links.isError ? (
        <p role="alert" className="text-destructive">
          {t("What the tables mean didn't load: {error}", { error: errorDetail(links.error) })}
        </p>
      ) : null}
      <ul
        id={listId}
        tabIndex={-1}
        aria-label={t("Tables of {name}", { name: item.name })}
        className="flex flex-col gap-3 focus:outline-none"
      >
        {item.tables.map((table) => {
          const link = links.data?.items.find((one) => one.table === table.table);
          return (
            <li key={table.table} className="flex flex-col gap-2 break-words">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <p>
                    <span className="font-medium text-foreground">{table.table}</span>{" "}
                    <span className="text-muted-foreground">
                      {table.columns.map((column) => column.name).join(", ")}
                    </span>
                  </p>
                  {link ? <p className="text-foreground">{meaning(link, names)}</p> : null}
                </div>
                {canEdit && links.data && names.kinds.size > 0 ? (
                  <div className="flex flex-wrap gap-2">
                    <EditDialog
                      button={link ? t("Change meaning") : t("Say what it means")}
                      ariaLabel={link ? t("Change what {table} means", { table: table.table }) : t("Say what {table} means", { table: table.table })}
                      client={client}
                    >
                      {(form) => (
                        <MeaningForm
                          {...form}
                          databaseId={item.id}
                          table={table}
                          link={link}
                          names={names}
                        />
                      )}
                    </EditDialog>
                    {link ? (
                      <EditDialog
                        button={t("Unlink")}
                        ariaLabel={t("Unlink {table}", { table: table.table })}
                        client={client}
                        focusAfter={listId}
                      >
                        {({ onSubmit, ...form }) => (
                          <EntryForm
                            {...form}
                            title={t("Unlink {table}", { table: table.table })}
                            description={t("Its rows no longer show beside the facts. SCF won't suggest the link again.")}
                            submitLabel={t("Unlink")}
                            onSubmit={() =>
                              onSubmit((api) => api.unlinkWorldDatabaseTable(item.id, link.id))
                            }
                          >
                            {null}
                          </EntryForm>
                        )}
                      </EditDialog>
                    ) : null}
                  </div>
                ) : null}
              </div>
              {links.data?.suggestions
                .filter((one) => one.table === table.table)
                .map((one) => (
                  <Suggestion
                    key={one.proposal_id}
                    item={one}
                    names={names}
                    canEdit={canEdit}
                    listId={listId}
                    client={client}
                  />
                ))}
            </li>
          );
        })}
      </ul>
    </>
  );
}

function meaning(link: DatabaseTableLinkOut, names: Names): string {
  const kind = names.kinds.get(link.type_key) ?? link.type_key;
  const columns = Object.entries(link.columns).map(
    ([column, key]) => t("{column} is “{key}”", { column, key: names.relations.get(key) ?? key }),
  );
  return t(
    "Kind: {kind}, by the name in {value}",
    { kind, value: [link.key_column, ...columns].join("; ") },
  );
}

function Suggestion({
  item,
  names,
  canEdit,
  listId,
  client,
}: {
  item: DatabaseTableLinkSuggestion;
  names: Names;
  canEdit: boolean;
  /** Takes the focus once the suggestion is gone. */
  listId: string;
  client: ScfApiClient;
}) {
  const accept = useWorldEdit(client);
  const what = item.column ? `${item.table}.${item.column}` : item.table;
  const target =
    names[item.column ? "relations" : "kinds"].get(item.target_key) ?? item.target_key;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border px-3 py-2">
      <p className="min-w-0 text-foreground">
        {item.column
          ? t("Suggested: {column} is “{target}”.", { column: item.column, target })
          : t(
            "Suggested: each row is one {target}, by the name in {key_column}.",
            { target, key_column: String(item.key_column) },
          )}{" "}
        <span className="text-muted-foreground">{item.why}</span>
      </p>
      {canEdit ? (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            aria-label={t("Accept the suggestion for {what}", { what })}
            disabled={accept.isPending}
            onClick={() =>
              accept.mutate(
                (api) => api.decideWorldProposal(item.proposal_id, { accept: true }),
                { onSuccess: () => document.getElementById(listId)?.focus() },
              )
            }
          >
            {t("Accept")}
          </Button>
          <EditDialog
            button={t("Reject")}
            ariaLabel={t("Reject the suggestion for {what}", { what })}
            client={client}
            focusAfter={listId}
          >
            {(form) => <RejectForm {...form} what={what} proposalId={item.proposal_id} />}
          </EditDialog>
        </div>
      ) : null}
      {accept.isError ? (
        <p role="alert" className="w-full text-destructive">
          {errorDetail(accept.error)}
        </p>
      ) : null}
    </div>
  );
}

function RejectForm({
  what,
  proposalId,
  onSubmit,
  ...form
}: FormProps & { what: string; proposalId: string }) {
  const [reason, setReason] = useState("");
  return (
    <EntryForm
      {...form}
      title={t("Reject the suggestion for {what}", { what })}
      description={t("SCF won't suggest it again. You can still link it yourself.")}
      submitLabel={t("Reject")}
      onSubmit={() =>
        onSubmit((api) => api.decideWorldProposal(proposalId, { accept: false, reason }))
      }
    >
      <TextField label={t("Reason")} required value={reason} onChange={setReason} />
    </EntryForm>
  );
}

function MeaningForm({
  databaseId,
  table,
  link,
  names,
  onSubmit,
  ...form
}: FormProps & {
  databaseId: string;
  table: DatabaseTable;
  link?: DatabaseTableLinkOut;
  names: Names;
}) {
  const [kind, setKind] = useState(link?.type_key ?? "");
  const [key, setKey] = useState(link?.key_column ?? "");
  const [relations, setRelations] = useState<Record<string, string>>(link?.columns ?? {});
  const columns = table.columns.map((column) => column.name);
  return (
    <EntryForm
      {...form}
      title={t("What {table} means", { table: table.table })}
      description={t("In chat, a row shows beside the facts about the thing with the same name.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((api) =>
          api.linkWorldDatabaseTable(databaseId, {
            table: table.table,
            type_key: kind,
            key_column: key,
            // One that may no longer be read, or that is the name now, isn't sent back.
            columns: Object.fromEntries(
              Object.entries(relations).filter(
                ([column, relation]) => relation && column !== key && columns.includes(column),
              ),
            ),
          }),
        )
      }
    >
      <SelectField
        label={t("Each row is one")}
        required
        value={kind}
        options={[["", t("Choose a kind")], ...names.kinds]}
        onChange={setKind}
      />
      <SelectField
        label={t("Its name is in")}
        required
        value={key}
        options={[["", t("Choose a column")], ...columns.map((name): [string, string] => [name, name])]}
        onChange={setKey}
      />
      {columns
        .filter((name) => name !== key)
        .map((name) => (
          <SelectField
            key={name}
            label={t("{name} gives", { name })}
            value={relations[name] ?? ""}
            options={[["", t("Nothing")], ...names.relations]}
            onChange={(relation) => setRelations({ ...relations, [name]: relation })}
          />
        ))}
    </EntryForm>
  );
}
