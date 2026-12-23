"use client";

/**
 * The Rules tab: what people wrote that follows for things of a kind when
 * conditions hold. A rule can be switched on only once its author has seen
 * what it matches, as it is now.
 */

import { ListChecks } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type {
  WorldRelationOut,
  WorldRuleCondition,
  WorldRuleDefinition,
  WorldRuleMatchesOut,
  WorldRuleOut,
  WorldTimeQuery,
} from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldEntities,
  useWorldRuleMatches,
  useWorldRulePreview,
  useWorldRules,
  useWorldVocabulary,
  type WorldVocabulary,
} from "@/lib/api/world";

import { rich, t } from "@/lib/i18n";



import {
  CheckField,
  EditDialog,
  EntryForm,
  SelectField,
  TextField,
  type FormProps,
} from "./world-form";
import { errorDetail } from "./world-format";

const VALUE = "value";
const LABEL = "label";
const KNOWN_AS = "known_as";

const matches = (): [string, string][] => [
  ["all", t("all of these are so")],
  ["any", t("any of these is so")],
  ["none", t("none of these is so")],
];

const HAS_NONE = "is_null";
const HAS_ANY = "is_not_null";
const anyOps = (): [string, string][] => [
  [HAS_ANY, t("is known")],
  [HAS_NONE, t("is not known")],
  ["eq", t("is||compares a value")],
  ["ne", t("is not")],
];
const orderOps = (): [string, string][] => [
  ["gt", t("is more than")],
  ["gte", t("is at least")],
  ["lt", t("is less than")],
  ["lte", t("is at most")],
];
const textOps = (): [string, string][] => [
  ["contains", t("contains")],
  ["not_contains", t("doesn't contain")],
];

type Kind = WorldRelationOut["value_type"] | "thing";

const anyParts = (): [string, string][] => [
  ["", t("a value")],
  ["count", t("the number of values")],
  ["first", t("the first value")],
  ["last", t("the last value")],
];
const orderParts = (): [string, string][] => [
  ["min", t("the lowest value")],
  ["max", t("the highest value")],
];

const ORDERED: Kind[] = ["number", "amount", "date"];

function kindOf(relation: WorldRelationOut | undefined): Kind {
  const range = relation?.range_class ?? VALUE;
  return range === VALUE ? (relation?.value_type ?? "text") : "thing";
}

function partsOf(kind: Kind): [string, string][] {
  return [
    ...anyParts(),
    ...(ORDERED.includes(kind) ? orderParts() : []),
    ...(kind === "number" || kind === "amount"
      ? [["sum", t("the sum of the values")] as [string, string]]
      : []),
  ];
}

function opsOf(kind: Kind): [string, string][] {
  return [
    ...anyOps(),
    ...(ORDERED.includes(kind) ? orderOps() : []),
    ...(kind === "text" ? textOps() : []),
  ];
}

export function RulesPanel({
  client = apiClient,
  time,
}: {
  client?: ScfApiClient;
  /** The moments that matches are asked for. */
  time?: WorldTimeQuery;
}) {
  const rules = useWorldRules(client);
  const vocabulary = useWorldVocabulary(client);
  const canEdit = useCanEditWorld(client);
  const [shown, setShown] = useState<string | null>(null);

  if (rules.isLoading || vocabulary.isLoading) {
    return (
      <Loading label={t("Loading rules…")}>
        <Skeleton className="h-24 w-full" />
      </Loading>
    );
  }
  if (!rules.data || !vocabulary.data) {
    return (
      <ErrorState
        title={t("Rules didn't load")}
        description={errorDetail(rules.error ?? vocabulary.error)}
        onRetry={() => {
          void rules.refetch();
          void vocabulary.refetch();
        }}
      />
    );
  }
  const words = vocabulary.data;
  return (
    <section aria-labelledby="world-rules" className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3">
        <h2
          id="world-rules"
          tabIndex={-1}
          className="text-sm font-semibold text-foreground focus:outline-none"
        >
          {t("Rules")}
        </h2>
        {canEdit ? (
          <EditDialog button={t("Add a rule")} client={client}>
            {(form) => (
              <RuleForm
                {...form}
                rule={null}
                vocabulary={words}
                client={client}
              />
            )}
          </EditDialog>
        ) : null}
      </div>
      {rules.data.items.length === 0 ? (
        <EmptyState
          icon={<ListChecks aria-hidden />}
          title={t("No rules yet")}
          description={t("A rule gives a label or a fact to the things of a kind that meet its conditions, such as a supplier that has no contract.")}
        />
      ) : (
        <ul className="flex flex-col gap-2">
          {rules.data.items.map((rule) => (
            <li
              key={rule.key}
              className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0">
                  <p className="font-medium text-foreground">
                    {rule.name}{" "}
                    <span className="font-normal text-muted-foreground">
                      {rule.key}
                    </span>
                  </p>
                  <p className="text-muted-foreground">
                    {rule.enabled ? rich(
                      "On · gives “{label}”",
                      { label: rule.definition.then.label ?? rule.definition.then.value },
                    ) : rich(
                      "Off · gives “{label}”",
                      { label: rule.definition.then.label ?? rule.definition.then.value },
                    )}
                  </p>
                  {rule.problem ? (
                    <p className="text-destructive">
                      {t("It gave nothing new last time: {problem}", { problem: rule.problem })}
                    </p>
                  ) : null}
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    aria-expanded={shown === rule.key}
                    aria-label={t("Matches of {name}", { name: rule.name })}
                    onClick={() =>
                      setShown(shown === rule.key ? null : rule.key)
                    }
                  >
                    {t("Matches")}
                  </Button>
                  {canEdit ? (
                    <>
                      <EditDialog
                        button={t("Change")}
                        ariaLabel={t("Change {name}", { name: rule.name })}
                        client={client}
                      >
                        {(form) => (
                          <RuleForm
                            {...form}
                            rule={rule}
                            vocabulary={words}
                            client={client}
                          />
                        )}
                      </EditDialog>
                      <EditDialog
                        button={t("Remove")}
                        ariaLabel={t("Remove {name}", { name: rule.name })}
                        client={client}
                        focusAfter="world-rules"
                      >
                        {({ onSubmit, ...form }) => (
                          <EntryForm
                            {...form}
                            title={t("Remove {name}", { name: rule.name })}
                            description={t("What it gave goes too, within a few minutes.")}
                            submitLabel={t("Remove")}
                            onSubmit={() =>
                              onSubmit((api) => api.deleteWorldRule(rule.key))
                            }
                          >
                            {null}
                          </EntryForm>
                        )}
                      </EditDialog>
                    </>
                  ) : null}
                </div>
              </div>
              {shown === rule.key ? (
                <SavedMatches ruleKey={rule.key} time={time} client={client} />
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function SavedMatches({
  ruleKey,
  time,
  client,
}: {
  ruleKey: string;
  time?: WorldTimeQuery;
  client: ScfApiClient;
}) {
  const matches = useWorldRuleMatches(ruleKey, time, client);
  if (matches.isError) {
    return (
      <p role="alert" className="text-destructive">
        {errorDetail(matches.error)}
      </p>
    );
  }
  return matches.data ? (
    <Matches found={matches.data} />
  ) : (
    <Loading label={t("Loading matches…")}>
      <Skeleton className="h-8 w-full" />
    </Loading>
  );
}

function Matches({ found }: { found: WorldRuleMatchesOut }) {
  const { items, total, unclear, problem } = found;
  return (
    <div className="flex flex-col gap-2 text-sm">
      <p role="status" className="text-foreground">
        {problem
          ? t("No matches: {problem}", { problem })
          : `${total} ${total === 1 ? t("match") : t("matches")}`}
        {items.length < total ? t(", the first {count} below", { count: items.length }) : null}
        {unclear > 0
          ? t(" · of {unclear} more, the facts can't tell", { unclear })
          : null}
      </p>
      {items.length > 0 ? (
        <ul className="flex flex-col gap-2">
          {items.map((match) => (
            <li key={match.thing.id}>
              <p className="font-medium text-foreground">{match.thing.label}</p>
              <p className="text-muted-foreground">
                {match.facts.length > 0
                  ? match.facts.map((fact) => fact.text).join(" · ")
                  : t("Because of what is not known of it")}
              </p>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

const NEW_ROW: WorldRuleCondition = { field: "", op: HAS_ANY, value: null };

function RuleForm({
  rule,
  vocabulary,
  client,
  onSubmit,
  ...rest
}: FormProps & {
  rule: WorldRuleOut | null;
  vocabulary: WorldVocabulary;
  client: ScfApiClient;
}) {
  const [key, setKey] = useState(rule?.key ?? "");
  const [name, setName] = useState(rule?.name ?? "");
  const [enabled, setEnabled] = useState(rule?.enabled ?? false);
  const [definition, setDefinition] = useState<WorldRuleDefinition>(
    rule?.definition ?? {
      class: vocabulary.classes[0]?.key ?? "",
      when: { match: "all", conditions: [NEW_ROW], groups: [] },
      then: { label: "" },
      include_plans: false,
    },
  );
  /** What was last previewed: only that can be switched on. */
  const [seen, setSeen] = useState<WorldRuleDefinition | null>(null);
  const preview = useWorldRulePreview(client);

  const change = (part: Partial<WorldRuleDefinition>) => {
    setDefinition({ ...definition, ...part });
    // One that is on stays on only as it was seen.
    setEnabled(false);
  };
  const { when, then } = definition;
  const setRows = (conditions: WorldRuleCondition[]) =>
    change({ when: { ...when, conditions } });
  const relations = vocabulary.relations.filter((r) => r.key !== KNOWN_AS);
  const given = relations.filter(
    (r) => r.key !== LABEL && r.kind !== "event" && kindOf(r) !== "thing",
  );
  const isSeen =
    seen === definition || (rule?.enabled && definition === rule.definition);
  const groups = when.groups?.length ?? 0;

  return (
    <EntryForm
      {...rest}
      title={rule ? t("Change {name}", { name: rule.name }) : t("Add a rule")}
      description={t("What follows for things of a kind when conditions hold.")}
      submitLabel={t("Save")}
      onSubmit={() =>
        onSubmit((api) =>
          rule
            ? api.updateWorldRule(rule.key, { name, definition, enabled })
            : api.createWorldRule({ key, name, definition, enabled }),
        )
      }
    >
      {rule ? null : (
        <TextField
          label={t("Key")}
          required
          pattern="[a-z0-9_]{1,40}"
          title={t("Up to 40 small letters, digits and underscores")}
          value={key}
          onChange={setKey}
        />
      )}
      <TextField
        label={t("Name")}
        required
        maxLength={255}
        value={name}
        onChange={setName}
      />
      <SelectField
        label={t("For each")}
        required
        value={definition.class}
        options={vocabulary.classes.map((kind) => [kind.key, kind.label])}
        onChange={(kind) => change({ class: kind })}
      />
      <SelectField
        label={t("When||conditions hold")}
        value={when.match}
        options={matches()}
        onChange={(match) =>
          change({
            when: { ...when, match: match as typeof when.match },
          })
        }
      />
      <ol className="flex flex-col gap-3">
        {when.conditions.map((row, index) => (
          <li key={index}>
            <ConditionRow
              row={row}
              number={index + 1}
              relations={relations}
              client={client}
              onChange={(next) =>
                setRows(when.conditions.map((old, i) => (i === index ? next : old)))
              }
              onRemove={
                when.conditions.length + groups > 1
                  ? () => setRows(when.conditions.filter((_, i) => i !== index))
                  : undefined
              }
            />
          </li>
        ))}
      </ol>
      {groups > 0 ? (
        <p className="text-sm text-muted-foreground">
          {groups === 1 ? t(
            "This rule also has {groups} group of conditions that this form keeps as they are.",
            { groups },
          ) : t(
            "This rule also has {groups} groups of conditions that this form keeps as they are.",
            { groups },
          )}
        </p>
      ) : null}
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="self-start"
        onClick={() => setRows([...when.conditions, NEW_ROW])}
      >
        {t("Add a condition")}
      </Button>
      <SelectField
        label={t("Then it gets")}
        value={then.relation ?? ""}
        options={[["", t("a label")], ...given.map(named)]}
        onChange={(relation) =>
          change({
            then: relation ? { relation, value: "" } : { label: "" },
          })
        }
      />
      <TextField
        label={then.relation ? t("Value") : t("Label")}
        required
        maxLength={then.relation ? 500 : 100}
        value={then.value ?? then.label ?? ""}
        onChange={(text) =>
          change({
            then: then.relation
              ? { relation: then.relation, value: text }
              : { label: text },
          })
        }
      />
      <CheckField
        label={t("Plans count too")}
        checked={definition.include_plans ?? false}
        onChange={(include_plans) => change({ include_plans })}
      />
      <div className="flex flex-col gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="self-start"
          disabled={preview.isPending}
          onClick={() =>
            preview.mutate(
              { definition, ...(rule ? { key: rule.key } : {}) },
              { onSuccess: () => setSeen(definition) },
            )
          }
        >
          {t("Preview")}
        </Button>
        {preview.isError ? (
          <p role="alert" className="text-sm text-destructive">
            {errorDetail(preview.error)}
          </p>
        ) : preview.data && seen === definition ? (
          <Matches found={preview.data} />
        ) : null}
      </div>
      <fieldset disabled={!isSeen}>
        <CheckField label={t("On")} checked={enabled} onChange={setEnabled} />
        {isSeen ? null : (
          <p className="text-sm text-muted-foreground">
            {t("Preview what it matches before you switch it on.")}
          </p>
        )}
      </fieldset>
    </EntryForm>
  );
}

function named(item: { key: string; label: string }): [string, string] {
  return [item.key, item.label];
}

function ConditionRow({
  row,
  number,
  relations,
  client,
  onChange,
  onRemove,
}: {
  row: WorldRuleCondition;
  number: number;
  relations: WorldRelationOut[];
  client: ScfApiClient;
  onChange: (row: WorldRuleCondition) => void;
  onRemove?: () => void;
}) {
  const [key, part = ""] = row.field.split(".");
  const relation = relations.find((item) => item.key === key);
  const kind = part === "count" ? "number" : kindOf(relation);
  const compares = row.op !== HAS_NONE && row.op !== HAS_ANY;
  const setField = (nextKey: string, nextPart: string) =>
    onChange({
      field: nextPart ? `${nextKey}.${nextPart}` : nextKey,
      // What fitted the old field may not fit this one.
      op: nextPart ? "eq" : HAS_ANY,
      value: nextPart ? "" : null,
    });
  return (
    <fieldset className="flex flex-col gap-2 rounded-md border border-border p-3">
      <legend className="px-1 text-sm font-medium text-foreground">
        {t("Condition {number}", { number })}
      </legend>
      <SelectField
        label={t("Relation")}
        required
        value={key ?? ""}
        options={[["", t("Choose one")], ...relations.map(named)]}
        onChange={(next) => setField(next, "")}
      />
      <SelectField
        label={t("Look at")}
        value={part}
        options={partsOf(kindOf(relation))}
        onChange={(next) => setField(key ?? "", next)}
      />
      <SelectField
        label={t("Which")}
        value={row.op}
        options={opsOf(kind)}
        onChange={(op) =>
          onChange({
            ...row,
            op,
            value: op === HAS_NONE || op === HAS_ANY ? null : (row.value ?? ""),
          })
        }
      />
      {!compares ? null : kind === "thing" ? (
        <ThingField
          type={relation?.range_class ?? undefined}
          value={String(row.value ?? "")}
          client={client}
          onChange={(value) => onChange({ ...row, value })}
        />
      ) : (
        <TextField
          label={t("Compared with")}
          required
          maxLength={500}
          value={
            Array.isArray(row.value)
              ? row.value.join(", ")
              : String(row.value ?? "")
          }
          onChange={(text) =>
            onChange({
              ...row,
              // A number is one in the rule too; the rest is read as it is written.
              value:
                kind === "number" && /^-?\d+(\.\d+)?$/.test(text)
                  ? Number(text)
                  : text,
            })
          }
        />
      )}
      {onRemove ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="self-start"
          aria-label={t("Remove condition {number}", { number })}
          onClick={onRemove}
        >
          {t("Remove")}
        </Button>
      ) : null}
    </fieldset>
  );
}

/** shortcut: offers 500 things of a kind; search as people type once a kind has more. */
function ThingField({
  type,
  value,
  client,
  onChange,
}: {
  type?: string;
  value: string;
  client: ScfApiClient;
  onChange: (id: string) => void;
}) {
  const things = useWorldEntities({ type, limit: 500 }, client);
  return (
    <SelectField
      label={t("Compared with")}
      required
      value={value}
      options={[
        ["", t("Choose one")],
        ...(things.data?.items ?? []).map(({ id, label }): [string, string] => [
          id,
          label,
        ]),
      ]}
      onChange={onChange}
    />
  );
}
