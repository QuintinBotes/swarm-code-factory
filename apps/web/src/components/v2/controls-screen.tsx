"use client";

import { useQuery } from "@tanstack/react-query";
import { CircleCheck, CircleX, FilePlus2, ListChecks } from "lucide-react";
import Link from "next/link";

import { NAV_FOOTER, NAV_SECTIONS } from "@/components/app-shell";
import { formatPct, unpricedNote } from "@/components/observability/observability-metrics";
import { Button } from "@/components/ui/button";
import { toast } from "@/components/ui/toast";
import { errorDetail } from "@/components/world/world-format";
import { useRepositoryAutonomy, useSetRepositoryAutonomy } from "@/lib/api/autonomy";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useFactoryStatus } from "@/lib/api/factory";
import { useCurrentUser } from "@/lib/api/hooks";
import type {
  AutonomyLevel,
  BudgetStatus,
  RepositoryAutonomy,
  RepositoryConnection,
} from "@/lib/api/types";

import { locale, rich, t } from "@/lib/i18n";

import { FactoryStatus } from "./factory-status";
import { Panel } from "./panel";

/** The levels, lowest first. */
const LEVELS: { level: AutonomyLevel; label: string }[] = [
  { level: "supervised", get label() { return t("Supervised"); } },
  { level: "exception_only", get label() { return t("Exceptions only"); } },
  { level: "dark", get label() { return t("Dark||autonomy level"); } },
];

/** Every route of the current app; `controls-screen.test.tsx` compares it with the pages. */
const ADVANCED = [
  ...NAV_SECTIONS,
  {
    get label() { return t("More"); },
    items: [
      { get label() { return t("New spec"); }, href: "/specs/new", icon: FilePlus2 },
      { get label() { return t("Background work"); }, href: "/knowledge/jobs", icon: ListChecks },
      ...NAV_FOOTER,
    ],
  },
];

/** The Controls screen (#622): how far each repository runs alone, budgets and the pause. */
export function ControlsScreen({ client = apiClient }: { client?: ScfApiClient }) {
  const factory = useFactoryStatus(true, client);
  const repositories = useQuery({
    queryKey: ["integration", "repositories"],
    queryFn: () => client.listRepositories(),
  });
  const budgets = useQuery({
    queryKey: ["observability", "budgets"],
    queryFn: () => client.listBudgets(),
  });
  return (
    <div className="flex flex-col gap-6">
      <h1 className="text-xl font-semibold">{t("Controls")}</h1>
      <Panel title={t("Pause")} query={factory}>
        {() => <FactoryStatus client={client} />}
      </Panel>
      <Panel title={t("Autonomy and always-ask rules")} query={repositories}>
        {(all) => {
          const active = all.filter((repository) => repository.is_active);
          return active.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {t("No repositories yet.")}{" "}
              <Link href="/settings/repositories" className="underline">
                {t("Add one")}
              </Link>
            </p>
          ) : (
            <div className="grid gap-3 lg:grid-cols-2">
              {active.map((repository) => (
                <AutonomyCard key={repository.id} repository={repository} client={client} />
              ))}
            </div>
          );
        }}
      </Panel>
      <Panel title={t("Budgets")} query={budgets}>
        {(all) =>
          all.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("No budgets are set.")}</p>
          ) : (
            <ul className="divide-y rounded-md border bg-card text-sm">
              {all.map((budget) => (
                <li key={budget.budget_id} className="p-3">
                  <BudgetLine budget={budget} />
                </li>
              ))}
            </ul>
          )
        }
      </Panel>
      <section aria-label={t("Advanced")} className="flex flex-col gap-2">
        <h2 className="text-sm font-semibold">{t("Advanced")}</h2>
        <p className="text-sm text-muted-foreground">{t("Every screen of the current app.")}</p>
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-5">
          {ADVANCED.map(({ label, items }) => (
            <div key={label}>
              <h3 className="text-xs font-medium text-muted-foreground">{label}</h3>
              <ul className="mt-1 flex flex-col gap-1 text-sm">
                {items.map((item) => (
                  <li key={item.href}>
                    <Link href={item.href} className="hover:underline">
                      {item.label}
                    </Link>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

function BudgetLine({ budget }: { budget: BudgetStatus }) {
  const { spend_in_budget_currency: spend, amount, currency } = budget;
  return (
    <>
      {spend === null ? rich(
          "{spend_usd} spent, with no exchange rate, of {amount}{value}{strong}{unpriced_calls}",
          {
            spend_usd: money(budget.spend_usd, "USD"),
            amount: money(amount, currency),
            value: budget.pct_used === null ? null : ` (${formatPct(budget.pct_used)})`,
            strong: budget.over_budget ? <strong className="text-danger">{" "}{t("Over budget")}</strong> : null,
            unpriced_calls: unpricedNote(budget.unpriced_calls),
          },
        ) : rich(
          "{spend} of {amount}{value}{strong}{unpriced_calls}",
          {
            spend: money(spend, currency),
            amount: money(amount, currency),
            value: budget.pct_used === null ? null : ` (${formatPct(budget.pct_used)})`,
            strong: budget.over_budget ? <strong className="text-danger">{" "}{t("Over budget")}</strong> : null,
            unpriced_calls: unpricedNote(budget.unpriced_calls),
          },
        )}
    </>
  );
}

function money(amount: string, currency: string): string {
  return Number(amount).toLocaleString(locale("en-US"), { style: "currency", currency });
}

function AutonomyCard({
  repository,
  client,
}: {
  repository: RepositoryConnection;
  client: ScfApiClient;
}) {
  const query = useRepositoryAutonomy(repository.id, client);
  return (
    <div className="rounded-md border bg-card p-3">
      <Panel title={repository.path} query={query}>
        {(autonomy) => (
          <Autonomy autonomy={autonomy} repositoryId={repository.id} client={client} />
        )}
      </Panel>
    </div>
  );
}

function Autonomy({
  autonomy: { level, proposed_level: proposed, conditions, always_ask: alwaysAsk },
  repositoryId,
  client,
}: {
  autonomy: RepositoryAutonomy;
  repositoryId: string;
  client: ScfApiClient;
}) {
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const change = useSetRepositoryAutonomy(repositoryId, client);
  const current = LEVELS.findIndex((entry) => entry.level === level);
  return (
    <div className="flex flex-col gap-3 text-sm">
      <div role="group" aria-label={t("Autonomy level")} className="flex flex-wrap gap-2">
        {LEVELS.map((to, index) => {
          const raise = index > current;
          return (
            <Button
              key={to.level}
              size="sm"
              variant={index === current ? "default" : "outline"}
              aria-pressed={index === current}
              className={index === current ? "disabled:opacity-100" : undefined}
              disabled={
                !isAdmin ||
                change.isPending ||
                index === current ||
                (raise && to.level !== proposed)
              }
              onClick={() =>
                change.mutate(to.level, { onError: (error) => toast.error(errorDetail(error)) })
              }
            >
              {raise && to.level === proposed ? t("Confirm {label}", { label: to.label.toLowerCase() }) : to.label}
            </Button>
          );
        })}
      </div>
      {conditions.length > 0 ? (
        <div>
          <h3 className="font-medium">{t("For the next level")}</h3>
          <ul className="mt-1 flex flex-col gap-1">
            {conditions.map(({ name, value, met }) => {
              const Icon = met ? CircleCheck : CircleX;
              return (
                <li key={name} className="flex items-center gap-2">
                  <Icon
                    aria-hidden
                    className={met ? "h-4 w-4 text-success" : "h-4 w-4 text-danger"}
                  />
                  <span className="sr-only">{met ? t("Met: ") : t("Not met: ")}</span>
                  {name}
                  <span className="ml-auto text-muted-foreground">{value ?? t("not measured")}</span>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
      <div>
        <h3 className="font-medium">{t("Always asks a person")}</h3>
        {alwaysAsk.length === 0 ? (
          <p className="text-muted-foreground">{t("No rules.")}</p>
        ) : (
          <ul className="mt-1 list-disc pl-5">
            {alwaysAsk.map((rule) => (
              <li key={rule}>{rule}</li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
