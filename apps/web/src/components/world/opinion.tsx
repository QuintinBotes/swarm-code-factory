"use client";

/**
 * SCF's own opinion on suggestions. It is shown only after a person decided one,
 * so that it doesn't sway them. An admin can let SCF accept the easy ones itself.
 */

import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { ProposalOut, WorldAutoAcceptOut } from "@/lib/api/types";
import { useWorldAgreement, useWorldAutoAccept } from "@/lib/api/world";

import { rich, t } from "@/lib/i18n";

import { AutoAcceptSwitch } from "./auto-accept";
import { errorDetail, formatConfidence } from "./world-format";

const SAID: Record<string, string> = {
  get accept() { return t("SCF would have accepted it"); },
  get reject() { return t("SCF would have rejected it"); },
  get unsure() { return t("SCF wasn't sure about it"); },
  get none() { return t("SCF had no opinion on it"); },
};

/** What SCF thought of the suggestion that was just decided. */
export function OpinionOnDecided({ decided }: { decided?: ProposalOut }) {
  const opinion = decided?.opinion;
  const said = SAID[opinion?.verdict ?? ""];
  return (
    <p role="status" className="text-sm text-muted-foreground">
      {opinion && said ? (
        <>
          {decided.status === "accepted" ? opinion.reason ? rich(
            "Accepted. {said}{value}: {reason}",
            {
              said,
              value: typeof opinion.confidence === "number"
            ? t(" ({confidence} sure)", { confidence: formatConfidence(opinion.confidence) })
            : null,
              reason: opinion.reason,
            },
          ) : rich(
            "Accepted. {said}{value}.",
            {
              said,
              value: typeof opinion.confidence === "number"
            ? t(" ({confidence} sure)", { confidence: formatConfidence(opinion.confidence) })
            : null,
            },
          ) : opinion.reason ? rich(
            "Rejected. {said}{value}: {reason}",
            {
              said,
              value: typeof opinion.confidence === "number"
            ? t(" ({confidence} sure)", { confidence: formatConfidence(opinion.confidence) })
            : null,
              reason: opinion.reason,
            },
          ) : rich(
            "Rejected. {said}{value}.",
            {
              said,
              value: typeof opinion.confidence === "number"
            ? t(" ({confidence} sure)", { confidence: formatConfidence(opinion.confidence) })
            : null,
            },
          )}
        </>
      ) : null}
    </p>
  );
}

const KINDS: Record<string, string> = {
  get fact() { return t("Facts"); },
  get link() { return t("Links"); },
  get merge() { return t("Merges"); },
  get vocabulary() { return t("Vocabulary"); },
  get withdraw() { return t("Withdrawals"); },
};

/** How often people decide a kind of suggestion as SCF would have. */
export function AgreementTable({
  client = apiClient,
}: {
  client?: ScfApiClient;
}) {
  const agreement = useWorldAgreement(client);
  const automatic = useWorldAutoAccept(client);
  if (agreement.isError || automatic.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {errorDetail(agreement.error ?? automatic.error)}
      </p>
    );
  }
  if (!agreement.data || !automatic.data) return null;
  const states = new Map(automatic.data.items.map((item) => [item.kind, item]));
  return (
    <section
      aria-labelledby="world-agreement"
      className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <h2 id="world-agreement" className="font-semibold text-foreground">
        {t("How often SCF is right about suggestions")}
      </h2>
      <p className="text-muted-foreground">
        {t("Of the latest 200 of each kind that SCF would have accepted or rejected itself, how many people decided the same way. When that is often enough, you can let SCF accept easy facts or links by itself. One in ten still waits for a person, and it stops when people take back two within 7 days or no longer agree often enough.")}
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead className="text-muted-foreground">
            <tr>
              <th scope="col" className="py-1 pr-3 font-medium">
                {t("Kind")}
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                {t("Accepts agreed")}
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                {t("At least (95% sure)")}
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                {t("Often enough")}
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                {t("Rejects agreed")}
              </th>
              <th scope="col" className="py-1 font-medium">
                {t("Accepted by SCF itself")}
              </th>
            </tr>
          </thead>
          <tbody className="tabular-nums text-foreground">
            {agreement.data.items.map((item) => (
              <tr key={item.kind} className="border-t border-border">
                <th scope="row" className="py-1 pr-3 font-normal">
                  {KINDS[item.kind] ?? item.kind}
                </th>
                <td className="py-1 pr-3">
                  {t("{agreed} of {n}", { agreed: item.agreed, n: item.n })}
                </td>
                <td className="py-1 pr-3">
                  {item.bound === null
                    ? t("Nothing yet")
                    : `${(Math.floor(item.bound * 1000) / 10).toFixed(1)}%`}
                </td>
                <td className="py-1 pr-3">{item.meets_bar ? t("Yes") : t("Not yet")}</td>
                <td className="py-1 pr-3">
                  {t(
                    "{rejects_agreed} of {rejects}",
                    { rejects_agreed: item.rejects_agreed, rejects: item.rejects },
                  )}
                </td>
                <td className="py-1">
                  <Automatic
                    kind={item.kind}
                    state={states.get(item.kind)}
                    client={client}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Automatic({
  kind,
  state,
  client,
}: {
  kind: string;
  state?: WorldAutoAcceptOut;
  client: ScfApiClient;
}) {
  return state ? (
    <AutoAcceptSwitch
      state={state}
      name={(KINDS[kind] ?? kind).toLowerCase()}
      client={client}
    />
  ) : (
    t("A person decides")
  );
}
