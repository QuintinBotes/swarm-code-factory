"use client";

import { formatTimestamp } from "@/components/world/world-format";
import type { SpecFacts } from "@/lib/api/types";
import { t } from "@/lib/i18n";

export interface SpecFactsSectionProps {
  /** `undefined` while it loads, `null` when it can't be read. */
  facts: SpecFacts | null | undefined;
  approved: boolean;
}

/** What stands above the list, if anything: whether these are the facts someone approved on. */
function standing(facts: SpecFacts, approved: boolean): string {
  if (facts.recorded) {
    const when = facts.approved_at ? t(" on {approved_at}", { approved_at: formatTimestamp(facts.approved_at) }) : "";
    return facts.shown
      ? t("Shown to the person who approved this spec{when}.", { when })
      : t(
        "What SCF knew when this spec was approved{when}. They were not on every approver's screen.",
        { when },
      );
  }
  if (facts.waiting) {
    return t("The facts behind this approval aren't recorded yet. SCF keeps trying.");
  }
  if (approved) return t("No facts were recorded when this spec was approved.");
  return t("What SCF knows about the things this spec names. Approving the spec records these facts.");
}

/**
 * The world-model facts behind a spec (#775): those its approval rests on, with what
 * each was and is, or those an approval would rest on now.
 */
export function SpecFactsSection({ facts, approved }: SpecFactsSectionProps) {
  if (facts === undefined) return null;
  const failed = facts === null || facts.unavailable;
  return (
    <section
      aria-labelledby="spec-facts-title"
      data-testid="spec-facts"
      className="rounded-lg border border-border bg-card/60 p-5"
    >
      <h3 id="spec-facts-title" className="font-display text-sm font-semibold text-foreground">
        {t("Facts this rests on")}
      </h3>
      <p role="status" className="mt-1 text-xs text-muted-foreground">
        {failed
          ? t("The facts could not be looked up. You can approve the spec without them.")
          : standing(facts, approved)}
      </p>
      {failed ? null : facts.facts.length === 0 ? (
        facts.recorded || !approved ? (
          <p className="mt-2 text-sm text-foreground">
            {t("The world model has no facts about what this spec names.")}
          </p>
        ) : null
      ) : (
        <ul className="mt-2 flex flex-col divide-y divide-border">
          {facts.facts.map((fact) => (
            <li key={fact.id} className="py-2 text-sm text-foreground">
              {fact.changed ? (
                <>
                  <p className="font-medium">
                    {fact.since ? t("Changed since the approval, {since}", { since: formatTimestamp(fact.since) }) : t("Changed since the approval")}
                  </p>
                  <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
                    <dt className="text-muted-foreground">{t("It was")}</dt>
                    <dd className="break-words">{fact.text}</dd>
                    <dt className="text-muted-foreground">{t("It is")}</dt>
                    <dd className="break-words">{fact.now ?? t("Nothing: it no longer stands.")}</dd>
                  </dl>
                </>
              ) : (
                <p className="break-words">{fact.text}</p>
              )}
              {fact.source ? (
                <p className="mt-0.5 break-all font-mono text-xs text-muted-foreground">
                  {fact.source}
                </p>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
