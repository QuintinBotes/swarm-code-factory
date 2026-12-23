"use client";

import Link from "next/link";
import { useState } from "react";

import { STATUS_LABELS } from "@/components/spec/spec-meta";
import { AiDraftPanel } from "@/components/spec-studio/ai-draft-panel";
import { Button } from "@/components/ui/button";
import { toast } from "@/components/ui/toast";
import { errorDetail } from "@/components/world/world-format";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCreateEpic } from "@/lib/api/hooks";
import { useCreateSpec, useSpecs } from "@/lib/api/spec";
import { SPEC_STATUSES, type SpecDraft, type SpecManifest } from "@/lib/api/types";

import { t } from "@/lib/i18n";

import { Panel } from "./panel";

/** The Requests screen (#622): ask for something in words, and follow what was asked for. */
export function RequestsScreen({ client = apiClient }: { client?: ScfApiClient }) {
  const specs = useSpecs(client);
  const createEpic = useCreateEpic(client);
  const createSpec = useCreateSpec(client);
  const [draft, setDraft] = useState<SpecDraft>();
  const [added, setAdded] = useState(0);

  async function add(manifest: SpecManifest) {
    try {
      // A spec belongs to an epic of its own; a retry reuses the one already made.
      const epic = createEpic.data ?? (await createEpic.mutateAsync({ title: manifest.name }));
      await createSpec.mutateAsync({
        epic_id: epic.id as string,
        name: manifest.name,
        requirements: manifest.requirements,
        acceptance_criteria: manifest.acceptance_criteria,
        open_questions: manifest.open_questions,
        constraints: manifest.constraints,
        decisions: manifest.decisions,
        execution_mode: manifest.execution_mode,
        constitution_refs: manifest.constitution_refs,
        repos: manifest.repos,
      });
      createEpic.reset();
      setDraft(undefined);
      setAdded((count) => count + 1); // empties the draft panel
    } catch (error) {
      toast.error(errorDetail(error));
    }
  }

  const manifest = draft?.manifest;
  return (
    <div className="flex flex-col gap-6">
      <h1 className="text-xl font-semibold">{t("Requests")}</h1>
      <AiDraftPanel key={added} client={client} onDraft={setDraft} />
      {manifest?.name ? (
        <div className="flex flex-wrap items-center gap-3">
          <Button
            disabled={createEpic.isPending || createSpec.isPending}
            onClick={() => void add(manifest)}
          >
            {t("Add {name}", { name: manifest.name })}
          </Button>
          <span className="text-sm text-muted-foreground">
            {t("Edit it in Spec Studio once it is added.")}
          </span>
        </div>
      ) : draft ? (
        <p className="text-sm">
          {t("This draft cannot be added as it is.")}{" "}
          <Link href="/specs/new" className="underline">
            {t("Write the spec in Spec Studio")}
          </Link>
        </p>
      ) : null}
      <Panel title={t("All requests")} query={specs}>
        {(all) =>
          all.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("No requests yet.")}</p>
          ) : (
            SPEC_STATUSES.map((status) => ({
              status,
              requests: all.filter((spec) => (spec.status ?? "draft") === status),
            }))
              .filter(({ requests }) => requests.length > 0)
              .map(({ status, requests }) => (
                <section key={status} aria-label={STATUS_LABELS[status]}>
                  <h3 className="text-sm font-medium">
                    {STATUS_LABELS[status]}{" "}
                    <span className="text-muted-foreground">({requests.length})</span>
                  </h3>
                  <ul className="mt-1 divide-y rounded-md border bg-card">
                    {requests.map(({ id, name }) => (
                      <li key={id}>
                        <Link
                          href={`/specs/${encodeURIComponent(id)}`}
                          className="block p-3 text-sm hover:bg-accent"
                        >
                          {name}
                        </Link>
                      </li>
                    ))}
                  </ul>
                </section>
              ))
          )
        }
      </Panel>
    </div>
  );
}
