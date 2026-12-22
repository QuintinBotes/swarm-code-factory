"use client";

/**
 * The Vocabulary tab: the kinds of things and the relations the world model
 * knows, what is wrong with them, and a map of them. Someone with write
 * access adds, changes and removes entries in a dialog; a refusal from the
 * API (a loop, or an entry in use) is shown there with the API's own
 * `detail`.
 */

import { useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent } from "@/components/ui/dialog";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type {
  WorldClassIn,
  WorldClassOut,
  WorldRelationIn,
  WorldRelationOut,
} from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldEdit,
  useWorldVocabulary,
  type WorldEdit,
} from "@/lib/api/world";

import { VocabularyImports } from "./vocabulary-import";
import { VocabularyMap } from "./vocabulary-map";
import {
  CheckField,
  EntryForm,
  FIELD,
  SelectField,
  TextField,
  type FormProps,
} from "./world-form";
import { errorDetail } from "./world-format";

/** The relation every workspace has. It can't be changed or removed. */
/** What SCF uses itself, so it stays as it is. */
const SYSTEM = ["known_as", "label"];
/** A relation's other end when that is a plain value, not a thing. */
const VALUE = "value";

const RELATION_KINDS: [WorldRelationIn["kind"], string][] = [
  ["state", "a state, with a start and an end"],
  ["event", "an event, at one time"],
  ["eternal", "always true"],
];

const VALUE_TYPES: [WorldRelationIn["value_type"], string][] = [
  ["text", "text"],
  ["number", "a number"],
  ["amount", "an amount with a unit"],
  ["date", "a date"],
  ["boolean", "yes or no"],
  ["choice", "one of a list"],
];

/** What values a relation takes that says nothing of them. */
const ANY_TEXT = {
  value_type: "text",
  value_unit: null,
  value_choices: [],
} satisfies Partial<WorldRelationIn>;

const RELATION_RULES = [
  ["functional", "One value at a time"],
  ["inverse_functional", "One thing at a time per value"],
  ["transitive", "Carries on: A to B and B to C gives A to C"],
  ["symmetric", "Works both ways"],
  ["asymmetric", "Never both ways"],
  ["irreflexive", "Never to itself"],
] as const;

type Editing =
  | { entry: "class"; action: "save" | "remove"; item: WorldClassOut | null }
  | {
      entry: "relation";
      action: "save" | "remove";
      item: WorldRelationOut | null;
    };

export interface VocabularyPanelProps {
  client?: ScfApiClient;
}

export function VocabularyPanel({ client = apiClient }: VocabularyPanelProps) {
  const vocabulary = useWorldVocabulary(client);
  const canEdit = useCanEditWorld(client);
  const change = useWorldEdit(client);

  const [editing, setEditing] = useState<Editing | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const opener = useRef<HTMLElement | null>(null);

  if (vocabulary.isLoading) {
    return (
      <Loading label="Loading vocabulary…">
        <div className="flex flex-col gap-2">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      </Loading>
    );
  }
  if (!vocabulary.data) {
    return (
      <ErrorState
        title="Vocabulary didn't load"
        description={errorDetail(vocabulary.error)}
        onRetry={() => void vocabulary.refetch()}
      />
    );
  }

  const { classes, relations, problems } = vocabulary.data;
  const classLabels = new Map(classes.map((kind) => [kind.key, kind.label]));
  const relationLabels = new Map(relations.map((rel) => [rel.key, rel.label]));
  const kindName = (key: string) => classLabels.get(key) ?? key;
  const endName = (key: string | null) =>
    key === null ? "anything" : key === VALUE ? "a value" : kindName(key);
  const relationName = (key: string) => relationLabels.get(key) ?? key;

  const open = (target: HTMLElement, next: Editing) => {
    opener.current = target;
    change.reset();
    setEditing(next);
  };
  const submit = (action: WorldEdit) =>
    change.mutate(action, {
      onSuccess: () => {
        if (editing?.action === "remove") {
          opener.current = null; // It goes with its entry.
        }
        setEditing(null);
      },
    });
  const controls = (entry: Editing) =>
    canEdit && entry.item ? (
      <div className="flex gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={`Change ${entry.item.label}`}
          onClick={(event) => open(event.currentTarget, entry)}
        >
          Change
        </Button>
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={`Remove ${entry.item.label}`}
          onClick={(event) =>
            open(event.currentTarget, { ...entry, action: "remove" })
          }
        >
          Remove
        </Button>
      </div>
    ) : null;

  const error = change.isError ? errorDetail(change.error) : null;
  const form = { error, isPending: change.isPending, onSubmit: submit };

  return (
    <div className="flex flex-col gap-8">
      <section aria-label="Check" className="flex flex-col gap-2">
        <h2
          ref={heading}
          tabIndex={-1}
          className="text-sm font-semibold text-foreground focus:outline-none"
        >
          Check
        </h2>
        {problems.length === 0 ? (
          <p className="text-sm text-muted-foreground">Nothing is wrong.</p>
        ) : (
          <ul className="flex flex-col gap-1 text-sm">
            {problems.map((item, index) => (
              <li key={index} className="text-foreground">
                <span className="font-medium">
                  {item.entry === "class"
                    ? kindName(item.key)
                    : relationName(item.key)}
                </span>{" "}
                <span className="text-muted-foreground">
                  ({item.entry === "class" ? "kind" : "relation"},{" "}
                  {item.problem})
                </span>
                : {item.detail}
              </li>
            ))}
          </ul>
        )}
      </section>

      <VocabularyImports client={client} canEdit={canEdit} />

      <EntryList
        title="Kinds of things"
        empty="No kinds yet."
        onAdd={
          canEdit
            ? (target) =>
                open(target, { entry: "class", action: "save", item: null })
            : undefined
        }
        addLabel="Add a kind"
      >
        {classes.map((item) => (
          <EntryRow
            key={item.key}
            entryKey={item.key}
            label={item.label}
            controls={controls({ entry: "class", action: "save", item })}
            notes={[
              item.parent_keys.length > 0 &&
                `a kind of ${item.parent_keys.map(kindName).join(" and ")}`,
              item.disjoint_with.length > 0 &&
                `never also ${item.disjoint_with.map(kindName).join(" or ")}`,
            ]}
          />
        ))}
      </EntryList>

      <EntryList
        title="Relations"
        empty="No relations yet."
        onAdd={
          canEdit
            ? (target) =>
                open(target, { entry: "relation", action: "save", item: null })
            : undefined
        }
        addLabel="Add a relation"
      >
        {relations.map((item) => (
          <EntryRow
            key={item.key}
            entryKey={item.key}
            label={item.label}
            controls={
              SYSTEM.includes(item.key)
                ? null
                : controls({ entry: "relation", action: "save", item })
            }
            notes={[
              `from ${endName(item.domain_class)} to ${endName(item.range_class)}`,
              RELATION_KINDS.find(([kind]) => kind === item.kind)?.[1],
              ...RELATION_RULES.map(([rule, name]) => item[rule] && name),
              item.inverse_of && `the inverse of ${relationName(item.inverse_of)}`,
              item.sub_property_of &&
                `implies ${relationName(item.sub_property_of)}`,
            ]}
          />
        ))}
      </EntryList>

      <section aria-label="Map" className="flex flex-col gap-2">
        <h2 className="text-sm font-semibold text-foreground">Map</h2>
        <VocabularyMap classes={classes} relations={relations} />
      </section>

      {editing ? (
        <Dialog open onOpenChange={() => setEditing(null)}>
          <DialogContent
            className="max-h-[90vh] overflow-y-auto"
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              (opener.current ?? heading.current)?.focus();
            }}
          >
            {editing.action === "remove" && editing.item ? (
              <RemoveForm
                {...form}
                editing={editing}
                replacements={
                  editing.entry === "class"
                    ? classes.filter((kind) => kind.key !== editing.item?.key)
                    : relations.filter(
                        (rel) =>
                          rel.key !== editing.item?.key &&
                          !SYSTEM.includes(rel.key) &&
                          rel.kind === editing.item?.kind,
                      )
                }
              />
            ) : editing.entry === "class" ? (
              <ClassForm {...form} item={editing.item} classes={classes} />
            ) : (
              <RelationForm
                {...form}
                item={editing.item}
                classes={classes}
                relations={relations}
              />
            )}
          </DialogContent>
        </Dialog>
      ) : null}
    </div>
  );
}

// --- The lists ----------------------------------------------------------- //

function EntryList({
  title,
  empty,
  addLabel,
  onAdd,
  children,
}: {
  title: string;
  empty: string;
  addLabel: string;
  /** Absent for someone who may not edit. */
  onAdd?: (target: HTMLElement) => void;
  children: ReactNode[];
}) {
  return (
    <section aria-label={title} className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-semibold text-foreground">{title}</h2>
        {onAdd ? (
          <Button
            type="button"
            size="sm"
            onClick={(event) => onAdd(event.currentTarget)}
          >
            {addLabel}
          </Button>
        ) : null}
      </div>
      {children.length === 0 ? (
        <p className="text-sm text-muted-foreground">{empty}</p>
      ) : (
        <ul className="flex flex-col gap-2">{children}</ul>
      )}
    </section>
  );
}

function EntryRow({
  entryKey,
  label,
  notes,
  controls,
}: {
  entryKey: string;
  label: string;
  notes: (string | false | null | undefined)[];
  controls: ReactNode;
}) {
  return (
    <li className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-4 py-3">
      <div className="min-w-0 text-sm">
        <p className="font-medium text-foreground">
          {label}{" "}
          <span className="font-normal text-muted-foreground">{entryKey}</span>
        </p>
        <p className="text-muted-foreground">
          {notes.filter(Boolean).join(" · ")}
        </p>
      </div>
      {controls}
    </li>
  );
}

// --- The forms ----------------------------------------------------------- //

function KeyField(props: { value: string; onChange: (value: string) => void }) {
  return (
    <TextField
      {...props}
      label="Key"
      required
      pattern="[a-z0-9_]{1,40}"
      title="Up to 40 small letters, digits and underscores"
    />
  );
}

function KindsField({
  legend,
  chosen,
  classes,
  onChange,
}: {
  legend: string;
  chosen: string[];
  classes: WorldClassOut[];
  onChange: (chosen: string[]) => void;
}) {
  const labels = new Map(classes.map((kind) => [kind.key, kind.label]));
  const keys = [...new Set([...labels.keys(), ...chosen])];
  if (keys.length === 0) {
    return null;
  }
  return (
    <fieldset className="flex flex-col gap-1">
      <legend className="mb-1 text-sm font-medium text-foreground">
        {legend}
      </legend>
      {keys.map((key) => (
        <CheckField
          key={key}
          label={labels.get(key) ?? key}
          checked={chosen.includes(key)}
          onChange={(checked) =>
            onChange(
              checked ? [...chosen, key] : chosen.filter((other) => other !== key),
            )
          }
        />
      ))}
    </fieldset>
  );
}

function ClassForm({
  item,
  classes,
  onSubmit,
  ...rest
}: FormProps & { item: WorldClassOut | null; classes: WorldClassOut[] }) {
  const [draft, setDraft] = useState<WorldClassIn>({
    key: item?.key ?? "",
    label: item?.label ?? "",
    parent_keys: item?.parent_keys ?? [],
    disjoint_with: item?.disjoint_with ?? [],
    iri: item?.iri ?? null,
  });
  const set = (part: Partial<WorldClassIn>) => setDraft({ ...draft, ...part });
  const others = classes.filter((kind) => kind.key !== item?.key);
  return (
    <EntryForm
      {...rest}
      title={item ? `Change ${item.label}` : "Add a kind"}
      description="A kind of thing, such as a person or a team."
      submitLabel="Save"
      onSubmit={() => {
        const { key, ...body } = draft;
        onSubmit((client) =>
          item
            ? client.updateWorldClass(key, body)
            : client.createWorldClass(draft),
        );
      }}
    >
      {item ? null : (
        <KeyField value={draft.key} onChange={(key) => set({ key })} />
      )}
      <TextField
        label="Name"
        required
        maxLength={255}
        value={draft.label}
        onChange={(label) => set({ label })}
      />
      <KindsField
        legend="It is a kind of"
        chosen={draft.parent_keys}
        classes={others}
        onChange={(parent_keys) => set({ parent_keys })}
      />
      <KindsField
        legend="It is never also"
        chosen={draft.disjoint_with}
        classes={others}
        onChange={(disjoint_with) => set({ disjoint_with })}
      />
      <TextField
        label="IRI (optional)"
        maxLength={512}
        value={draft.iri ?? ""}
        onChange={(iri) => set({ iri: iri || null })}
      />
    </EntryForm>
  );
}

function RelationForm({
  item,
  classes,
  relations,
  onSubmit,
  ...rest
}: FormProps & {
  item: WorldRelationOut | null;
  classes: WorldClassOut[];
  relations: WorldRelationOut[];
}) {
  const [draft, setDraft] = useState<WorldRelationIn>({
    key: item?.key ?? "",
    label: item?.label ?? "",
    kind: item?.kind ?? "state",
    domain_class: item?.domain_class ?? null,
    range_class: item?.range_class ?? null,
    functional: item?.functional ?? false,
    inverse_functional: item?.inverse_functional ?? false,
    transitive: item?.transitive ?? false,
    symmetric: item?.symmetric ?? false,
    asymmetric: item?.asymmetric ?? false,
    irreflexive: item?.irreflexive ?? false,
    value_type: item?.value_type ?? "text",
    value_unit: item?.value_unit ?? null,
    value_choices: item?.value_choices ?? [],
    inverse_of: item?.inverse_of ?? null,
    sub_property_of: item?.sub_property_of ?? null,
    iri: item?.iri ?? null,
  });
  const set = (part: Partial<WorldRelationIn>) =>
    setDraft({ ...draft, ...part });
  const kinds = classes.map((kind): [string, string] => [kind.key, kind.label]);
  const others = relations
    .filter((rel) => rel.key !== item?.key)
    .map((rel): [string, string] => [rel.key, rel.label]);
  return (
    <EntryForm
      {...rest}
      title={item ? `Change ${item.label}` : "Add a relation"}
      description="What one thing can be to another, such as works for."
      submitLabel="Save"
      onSubmit={() => {
        const { key, ...body } = {
          ...draft,
          value_choices: draft.value_choices.filter((line) => line.trim()),
        };
        onSubmit((client) =>
          item
            ? client.updateWorldRelation(key, body)
            : client.createWorldRelation({ key, ...body }),
        );
      }}
    >
      {item ? null : (
        <KeyField value={draft.key} onChange={(key) => set({ key })} />
      )}
      <TextField
        label="Name"
        required
        maxLength={255}
        value={draft.label}
        onChange={(label) => set({ label })}
      />
      <SelectField
        label="It is"
        value={draft.kind}
        options={RELATION_KINDS}
        onChange={(kind) => set({ kind: kind as WorldRelationIn["kind"] })}
      />
      <SelectField
        label="From"
        value={draft.domain_class}
        options={[["", "anything"], ...kinds]}
        onChange={(key) => set({ domain_class: key || null })}
      />
      <SelectField
        label="To"
        value={draft.range_class}
        options={[["", "anything"], [VALUE, "a value"], ...kinds]}
        onChange={(key) =>
          set({
            range_class: key || null,
            // Only a relation to a value says what its values are.
            ...(key && key !== VALUE ? ANY_TEXT : {}),
          })
        }
      />
      {draft.range_class === null || draft.range_class === VALUE ? (
        <SelectField
          label="Its values are"
          value={draft.value_type}
          options={VALUE_TYPES}
          onChange={(type) =>
            set({
              ...ANY_TEXT,
              value_type: type as WorldRelationIn["value_type"],
            })
          }
        />
      ) : null}
      {draft.value_type === "amount" ? (
        <TextField
          label="Unit, such as kg or EUR (optional)"
          maxLength={40}
          value={draft.value_unit ?? ""}
          onChange={(unit) => set({ value_unit: unit || null })}
        />
      ) : null}
      {draft.value_type === "choice" ? (
        <label className="flex flex-col gap-1 text-sm font-medium text-foreground">
          Choices, one on each line
          <textarea
            required
            rows={4}
            value={draft.value_choices.join("\n")}
            onChange={(event) =>
              set({ value_choices: event.target.value.split("\n") })
            }
            className={FIELD}
          />
        </label>
      ) : null}
      <fieldset className="flex flex-col gap-1">
        <legend className="mb-1 text-sm font-medium text-foreground">
          Rules
        </legend>
        {RELATION_RULES.map(([rule, name]) => (
          <CheckField
            key={rule}
            label={name}
            checked={draft[rule]}
            onChange={(checked) => set({ [rule]: checked })}
          />
        ))}
      </fieldset>
      <SelectField
        label="The inverse of"
        value={draft.inverse_of}
        options={[["", "none"], ...others]}
        onChange={(key) => set({ inverse_of: key || null })}
      />
      <SelectField
        label="Implies"
        value={draft.sub_property_of}
        options={[["", "none"], ...others]}
        onChange={(key) => set({ sub_property_of: key || null })}
      />
      <TextField
        label="IRI (optional)"
        maxLength={512}
        value={draft.iri ?? ""}
        onChange={(iri) => set({ iri: iri || null })}
      />
    </EntryForm>
  );
}

function RemoveForm({
  editing,
  replacements,
  onSubmit,
  ...rest
}: FormProps & {
  editing: Editing;
  replacements: { key: string; label: string }[];
}) {
  const [replacement, setReplacement] = useState("");
  const key = editing.item?.key ?? "";
  return (
    <EntryForm
      {...rest}
      title={`Remove ${editing.item?.label}`}
      description="One in use is removed only when another takes its place."
      submitLabel="Remove"
      onSubmit={() =>
        onSubmit((client) =>
          editing.entry === "class"
            ? client.deleteWorldClass(key, replacement || undefined)
            : client.deleteWorldRelation(key, replacement || undefined),
        )
      }
    >
      <SelectField
        label="Put in its place"
        value={replacement}
        options={[
          ["", "nothing"],
          ...replacements.map((item): [string, string] => [item.key, item.label]),
        ]}
        onChange={setReplacement}
      />
    </EntryForm>
  );
}
