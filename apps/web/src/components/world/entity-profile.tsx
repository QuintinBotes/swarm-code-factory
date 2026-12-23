"use client";

/**
 * The focused entity's profile: its label, type and other names; the facts
 * stated about it (and the facts that reference it) as a table with valid
 * time on the world clock, recorded time on the system clock, confidence
 * and source; each fact's evidence quotes, or how it was worked out, behind
 * an expander; and the entity's record-axis change timeline below. Someone
 * with write access can also put each of these right.
 */

import { ChevronDown, ChevronRight } from "lucide-react";
import Link from "next/link";
import { Fragment, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import type { ScfApiClient } from "@/lib/api/client";
import type {
  ChangeOut,
  EntityProfileOut,
  FactOut,
  WorldFactText,
} from "@/lib/api/types";

import { t } from "@/lib/i18n";
import { codeWords } from "@/lib/i18n/codes";



import { EntityEdits, FactEdits, THING_HEADING } from "./entity-edits";
import { WhatIf, type WhatIfProps } from "./what-if";
import {
  errorDetail,
  factPhrase,
  formatConfidence,
  formatRemoved,
  formatTimestamp,
  formatUnknown,
  formatValidRange,
  formatWithdrawn,
  shortId,
  sourceName,
} from "./world-format";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Why a fact follows from others, by the rule that says so. */
const RULES: Record<string, string> = {
  get symmetric() { return t("the relation works both ways"); },
  get inverse() { return t("one relation is the inverse of the other"); },
  get sub_property() { return t("one relation implies the other"); },
  get transitive() { return t("the relation carries on from thing to thing"); },
};

/** A rule that a person wrote is named by its key. */
export function whyOf(rule: string): string {
  return rule.startsWith("rule:")
    ? t("the rule “{rule}” says so", { rule: rule.slice(5) })
    : (RULES[rule] ?? rule);
}

export interface EntityProfileProps {
  profile: EntityProfileOut;
  /** The facts each disputed fact disagrees with, by its id. */
  disputes: Map<string, WorldFactText[]>;
  /** Best known label for an entity id (neighbour labels, search results). */
  resolveLabel: (entityId: string) => string;
  onFocusEntity: (entityId: string) => void;
  /** What changes are made with; absent for someone who may not make any. */
  editor?: ScfApiClient;
  changes?: ChangeOut[];
  changesIsLoading?: boolean;
  changesError?: unknown;
  onRetryChanges?: () => void;
  /** Remove a fact for good; given to an admin only. */
  onRemove?: (fact: FactOut) => void;
  /** Suppose a fact were different; absent for someone who may start no scenario. */
  whatIf?: WhatIfProps;
}

function FactValue({
  fact,
  linkEntityId,
  resolveLabel,
  onFocusEntity,
}: {
  fact: FactOut;
  /** The entity this row links to: the object, or the subject for incoming. */
  linkEntityId: string | null;
  resolveLabel: (entityId: string) => string;
  onFocusEntity: (entityId: string) => void;
}) {
  if (linkEntityId) {
    const label = resolveLabel(linkEntityId);
    return (
      <button
        type="button"
        onClick={() => onFocusEntity(linkEntityId)}
        aria-label={t("Focus {label}", { label })}
        className="rounded-sm text-left text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {label}
      </button>
    );
  }
  return <PlainValue fact={fact} />;
}

/** A value with its unit, the document's own words on hover; or those words, when SCF
 * can't read them as what the relation asks for. */
function PlainValue({ fact }: { fact: FactOut }) {
  if (fact.value_shown) {
    return (
      <span className="tabular-nums" title={fact.value ?? undefined}>
        {fact.value_shown}
      </span>
    );
  }
  return (
    <span>
      {fact.value ?? "—"}
      {fact.value_norm?.type === "unread" ? (
        <span className="text-xs text-muted-foreground">{" "}{t("(kept as text)")}</span>
      ) : null}
    </span>
  );
}

/** A link to another fact: to its row, or to the thing it is about. */
function FactLink({
  fact,
  onFocusEntity,
}: {
  fact: WorldFactText;
  onFocusEntity: (entityId: string) => void;
}) {
  return (
    <button
      type="button"
      onClick={() => {
        const row = document.getElementById(`fact-${fact.fact_id}`);
        if (row) {
          row.focus();
        } else {
          onFocusEntity(fact.subject_id);
        }
      }}
      className="rounded-sm text-left text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {fact.text}
    </button>
  );
}

function FactsTable({
  facts,
  disputes,
  linkEntityIdFor,
  resolveLabel,
  onFocusEntity,
  editor,
  expanded,
  onToggleEvidence,
  onRemove,
  whatIf,
}: {
  facts: FactOut[];
  disputes: Map<string, WorldFactText[]>;
  linkEntityIdFor: (fact: FactOut) => string | null;
  resolveLabel: (entityId: string) => string;
  onFocusEntity: (entityId: string) => void;
  editor?: ScfApiClient;
  expanded: Set<string>;
  onToggleEvidence: (factId: string) => void;
  onRemove?: (fact: FactOut) => void;
  whatIf?: WhatIfProps;
}) {
  const hasEdits = Boolean(editor ?? whatIf);
  if (facts.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">{t("No facts at this time.")}</p>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-sm">
        <thead>
          <tr className="border-b border-border text-muted-foreground">
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Relation")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Value")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Valid time")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Recorded")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Confidence")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Source")}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {t("Evidence")}
            </th>
            {hasEdits ? (
              <th scope="col" className="py-2 font-medium">
                {editor ? t("Put right") : t("What if")}
              </th>
            ) : null}
            {onRemove ? (
              <th scope="col" className="py-2 pl-3">
                <span className="sr-only">{t("Remove")}</span>
              </th>
            ) : null}
          </tr>
        </thead>
        <tbody>
          {facts.map((fact) => {
            if (fact.removed_at) {
              return (
                <tr key={fact.id} className="border-b border-border">
                  <td
                    colSpan={7 + (hasEdits ? 1 : 0) + (onRemove ? 1 : 0)}
                    className="py-2 italic text-muted-foreground"
                  >
                    {formatRemoved(fact)}
                  </td>
                </tr>
              );
            }
            const isExpanded = expanded.has(fact.id);
            const relation = factPhrase(fact, disputes.has(fact.id));
            const stored = formatConfidence(fact.confidence);
            const now = formatConfidence(fact.effective_confidence);
            const object = fact.object_id
              ? resolveLabel(fact.object_id)
              : (fact.value ?? "");
            return (
              <Fragment key={fact.id}>
                <tr
                  id={`fact-${fact.id}`}
                  tabIndex={-1}
                  className="border-b border-border align-top focus:bg-accent focus:outline-none"
                >
                  <td className="py-2 pr-3">
                    {relation}
                    {fact.words?.map((words) => (
                      <span
                        key={words}
                        className="block text-xs text-muted-foreground"
                      >
                        “{words}”
                      </span>
                    ))}
                  </td>
                  <td className="py-2 pr-3">
                    <FactValue
                      fact={fact}
                      linkEntityId={linkEntityIdFor(fact)}
                      resolveLabel={resolveLabel}
                      onFocusEntity={onFocusEntity}
                    />
                    <div className="text-xs text-muted-foreground">
                      {Object.entries(fact.qualifiers).map(([name, value]) => (
                        <p key={name}>
                          {name}: {formatUnknown(value)}
                        </p>
                      ))}
                      {disputes.get(fact.id)?.map((other) => (
                        <p key={other.fact_id}>
                          {t("Disagrees with")}{" "}
                          <FactLink
                            fact={other}
                            onFocusEntity={onFocusEntity}
                          />
                        </p>
                      ))}
                    </div>
                  </td>
                  <td className="py-2 pr-3 whitespace-nowrap">
                    {formatValidRange(fact)}
                  </td>
                  <td className="py-2 pr-3 whitespace-nowrap">
                    {formatTimestamp(fact.recorded_at)}
                  </td>
                  <td className="py-2 pr-3">
                    {now}
                    {now === stored ? null : (
                      <span className="block text-xs text-muted-foreground">
                        {t("{stored} when recorded", { stored })}
                      </span>
                    )}
                  </td>
                  <td className="py-2 pr-3" title={fact.actor}>
                    {codeWords(fact.source_kind)} ·{" "}
                    {UUID.test(fact.actor) ? shortId(fact.actor) : fact.actor}
                  </td>
                  <td className="py-2">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={!fact.why && fact.evidence.length === 0}
                      aria-expanded={isExpanded}
                      aria-label={
                        fact.why
                          ? t("Why {relation}", { relation })
                          : t("Evidence for {relation}: {count}", { relation, count: fact.evidence.length })
                      }
                      onClick={() => onToggleEvidence(fact.id)}
                    >
                      {isExpanded ? (
                        <ChevronDown aria-hidden />
                      ) : (
                        <ChevronRight aria-hidden />
                      )}
                      {fact.why ? t("Why") : fact.evidence.length}
                    </Button>
                  </td>
                  {hasEdits ? (
                    <td className="py-2">
                      {/* One SCF worked out goes with the facts it follows from. */}
                      {fact.layer === "derived" ? null : (
                        <div className="flex gap-2">
                          {editor ? (
                            <FactEdits
                              fact={fact}
                              object={object}
                              client={editor}
                            />
                          ) : null}
                          {whatIf ? (
                            <WhatIf fact={fact} object={object} {...whatIf} />
                          ) : null}
                        </div>
                      )}
                    </td>
                  ) : null}
                  {onRemove ? (
                    <td className="py-2 pl-3 whitespace-nowrap">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => onRemove(fact)}
                      >
                        {t("Remove for good")}
                        <span className="sr-only">: {relation}</span>
                      </Button>
                    </td>
                  ) : null}
                </tr>
                {isExpanded ? (
                  <tr
                    key={`${fact.id}-evidence`}
                    className="border-b border-border"
                  >
                    <td
                      colSpan={7 + (hasEdits ? 1 : 0) + (onRemove ? 1 : 0)}
                      className="py-2"
                    >
                      {fact.why ? (
                        <div className="flex flex-col gap-1">
                          <p className="text-sm text-foreground">
                            {fact.why.premises.length > 0 ? t("SCF worked this out, because {reason}, from:", { reason: whyOf(fact.why.rule ?? "") }) : t("SCF worked this out, because {reason}.", { reason: whyOf(fact.why.rule ?? "") })}
                          </p>
                          <ul className="flex flex-col gap-1">
                            {fact.why.premises.map((premise) => (
                              <li key={premise.fact_id}>
                                <FactLink
                                  fact={premise}
                                  onFocusEntity={onFocusEntity}
                                />
                              </li>
                            ))}
                          </ul>
                        </div>
                      ) : null}
                      <ul className="flex flex-col gap-2">
                        {fact.evidence.map((evidence) => (
                          <li key={evidence.id}>
                            <blockquote className="text-sm text-foreground">
                              “{evidence.quote}”
                            </blockquote>
                            <p className="font-mono text-xs text-muted-foreground">
                              {evidence.document_id ? (
                                <Link
                                  href={`/world/documents/${evidence.document_id}#${new URLSearchParams({ quote: evidence.quote })}`}
                                  className="text-primary underline-offset-4 hover:underline"
                                >
                                  {sourceName(evidence.source_ref)}
                                </Link>
                              ) : (
                                sourceName(evidence.source_ref)
                              )}
                            </p>
                          </li>
                        ))}
                      </ul>
                    </td>
                  </tr>
                ) : null}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-2">
      <h3 className="text-sm font-semibold text-foreground">{title}</h3>
      {children}
    </section>
  );
}

export function EntityProfile({
  profile,
  disputes,
  resolveLabel,
  onFocusEntity,
  editor,
  changes,
  changesIsLoading = false,
  changesError,
  onRetryChanges,
  onRemove,
  whatIf,
}: EntityProfileProps) {
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const { entity, names, facts, object_of: objectOf } = profile;
  const otherNames = names.filter((name) => name !== entity.label);

  const toggleEvidence = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(factId)) {
        next.delete(factId);
      } else {
        next.add(factId);
      }
      return next;
    });
  };

  return (
    <div className="flex flex-col gap-5">
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2
            id={THING_HEADING}
            tabIndex={-1}
            className="font-display text-lg font-semibold tracking-tight text-foreground focus:outline-none"
          >
            {entity.label}
          </h2>
          {editor ? <EntityEdits entity={entity} client={editor} /> : null}
        </div>
        {entity.type_key ? (
          <p className="text-sm text-muted-foreground">{entity.type_key}</p>
        ) : null}
        {otherNames.length > 0 ? (
          <p className="text-sm text-muted-foreground">
            {t("Also known as: {otherNames}", { otherNames: otherNames.join(", ") })}
          </p>
        ) : null}
        {profile.resolved_id !== entity.id ? (
          <p className="text-sm text-muted-foreground">
            {t("Resolved to this entity through a merge.")}
          </p>
        ) : null}
      </div>

      <Section title={t("Facts")}>
        <FactsTable
          facts={facts}
          disputes={disputes}
          linkEntityIdFor={(fact) => fact.object_id}
          resolveLabel={resolveLabel}
          onFocusEntity={onFocusEntity}
          editor={editor}
          expanded={expanded}
          onToggleEvidence={toggleEvidence}
          onRemove={onRemove}
          whatIf={whatIf}
        />
      </Section>

      {objectOf.length > 0 ? (
        <Section title={t("Referenced by")}>
          <FactsTable
            facts={objectOf}
            disputes={disputes}
            linkEntityIdFor={(fact) => fact.subject_id}
            resolveLabel={resolveLabel}
            onFocusEntity={onFocusEntity}
            editor={editor}
            expanded={expanded}
            onToggleEvidence={toggleEvidence}
            onRemove={onRemove}
            whatIf={whatIf}
          />
        </Section>
      ) : null}

      {profile.unknown.length > 0 ? (
        <Section title={t("Not known for this time")}>
          <p className="text-sm text-muted-foreground">
            {t("Known true only on a later day. SCF doesn't know if they were true at this time.")}
          </p>
          <ul className="flex flex-col gap-1 text-sm">
            {profile.unknown.map((fact) => (
              <li key={fact.id}>
                {resolveLabel(fact.subject_id)} {factPhrase(fact)}{" "}
                {fact.object_id ? (
                  resolveLabel(fact.object_id)
                ) : (
                  <PlainValue fact={fact} />
                )}
                , {formatValidRange(fact)}
              </li>
            ))}
          </ul>
        </Section>
      ) : null}

      <Section title={t("Changes")}>
        {changesIsLoading ? (
          <Loading label={t("Loading changes…")}>
            <div className="flex flex-col gap-2">
              <Skeleton className="h-4 w-2/3" />
              <Skeleton className="h-4 w-1/2" />
            </div>
          </Loading>
        ) : changesError ? (
          <ErrorState
            title={t("Changes didn't load")}
            description={errorDetail(changesError)}
            onRetry={onRetryChanges}
          />
        ) : !changes || changes.length === 0 ? (
          <p className="text-sm text-muted-foreground">{t("No changes recorded.")}</p>
        ) : (
          <ol className="flex flex-col gap-2">
            {changes.map((change) => (
              <li
                key={`${change.fact_id}-${change.occurred_at}-${change.kind}`}
                className="text-sm"
              >
                <span className="font-medium text-foreground">
                  {codeWords(change.kind)}
                </span>{" "}
                <span className="text-muted-foreground">
                  {formatTimestamp(change.occurred_at)}
                </span>
                <span className="block text-foreground">
                  {factPhrase(change.fact)}:{" "}
                  {[change.old_value, change.new_value]
                    .filter((value) => value !== null)
                    .join(" → ")}
                </span>
                {change.reason ? (
                  <span className="block text-muted-foreground">
                    {formatWithdrawn(change.reason)}
                  </span>
                ) : null}
              </li>
            ))}
          </ol>
        )}
      </Section>
    </div>
  );
}
