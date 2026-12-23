"use client";

/**
 * Putting a thing right: its name and kind, the thing it is the same as, and
 * each of its facts. Only for people with write access.
 */

import { useState, type ReactNode } from "react";

import type { ScfApiClient } from "@/lib/api/client";
import type {
  EntityOut,
  FactOut,
  WorldRelationOut,
  WorldStatementIn,
  WorldWithdrawReason,
} from "@/lib/api/types";
import {
  useWorldEntities,
  useWorldEntityProfile,
  useWorldVocabulary,
} from "@/lib/api/world";

import { t } from "@/lib/i18n";



import {
  EditDialog,
  EntryForm,
  SelectField,
  TextField,
  type FormProps,
} from "./world-form";
import {
  errorDetail,
  factPhrase,
  formatValidBound,
  shortId,
} from "./world-format";

/** The heading of a thing's page, which takes the focus when a button goes. */
export const THING_HEADING = "world-thing";

const withdrawReasons = (): [WorldWithdrawReason, string][] => [
  ["not_true", t("It isn't true")],
  ["not_in_source", t("The document doesn't say it")],
  ["repeated", t("It says the same as another fact")],
  ["other", t("Something else")],
];

export function EntityEdits({
  entity,
  client,
}: {
  entity: EntityOut;
  client: ScfApiClient;
}) {
  return (
    <div className="flex gap-2">
      <EditDialog button={t("Rename or change kind")} client={client}>
        {(form) => <ThingForm {...form} entity={entity} client={client} />}
      </EditDialog>
      <EditDialog button={t("Merge")} client={client} focusAfter={THING_HEADING}>
        {(form) => <MergeForm {...form} entity={entity} client={client} />}
      </EditDialog>
    </div>
  );
}

function ThingForm({
  entity,
  client,
  onSubmit,
  ...form
}: FormProps & { entity: EntityOut; client: ScfApiClient }) {
  const [label, setLabel] = useState(entity.label);
  const [kind, setKind] = useState(entity.type_key ?? "");
  const kinds = useWorldVocabulary(client).data?.classes ?? [];
  return (
    <EntryForm
      {...form}
      title={t("Change {label}", { label: entity.label })}
      description={t("Its old name will still find it.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((api) =>
          api.changeWorldEntity(entity.id, {
            label,
            ...(kind ? { type_key: kind } : {}),
          }),
        )
      }
    >
      <TextField
        label={t("Name")}
        value={label}
        onChange={setLabel}
        required
        maxLength={512}
      />
      <SelectField
        label={t("Kind||of a thing")}
        value={kind}
        options={[
          ...(entity.type_key ? [] : [["", t("not known")] as [string, string]]),
          ...kinds.map(({ key, label: name }): [string, string] => [key, name]),
        ]}
        onChange={setKind}
      />
    </EntryForm>
  );
}

function MergeForm({
  entity,
  client,
  onSubmit,
  ...form
}: FormProps & { entity: EntityOut; client: ScfApiClient }) {
  const [search, setSearch] = useState("");
  const [otherId, setOtherId] = useState("");
  const [stayId, setStayId] = useState(entity.id);
  const [reason, setReason] = useState("");
  const found = useWorldEntities(
    { q: search.trim() || undefined, limit: 20 },
    client,
  ).data?.items.filter(({ id }) => id !== entity.id);
  const other = found?.find(({ id }) => id === otherId);
  const [stays, goes] =
    other && stayId === other.id ? [other, entity] : [entity, other];
  const name = ({ label, type_key }: EntityOut) =>
    type_key ? `${label} (${type_key})` : label;

  return (
    <EntryForm
      {...form}
      title={t("Merge {label}", { label: entity.label })}
      description={t("Choose another thing that is the same one. You can undo it on the Merges tab.")}
      submitLabel={t("Merge")}
      onSubmit={() => {
        if (goes) {
          onSubmit((api) =>
            api.mergeWorldEntities({
              survivor_id: stays.id,
              merged_id: goes.id,
              reason,
            }),
          );
        }
      }}
    >
      <TextField
        label={t("Find the other thing")}
        value={search}
        onChange={(next) => {
          setSearch(next);
          setOtherId("");
        }}
      />
      <SelectField
        label={t("The other thing")}
        required
        value={otherId}
        options={[
          ["", found?.length === 0 ? t("nothing found") : t("choose one")],
          ...(found ?? []).map((one): [string, string] => [one.id, name(one)]),
        ]}
        onChange={setOtherId}
      />
      {other && goes ? (
        <>
          <SelectField
            label={t("Which one stays")}
            value={stays.id}
            options={[
              [entity.id, name(entity)],
              [other.id, name(other)],
            ]}
            onChange={setStayId}
          />
          <MergePreview stays={stays} goes={goes} client={client} />
          <TextField
            label={t("Why they are the same")}
            value={reason}
            onChange={setReason}
            required
          />
        </>
      ) : null}
    </EntryForm>
  );
}

/** What merging would change. */
function MergePreview({
  stays,
  goes,
  client,
}: {
  stays: EntityOut;
  goes: EntityOut;
  client: ScfApiClient;
}) {
  const profile = useWorldEntityProfile(goes.id, undefined, client);
  if (profile.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {errorDetail(profile.error)}
      </p>
    );
  }
  if (!profile.data) {
    return <p className="text-sm text-muted-foreground">{t("Loading…")}</p>;
  }
  const { names, facts, object_of: objectOf, neighbours } = profile.data;
  const called = (id: string) => neighbours[id]?.label ?? shortId(id);
  const moving = [
    ...facts
      .filter((fact) => fact.predicate_key !== "known_as")
      .map((fact) => ({
        id: fact.id,
        text: `${stays.label} ${factPhrase(fact)} ${fact.object_id ? called(fact.object_id) : fact.value}`,
      })),
    ...objectOf.map((fact) => ({
      id: fact.id,
      text: `${called(fact.subject_id)} ${factPhrase(fact)} ${stays.label}`,
    })),
  ];
  const alsoCalled = [...new Set([goes.label, ...names])].filter(
    (one) => one !== stays.label,
  );
  return (
    <div
      role="status"
      className="flex flex-col gap-2 rounded-lg border border-border px-4 py-3 text-sm text-foreground"
    >
      <p>
        {t(
          "{label} becomes part of {label2}, which keeps its name and kind.",
          { label: goes.label, label2: stays.label },
        )}
        {alsoCalled.length > 0
          ? t(" It's also found as {alsoCalled}.", { alsoCalled: alsoCalled.join(", ") })
          : null}
      </p>
      {moving.length > 0 ? (
        <>
          <p>{t("These facts move:")}</p>
          <ul className="list-disc pl-5">
            {moving.map(({ id, text }) => (
              <li key={id}>{text}</li>
            ))}
          </ul>
        </>
      ) : (
        <p>{t("No facts move.")}</p>
      )}
    </div>
  );
}

export function FactEdits({
  fact,
  object,
  client,
}: {
  fact: FactOut;
  /** The thing or value the fact gives. */
  object: string;
  client: ScfApiClient;
}) {
  const text = `${factPhrase(fact)} ${object}`;
  return (
    <div className="flex gap-2">
      <EditDialog
        button={t("Correct")}
        ariaLabel={t("Correct {text}", { text })}
        client={client}
        focusAfter={THING_HEADING}
      >
        {(form) => (
          <CorrectForm {...form} fact={fact} object={object} client={client} />
        )}
      </EditDialog>
      <EditDialog
        button={t("Withdraw")}
        ariaLabel={t("Withdraw {text}", { text })}
        client={client}
        focusAfter={THING_HEADING}
      >
        {(form) => <WithdrawForm {...form} fact={fact} text={text} />}
      </EditDialog>
    </div>
  );
}

/** The dates of a fact as a person would type them. */
function typedBounds(fact: FactOut): { from: string; to: string } {
  // An end that names a period ("2024") is stored as the moment after it. One that
  // SCF worked out from the next fact is left for it to work out again.
  const end =
    fact.valid_to && fact.end_after_period
      ? new Date(Date.parse(fact.valid_to) - 1).toISOString()
      : fact.valid_to;
  return {
    from: formatValidBound(fact.valid_from, fact.valid_from_precision) ?? "",
    to:
      (!fact.end_derived && formatValidBound(end, fact.valid_to_precision)) ||
      "",
  };
}

/** The fields that say a fact differently, and what they say. */
export function useCorrection(
  fact: FactOut,
  object: string,
  client: ScfApiClient,
): [fields: ReactNode, statement: WorldStatementIn] {
  const relation = useWorldVocabulary(client).data?.relations.find(
    (entry) => entry.key === fact.predicate_key,
  );
  const dates = typedBounds(fact);
  const [phrase, setPhrase] = useState(fact.phrase);
  const [value, setValue] = useState(object);
  const [from, setFrom] = useState(dates.from);
  const [to, setTo] = useState(dates.to);
  const says =
    fact.object_id === null
      ? { value }
      : value === object
        ? { object_id: fact.object_id }
        : { object: value };
  const fields = (
    <>
      {fact.predicate_key === null ? (
        <TextField
          label={t("Relation")}
          value={phrase}
          onChange={setPhrase}
          required
          maxLength={512}
        />
      ) : null}
      <ValueField
        relation={fact.object_id === null ? relation : undefined}
        value={value}
        onChange={setValue}
      />
      <TextField
        label={t("From (year, year-month or year-month-day)")}
        value={from}
        onChange={setFrom}
      />
      <TextField
        label={t("Until (the last year, month or day)")}
        value={to}
        onChange={setTo}
      />
    </>
  );
  return [
    fields,
    {
      subject_id: fact.subject_id,
      phrase,
      predicate_key: fact.predicate_key,
      layer: fact.layer,
      mood: fact.mood,
      qualifiers: fact.qualifiers,
      valid_from: from || null,
      valid_to: to || null,
      ...says,
    },
  ];
}

function CorrectForm({
  fact,
  object,
  client,
  onSubmit,
  ...form
}: FormProps & { fact: FactOut; object: string; client: ScfApiClient }) {
  const [fields, statement] = useCorrection(fact, object, client);
  return (
    <EntryForm
      {...form}
      title={t("Correct a fact")}
      description={t("What it says now stays in the thing's changes.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((api) => api.correctWorldFact(fact.id, statement))
      }
    >
      {fields}
    </EntryForm>
  );
}

/** The control for what a relation's values are. */
export function ValueField({
  relation,
  value,
  onChange,
}: {
  relation: WorldRelationOut | undefined;
  value: string;
  onChange: (value: string) => void;
}) {
  const type = relation?.value_type ?? "text";
  if (relation && (type === "boolean" || type === "choice")) {
    const choices = type === "boolean" ? ["yes", "no"] : relation.value_choices;
    return (
      <SelectField
        label={t("Value")}
        required
        value={value}
        options={choices.map((choice): [string, string] => [choice, choice])}
        onChange={onChange}
      />
    );
  }
  const hint = {
    text: null,
    number: t("a number"),
    amount: relation?.value_unit
      ? t("an amount in {value_unit}, or with its unit", { value_unit: relation.value_unit })
      : t("an amount with its unit"),
    date: "year, year-month or year-month-day",
  }[type as "text" | "number" | "amount" | "date"];
  return (
    <TextField
      label={hint ? t("Value ({hint})", { hint }) : t("Value")}
      value={value}
      onChange={onChange}
      required
    />
  );
}

function WithdrawForm({
  fact,
  text,
  onSubmit,
  ...form
}: FormProps & { fact: FactOut; text: string }) {
  const [reason, setReason] = useState<string>("");
  return (
    <EntryForm
      {...form}
      title={t("Withdraw a fact")}
      description={t("SCF won't use \"{text}\" any more. It stays in the thing's changes.", { text })}
      submitLabel={t("Withdraw")}
      onSubmit={() =>
        onSubmit((api) =>
          api.withdrawWorldFact(fact.id, {
            reason: reason as WorldWithdrawReason,
          }),
        )
      }
    >
      <SelectField
        label={t("Why")}
        required
        value={reason}
        options={[["", t("choose one")], ...withdrawReasons()]}
        onChange={setReason}
      />
    </EntryForm>
  );
}
