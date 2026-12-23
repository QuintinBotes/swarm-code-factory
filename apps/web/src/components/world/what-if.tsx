"use client";

/** "What if" on a fact: it goes in a scenario, and stays as it is. */

import { useState } from "react";

import type { ScfApiClient } from "@/lib/api/client";
import type {
  FactOut,
  WorldScenarioChangeIn,
  WorldScenarioChangeOut,
  WorldTimeQuery,
} from "@/lib/api/types";
import { useWorldScenarios } from "@/lib/api/world";

import { t } from "@/lib/i18n";


import { useCorrection } from "./entity-edits";
import {
  EditDialog,
  EntryForm,
  SelectField,
  TextField,
  type FormProps,
} from "./world-form";
import { errorDetail, factPhrase } from "./world-format";

export const MAX_NAME = 200;

export interface WhatIfProps {
  client: ScfApiClient;
  /** The moments a new scenario starts from. */
  time: WorldTimeQuery;
  /** Show the scenario that the fact went in. */
  onOpen: (scenarioId: string) => void;
}

/** The changes as they are sent again, without those whose words were removed for good. */
export function changesToSend(
  changes: WorldScenarioChangeOut[],
): WorldScenarioChangeIn[] {
  return changes
    .filter(({ action, statement }) => action === "withdraw" || statement)
    .map(({ action, fact_id, statement }) => ({ action, fact_id, statement }));
}

export function WhatIf({
  fact,
  object,
  ...more
}: WhatIfProps & { fact: FactOut; object: string }) {
  const text = `${factPhrase(fact)} ${object}`;
  return (
    <EditDialog
      button={t("What if")}
      ariaLabel={t("What if: {text}", { text })}
      client={more.client}
    >
      {(form) => (
        <WhatIfForm
          {...form}
          {...more}
          fact={fact}
          object={object}
          text={text}
        />
      )}
    </EditDialog>
  );
}

function WhatIfForm({
  fact,
  object,
  text,
  client,
  time,
  onOpen,
  onSubmit,
  ...form
}: FormProps & WhatIfProps & { fact: FactOut; object: string; text: string }) {
  const scenarios = useWorldScenarios(client);
  const [fields, statement] = useCorrection(fact, object, client);
  const [action, setAction] = useState("withdraw");
  const [scenarioId, setScenarioId] = useState("");
  const [name, setName] = useState("");
  const change: WorldScenarioChangeIn =
    action === "withdraw"
      ? { action, fact_id: fact.id, statement: null }
      : { action: "change", fact_id: fact.id, statement };

  return (
    <EntryForm
      {...form}
      error={
        form.error ?? (scenarios.isError ? errorDetail(scenarios.error) : null)
      }
      title={t("What if")}
      description={t("Try \"{text}\" another way. The fact itself stays as it is.", { text })}
      submitLabel={t("See what follows")}
      onSubmit={() =>
        onSubmit(async (api) => {
          const scenario = scenarioId
            ? await api.getWorldScenario(scenarioId)
            : await api.createWorldScenario({ name, ...time });
          try {
            await api.setWorldScenarioChanges(scenario.id, [
              ...changesToSend(scenario.changes).filter(
                ({ fact_id }) => fact_id !== fact.id,
              ),
              change,
            ]);
          } catch (error) {
            if (!scenarioId) {
              await api.deleteWorldScenario(scenario.id);
            }
            throw error;
          }
          onOpen(scenario.id);
        })
      }
    >
      <SelectField
        label={t("What if")}
        value={action}
        options={[
          ["withdraw", t("this weren't so")],
          ["change", t("it said something else")],
        ]}
        onChange={setAction}
      />
      {action === "change" ? fields : null}
      <SelectField
        label={t("In which scenario")}
        value={scenarioId}
        options={[
          ["", t("a new one")],
          ...(scenarios.data?.items ?? [])
            .filter(({ can_edit }) => can_edit)
            .map((one): [string, string] => [one.id, one.name]),
        ]}
        onChange={setScenarioId}
      />
      {scenarioId ? null : (
        <TextField
          label={t("Its name")}
          value={name}
          onChange={setName}
          required
          maxLength={MAX_NAME}
        />
      )}
    </EntryForm>
  );
}
