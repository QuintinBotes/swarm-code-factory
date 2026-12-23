"use client";

/**
 * SCF's own opinion on suggestions. It is shown only after a person decided one,
 * so that it doesn't sway them, and nothing is ever decided because of it.
 */

import { apiClient, type ScfApiClient } from "@/lib/api/client";
import type { ProposalOut } from "@/lib/api/types";
import { useWorldAgreement } from "@/lib/api/world";

import { errorDetail, formatConfidence } from "./world-format";

const SAID: Record<string, string> = {
  accept: "SCF would have accepted it",
  reject: "SCF would have rejected it",
  unsure: "SCF wasn't sure about it",
  none: "SCF had no opinion on it",
};

/** What SCF thought of the suggestion that was just decided. */
export function OpinionOnDecided({ decided }: { decided?: ProposalOut }) {
  const opinion = decided?.opinion;
  const said = SAID[opinion?.verdict ?? ""];
  return (
    <p role="status" className="text-sm text-muted-foreground">
      {opinion && said ? (
        <>
          {decided.status === "accepted" ? "Accepted" : "Rejected"}. {said}
          {typeof opinion.confidence === "number"
            ? ` (${formatConfidence(opinion.confidence)} sure)`
            : null}
          {opinion.reason ? `: ${opinion.reason}` : "."}
        </>
      ) : null}
    </p>
  );
}

const KINDS: Record<string, string> = {
  fact: "Facts",
  link: "Links",
  merge: "Merges",
  vocabulary: "Vocabulary",
  withdraw: "Withdrawals",
};

/** How often people decide a kind of suggestion as SCF would have. */
export function AgreementTable({
  client = apiClient,
}: {
  client?: ScfApiClient;
}) {
  const agreement = useWorldAgreement(client);
  if (agreement.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {errorDetail(agreement.error)}
      </p>
    );
  }
  if (!agreement.data) return null;
  return (
    <section
      aria-labelledby="world-agreement"
      className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
    >
      <h2 id="world-agreement" className="font-semibold text-foreground">
        How often SCF is right about suggestions
      </h2>
      <p className="text-muted-foreground">
        Of the latest 200 of each kind that SCF would have accepted or rejected
        itself, how many people decided the same way. It decides nothing itself.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead className="text-muted-foreground">
            <tr>
              <th scope="col" className="py-1 pr-3 font-medium">
                Kind
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                Accepts agreed
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                At least (95% sure)
              </th>
              <th scope="col" className="py-1 pr-3 font-medium">
                Often enough
              </th>
              <th scope="col" className="py-1 font-medium">
                Rejects agreed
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
                  {item.agreed} of {item.n}
                </td>
                <td className="py-1 pr-3">
                  {item.bound === null
                    ? "Nothing yet"
                    : `${(Math.floor(item.bound * 1000) / 10).toFixed(1)}%`}
                </td>
                <td className="py-1 pr-3">{item.meets_bar ? "Yes" : "Not yet"}</td>
                <td className="py-1">
                  {item.rejects_agreed} of {item.rejects}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
