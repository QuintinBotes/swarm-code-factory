"use client";

/**
 * Whether SCF accepts easy suggestions of a kind by itself (#767), and those it accepted.
 * An admin switches it on, once people agree with SCF often enough; the API checks that.
 */

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { ProposalOut, WorldAutoAcceptOut } from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldAutomatic,
  useWorldEdit,
} from "@/lib/api/world";
import { t } from "@/lib/i18n";

import { LoadMore } from "./paged";
import { errorDetail, formatTimestamp } from "./world-format";

/** The switch of one kind, with why it is off when it stopped. */
export function AutoAcceptSwitch({
  state,
  name,
  client,
}: {
  state: WorldAutoAcceptOut;
  /** What the kind is called, in lower case. */
  name: string;
  client: ScfApiClient;
}) {
  const save = useWorldEdit(client);
  return (
    <div className="flex flex-col gap-1">
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          aria-label={t("SCF accepts easy {name} by itself", { name })}
          checked={state.enabled}
          disabled={save.isPending || (!state.enabled && !state.meets_bar)}
          onChange={(event) => {
            const enabled = event.target.checked;
            save.mutate((api) => api.setWorldAutoAccept(state.kind, enabled));
          }}
        />
        {state.enabled ? t("On") : state.meets_bar ? t("Off") : t("Off: not yet")}
      </label>
      {state.enabled && state.reversed > 0 ? (
        <p>
          {t("{count} taken back in the last 7 days; the second stops it.", {
            count: state.reversed,
          })}
        </p>
      ) : null}
      {state.stopped_at ? (
        <p>
          {t("Stopped {when}: {why}.", {
            when: formatTimestamp(state.stopped_at),
            why: state.stopped_why ?? "",
          })}
        </p>
      ) : null}
      {save.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(save.error)}
        </p>
      ) : null}
    </div>
  );
}

function inWords({ kind, payload }: ProposalOut): string {
  if (kind === "link") {
    const means = t("“{phrase}” means {target_key}", {
      phrase: String(payload.phrase),
      target_key: String(payload.target_key),
    });
    return payload.inverse ? means + t(", the other way round") : means;
  }
  const said = (payload.statement ?? {}) as Record<string, unknown>;
  return (
    [said.subject_name, said.phrase, said.object_name ?? said.value]
      .filter(Boolean)
      .join(" ") || t("Removed for good")
  );
}

/** What SCF accepted by itself, newest first; nothing while there is none. */
export function AcceptedByScf({ client }: { client: ScfApiClient }) {
  const accepted = useWorldAutomatic(client);
  const canEdit = useCanEditWorld(client);
  if (accepted.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {errorDetail(accepted.error)}
      </p>
    );
  }
  const items = accepted.data?.pages.flatMap((page) => page.items) ?? [];
  if (items.length === 0) return null;
  return (
    <section aria-labelledby="world-automatic" className="flex flex-col gap-3">
      <h2
        id="world-automatic"
        tabIndex={-1}
        className="text-sm font-semibold text-foreground focus:outline-none"
      >
        {t("Accepted by SCF itself")}
      </h2>
      <ul className="flex flex-col divide-y divide-border rounded-lg border border-border bg-card">
        {items.map((item) => (
          <li
            key={item.id}
            className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-sm"
          >
            <div className="flex min-w-0 flex-col gap-1">
              <p className="text-foreground">{inWords(item)}</p>
              <p className="text-muted-foreground">
                {item.decided_at ? formatTimestamp(item.decided_at) : null}
                {item.opinion?.reason ? ` · ${item.opinion.reason}` : null}
                {item.reversed_at ? t(" · Taken back") : null}
              </p>
            </div>
            {canEdit && item.fact_id && !item.reversed_at ? (
              <TakeBack
                factId={item.fact_id}
                what={inWords(item)}
                client={client}
              />
            ) : null}
          </li>
        ))}
      </ul>
      <LoadMore query={accepted} />
    </section>
  );
}

function TakeBack({
  factId,
  what,
  client,
}: {
  factId: string;
  what: string;
  client: ScfApiClient;
}) {
  const undo = useWorldEdit(client);
  return (
    <div className="flex items-center gap-2">
      {undo.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(undo.error)}
        </p>
      ) : null}
      <Button
        type="button"
        size="sm"
        variant="outline"
        aria-label={t("Withdraw “{text}”", { text: what })}
        disabled={undo.isPending}
        onClick={() =>
          undo.mutate(
            (api) => api.withdrawWorldFact(factId, { reason: "not_true" }),
            {
              onSuccess: () =>
                document.getElementById("world-automatic")?.focus(),
            },
          )
        }
      >
        {t("Withdraw")}
      </Button>
    </div>
  );
}
