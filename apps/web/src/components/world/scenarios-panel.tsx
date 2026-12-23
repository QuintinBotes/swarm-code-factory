"use client";

/**
 * The What if tab: scenarios, each with the changes someone supposes at the
 * left and what would follow from them at the right. Nothing in one is a fact.
 */

import { FlaskConical } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import type { ScfApiClient } from "@/lib/api/client";
import type {
  ChangesOut,
  WorldScenarioChangeOut,
  WorldScenarioDetailOut,
  WorldScenarioFactOut,
  WorldScenarioOut,
  WorldTimeQuery,
} from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldEdit,
  useWorldScenario,
  useWorldScenarioResult,
  useWorldScenarios,
  useWorldVocabulary,
} from "@/lib/api/world";

import { t } from "@/lib/i18n";



import { ValueField } from "./entity-edits";
import { whyOf } from "./entity-profile";
import { changesToSend, MAX_NAME } from "./what-if";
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
  formatTimestamp,
  formatValidRange,
  toIso,
} from "./world-format";

export function ScenariosPanel({
  client,
  time,
  shownId,
  onShow,
}: {
  client: ScfApiClient;
  /** The moments a new scenario starts from. */
  time: WorldTimeQuery;
  shownId: string | null;
  onShow: (id: string | null) => void;
}) {
  const scenarios = useWorldScenarios(client);
  const canEdit = useCanEditWorld(client);
  const heading = useRef<HTMLHeadingElement>(null);
  // How often the button that led here is gone: "What if" on a fact, "Throw away".
  const [arrivals, setArrivals] = useState(shownId ? 1 : 0);
  useEffect(() => {
    if (arrivals > 0) {
      heading.current?.focus();
    }
  }, [arrivals]);

  const items = scenarios.data?.items;
  return (
    <section aria-labelledby="world-scenarios" className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2
          id="world-scenarios"
          ref={heading}
          tabIndex={-1}
          className="text-sm font-semibold text-foreground focus:outline-none"
        >
          {t("What if")}
        </h2>
        {canEdit ? (
          <EditDialog button={t("Start a scenario")} client={client}>
            {(form) => (
              <ScenarioForm {...form} scenario={null} time={time} onShow={onShow} />
            )}
          </EditDialog>
        ) : null}
      </div>
      {scenarios.isLoading ? (
        <Loading label={t("Loading scenarios…")}>
          <Skeleton className="h-24 w-full" />
        </Loading>
      ) : !items ? (
        <ErrorState
          title={t("Scenarios didn't load")}
          description={errorDetail(scenarios.error)}
          onRetry={() => void scenarios.refetch()}
        />
      ) : items.length === 0 ? (
        <EmptyState
          icon={<FlaskConical aria-hidden />}
          title={t("No scenarios yet")}
          description={t("A scenario tries changes on the facts, and shows what the rules would add or take away. The facts themselves stay as they are.")}
        />
      ) : (
        <>
          <SelectField
            label={t("Scenario")}
            value={shownId ?? ""}
            options={[
              ["", t("choose one")],
              ...items.map((one): [string, string] => [
                one.id,
                one.owner_name ? t("{name}, by {owner_name}", { name: one.name, owner_name: one.owner_name }) : one.name,
              ]),
            ]}
            onChange={(id) => onShow(id || null)}
          />
          {shownId ? (
            <Scenario
              key={shownId}
              id={shownId}
              client={client}
              canSuggest={canEdit}
              onShow={onShow}
              onThrownAway={() => {
                onShow(null);
                setArrivals((count) => count + 1);
              }}
            />
          ) : null}
        </>
      )}
    </section>
  );
}

function ScenarioForm({
  scenario,
  time,
  onShow,
  onSubmit,
  ...form
}: FormProps & {
  /** The one to change; null to start one. */
  scenario: WorldScenarioOut | null;
  time?: WorldTimeQuery;
  onShow: (id: string) => void;
}) {
  const [name, setName] = useState(scenario?.name ?? "");
  const [at, setAt] = useState(localInput(scenario?.at ?? time?.at));
  const [asOf, setAsOf] = useState(localInput(scenario?.as_of ?? time?.as_of));
  // An input holds minutes: a moment nobody touched is sent as it was.
  const [start] = useState({ at, asOf });
  const body = {
    name,
    at: at === start.at ? (scenario ? undefined : time?.at) : toIso(at),
    as_of:
      asOf === start.asOf ? (scenario ? undefined : time?.as_of) : toIso(asOf),
  };
  return (
    <EntryForm
      {...form}
      title={scenario ? t("Change the scenario") : t("Start a scenario")}
      description={t("It starts from the facts as SCF knew them at one moment, and shows what would be so from a moment on.")}
      submitLabel={scenario ? t("Save") : t("Start")}
      onSubmit={() =>
        onSubmit(async (api) => {
          if (scenario) {
            await api.updateWorldScenario(scenario.id, body);
          } else {
            onShow((await api.createWorldScenario(body)).id);
          }
        })
      }
    >
      <TextField
        label={t("Name")}
        value={name}
        onChange={setName}
        required
        maxLength={MAX_NAME}
      />
      <TextField
        label={scenario ? t("Show what is so from (empty: as it is)") : t("Show what is so from (empty: now)")}
        type="datetime-local"
        value={at}
        onChange={setAt}
      />
      <TextField
        label={scenario ? t("Start from what SCF knew at (empty: as it is)") : t("Start from what SCF knew at (empty: now)")}
        type="datetime-local"
        value={asOf}
        onChange={setAsOf}
      />
    </EntryForm>
  );
}

/** An instant as a `datetime-local` input takes it, in the viewer's own time. */
function localInput(iso: string | undefined): string {
  if (!iso) {
    return "";
  }
  const date = new Date(iso);
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function Scenario({
  id,
  client,
  canSuggest,
  onShow,
  onThrownAway,
}: {
  id: string;
  client: ScfApiClient;
  canSuggest: boolean;
  onShow: (id: string) => void;
  onThrownAway: () => void;
}) {
  const query = useWorldScenario(id, client);
  const [suggested, setSuggested] = useState<number | null>(null);
  if (query.isLoading) {
    return (
      <Loading label={t("Loading the scenario…")}>
        <Skeleton className="h-40 w-full" />
      </Loading>
    );
  }
  if (!query.data) {
    return (
      <ErrorState
        title={t("The scenario didn't load")}
        description={errorDetail(query.error)}
        onRetry={() => void query.refetch()}
      />
    );
  }
  const scenario = query.data;
  return (
    <div className="flex flex-col gap-4">
      <p className="rounded-md border border-warning/40 bg-warning/10 px-4 py-2 text-sm font-medium text-foreground">
        {t("Scenario: nothing here is real")}
      </p>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted-foreground">
          {t(
            "What is so from {at} on, as SCF knew it at {as_of}",
            { at: formatTimestamp(scenario.at), as_of: formatTimestamp(scenario.as_of) },
          )}
        </p>
        <div className="flex flex-wrap gap-2">
          {scenario.can_edit ? (
            <EditDialog button={t("Rename or change its moments")} client={client}>
              {(form) => (
                <ScenarioForm {...form} scenario={scenario} onShow={onShow} />
              )}
            </EditDialog>
          ) : null}
          {canSuggest && scenario.changes.length > 0 ? (
            <EditDialog button={t("Turn into suggestions")} client={client}>
              {({ onSubmit, ...form }) => (
                <EntryForm
                  {...form}
                  title={t("Turn into suggestions")}
                  description={t("Each change becomes a suggestion in your name on the Proposals tab. Somebody else decides on each, and nothing changes before that.")}
                  submitLabel={t("Suggest")}
                  onSubmit={() =>
                    onSubmit(async (api) => {
                      const made = await api.suggestWorldScenario(id);
                      setSuggested(made.proposal_ids.length);
                    })
                  }
                >
                  {null}
                </EntryForm>
              )}
            </EditDialog>
          ) : null}
          {scenario.can_edit ? (
            <EditDialog button={t("Throw away")} client={client}>
              {({ onSubmit, ...form }) => (
                <EntryForm
                  {...form}
                  title={t("Throw away {name}", { name: scenario.name })}
                  description={t("It goes for good. The facts are as they were.")}
                  submitLabel={t("Throw away")}
                  onSubmit={() =>
                    onSubmit(async (api) => {
                      await api.deleteWorldScenario(id);
                      onThrownAway();
                    })
                  }
                >
                  {null}
                </EntryForm>
              )}
            </EditDialog>
          ) : null}
        </div>
      </div>
      <p role="status" className="text-sm text-foreground">
        {suggested === null
          ? null
          : suggested === 1 ? t("{suggested} suggestion waits on the Proposals tab.", { suggested }) : t("{suggested} suggestions wait on the Proposals tab.", { suggested })}
      </p>
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <Changes scenario={scenario} client={client} />
        <Consequences id={id} startedAt={scenario.started_at} client={client} />
      </div>
    </div>
  );
}

const ACTIONS = { get add() { return t("Add"); }, get change() { return t("Change"); }, get withdraw() { return t("Take away"); } };

/** What a change supposes, in words. */
function supposes({ action, fact, text }: WorldScenarioChangeOut): string {
  const gone = t("words that were removed for good");
  if (action === "withdraw") {
    return fact ?? gone;
  }
  return action === "add"
    ? (text ?? gone)
    : `${fact ?? gone} → ${text ?? gone}`;
}

function Changes({
  scenario,
  client,
}: {
  scenario: WorldScenarioDetailOut;
  client: ScfApiClient;
}) {
  const edit = useWorldEdit(client);
  const { changes, can_edit: canEdit } = scenario;
  return (
    <section
      aria-labelledby="scenario-changes"
      className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <div className="flex items-center justify-between gap-3">
        <h3
          id="scenario-changes"
          tabIndex={-1}
          className="font-semibold text-foreground focus:outline-none"
        >
          {t("Changes")}
        </h3>
        {canEdit ? (
          <EditDialog button={t("Add a fact")} client={client}>
            {(form) => (
              <AddForm {...form} scenario={scenario} client={client} />
            )}
          </EditDialog>
        ) : null}
      </div>
      {changes.length === 0 ? (
        <p className="text-muted-foreground">
          {t("No changes yet. To change a fact or take one away, choose “What if” next to it on the Explore tab.")}
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {changes.map((change, index) => (
            <li
              key={`${index}-${change.fact_id}`}
              className="flex items-start justify-between gap-3"
            >
              <span className="min-w-0 break-words">
                <span className="font-medium">{ACTIONS[change.action]}:</span>{" "}
                {supposes(change)}
              </span>
              {canEdit ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={edit.isPending}
                  onClick={() =>
                    edit.mutate(
                      (api) =>
                        api.setWorldScenarioChanges(
                          scenario.id,
                          changesToSend(changes.filter((one) => one !== change)),
                        ),
                      {
                        onSuccess: () =>
                          document.getElementById("scenario-changes")?.focus(),
                      },
                    )
                  }
                >
                  {t("Undo")}
                  <span className="sr-only">: {supposes(change)}</span>
                </Button>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {edit.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(edit.error)}
        </p>
      ) : null}
    </section>
  );
}

function AddForm({
  scenario,
  client,
  onSubmit,
  ...form
}: FormProps & { scenario: WorldScenarioDetailOut; client: ScfApiClient }) {
  const relations = useWorldVocabulary(client).data?.relations ?? [];
  const [subject, setSubject] = useState("");
  const [key, setKey] = useState("");
  const [words, setWords] = useState("");
  const [gives, setGives] = useState("thing");
  const [value, setValue] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const relation = relations.find((one) => one.key === key);
  const isValue = relation
    ? relation.range_class === "value"
    : gives === "value";
  return (
    <EntryForm
      {...form}
      title={t("Add a fact")}
      description={t("Only in this scenario. A name that SCF doesn't know is a new thing there.")}
      submitLabel={t("Add")}
      onSubmit={() =>
        onSubmit((api) =>
          api.setWorldScenarioChanges(scenario.id, [
            ...changesToSend(scenario.changes),
            {
              action: "add",
              fact_id: null,
              statement: {
                subject,
                phrase: relation?.label ?? words,
                predicate_key: relation?.key ?? null,
                valid_from: from || null,
                valid_to: to || null,
                ...(isValue ? { value } : { object: value }),
              },
            },
          ]),
        )
      }
    >
      <TextField
        label={t("Thing")}
        value={subject}
        onChange={setSubject}
        required
        maxLength={512}
      />
      <SelectField
        label={t("Relation")}
        value={key}
        options={[
          ["", t("in other words")],
          ...relations.map((one): [string, string] => [one.key, one.label]),
        ]}
        onChange={(next) => {
          setKey(next);
          setValue("");
        }}
      />
      {relation ? null : (
        <>
          <TextField
            label={t("Which words")}
            value={words}
            onChange={setWords}
            required
            maxLength={512}
          />
          <SelectField
            label={t("It gives")}
            value={gives}
            options={[
              ["thing", t("another thing")],
              ["value", t("a value")],
            ]}
            onChange={setGives}
          />
        </>
      )}
      {isValue ? (
        <ValueField relation={relation} value={value} onChange={setValue} />
      ) : (
        <TextField
          label={t("Other thing")}
          value={value}
          onChange={setValue}
          required
          maxLength={512}
        />
      )}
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
    </EntryForm>
  );
}

function Consequences({
  id,
  startedAt,
  client,
}: {
  id: string;
  startedAt: string;
  client: ScfApiClient;
}) {
  const query = useWorldScenarioResult(id, client);
  const result = query.data;
  return (
    <section
      aria-labelledby="scenario-result"
      className="flex flex-col gap-4 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <h3 id="scenario-result" className="font-semibold text-foreground">
        {t("What would follow")}
      </h3>
      {query.isLoading ? (
        <Loading label={t("Working out what follows…")}>
          <Skeleton className="h-24 w-full" />
        </Loading>
      ) : !result ? (
        <ErrorState
          title={t("What follows didn't load")}
          description={errorDetail(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : (
        <>
          {result.refused ? (
            <p role="alert" className="text-destructive">
              {t("SCF can't work this out. {refused}", { refused: result.refused })}
            </p>
          ) : (
            <>
              {result.problems.length > 0 ? (
                <Part title={t("Not worked out")}>
                  {result.problems.map((problem) => (
                    <li key={problem} className="text-destructive">
                      {problem}
                    </li>
                  ))}
                </Part>
              ) : null}
              <Facts title={t("Would be so")} facts={result.added} />
              <Facts title={t("Would no longer be so")} facts={result.gone} />
              <Part title={t("New contradictions")}>
                {result.conflicts.map(({ kind, detail, facts }, index) => (
                  <li key={`${kind}-${index}`}>
                    {facts.join(t(" and "))}
                    <span className="block text-muted-foreground">
                      {detail}
                    </span>
                  </li>
                ))}
              </Part>
              <Part title={t("Approved specs that rest on a changed fact")}>
                {result.specs.map((spec) => (
                  <li key={`${spec.spec_key}-${spec.version}`}>
                    {spec.name}{" "}
                    <span className="text-muted-foreground">
                      {t("{spec_key}, version {version}", { spec_key: spec.spec_key, version: spec.version })}
                    </span>
                  </li>
                ))}
              </Part>
              <Changed changed={result.changed} startedAt={startedAt} />
            </>
          )}
        </>
      )}
    </section>
  );
}

/** A list with its title; it says so when there is nothing in it. */
function Part({ title, children }: { title: string; children: ReactNode[] }) {
  return (
    <div className="flex flex-col gap-1">
      <h4 className="font-medium text-foreground">{title}</h4>
      {children.length === 0 ? (
        <p className="text-muted-foreground">{t("Nothing.")}</p>
      ) : (
        <ul className="flex flex-col gap-1 break-words">{children}</ul>
      )}
    </div>
  );
}

function Facts({
  title,
  facts,
}: {
  title: string;
  facts: WorldScenarioFactOut[];
}) {
  return (
    <Part title={title}>
      {facts.map((fact, index) => (
        <li key={`${fact.text}-${index}`}>
          {fact.text}{" "}
          <span className="text-muted-foreground">
            {formatValidRange(fact)}
          </span>
          {fact.rule ? (
            <span className="block text-muted-foreground">
              {t("Because {rule}", { rule: whyOf(fact.rule) })}
              {fact.because.length > 0 ? t(", from: {because}", { because: fact.because.join("; ") }) : null}
            </span>
          ) : null}
        </li>
      ))}
    </Part>
  );
}

/** The one part that is real. */
function Changed({
  changed,
  startedAt,
}: {
  changed: ChangesOut;
  startedAt: string;
}) {
  return (
    <div className="border-t border-border pt-3">
      <Part
        title={t(
          "What really changed since it started, {startedAt}",
          { startedAt: formatTimestamp(startedAt) },
        )}
      >
        {changed.items.map((change) => (
          <li key={`${change.fact_id}-${change.kind}-${change.occurred_at}`}>
            {changed.things?.[change.fact.subject_id]?.label}{" "}
            {factPhrase(change.fact)}:{" "}
            {[change.old_value ?? t("nothing"), change.new_value ?? t("nothing")].join(
              " → ",
            )}{" "}
            <span className="text-muted-foreground">
              {formatTimestamp(change.occurred_at)}
            </span>
          </li>
        ))}
      </Part>
      {changed.next_cursor ? (
        <p className="text-muted-foreground">{t("Only the newest are shown.")}</p>
      ) : null}
    </div>
  );
}
