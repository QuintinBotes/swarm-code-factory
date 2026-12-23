"use client";

/**
 * The Links tab: what the words in documents mean in the vocabulary. First the
 * words that wait for a person, most used or oldest first; then what SCF accepted itself,
 * and the links there are. A model suggests, within a daily limit that an admin sets here.
 */

import { Link2 } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { ProposalOut } from "@/lib/api/types";
import {
  useCanEditWorld,
  useWorldEdit,
  useWorldLinks,
  useWorldProposals,
  useWorldUpkeep,
  useWorldVocabulary,
  type WorldVocabulary,
} from "@/lib/api/world";

import { t } from "@/lib/i18n";
import { codeWords } from "@/lib/i18n/codes";

import { SelectOne, useDecideMany, type Selection } from "./decide-many";
import { AcceptedByScf } from "./auto-accept";
import { AgreementTable, OpinionOnDecided } from "./opinion";
import { LoadMore } from "./paged";
import { CheckField, SelectField, TextField } from "./world-form";
import { errorDetail } from "./world-format";

/** What to set the daily limit to when nobody has an idea. */
const SUGGESTED_CALLS = 50;

const WORDS = ["link", "vocabulary"];
const orders = (): ["uses" | "oldest", string][] => [
  ["uses", t("Most used first")],
  ["oldest", t("Oldest first")],
];

export function LinksPanel({ client = apiClient }: { client?: ScfApiClient }) {
  const [order, setOrder] = useState(orders()[0][0]);
  const words = useWorldProposals(WORDS, order, client);
  const links = useWorldLinks(client);
  const vocabulary = useWorldVocabulary(client);
  const canEdit = useCanEditWorld(client);
  const [decided, setDecided] = useState<ProposalOut>();
  const isAdmin = useCurrentUser(client).data?.role === "admin";

  const waiting = words.data?.pages.flatMap((page) => page.items) ?? [];
  const many = useDecideMany(client, waiting);

  if (words.isLoading || links.isLoading || vocabulary.isLoading) {
    return (
      <Loading label={t("Loading links…")}>
        <div className="flex flex-col gap-2">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      </Loading>
    );
  }
  if (!words.data || !links.data || !vocabulary.data) {
    return (
      <ErrorState
        title={t("Links didn't load")}
        description={errorDetail(
          words.error ?? links.error ?? vocabulary.error,
        )}
        onRetry={() => {
          void words.refetch();
          void links.refetch();
          void vocabulary.refetch();
        }}
      />
    );
  }
  const names = vocabularyNames(vocabulary.data);
  return (
    <div className="flex flex-col gap-6">
      {isAdmin ? <UpkeepLimit client={client} /> : null}
      {isAdmin ? <AgreementTable client={client} /> : null}
      <section aria-labelledby="world-words" className="flex flex-col gap-3">
        <h2
          id="world-words"
          tabIndex={-1}
          className="text-sm font-semibold text-foreground focus:outline-none"
        >
          {t("Words to decide")}
        </h2>
        <OpinionOnDecided decided={decided} />
        {waiting.length > 0 ? (
          <SelectField
            label={t("Order")}
            value={order}
            options={orders()}
            onChange={(value) =>
              setOrder(value === "oldest" ? "oldest" : "uses")
            }
          />
        ) : null}
        {canEdit && waiting.length > 0 ? many.bar : null}
        {waiting.length === 0 ? (
          <EmptyState
            icon={<Link2 aria-hidden />}
            title={t("No words to decide")}
            description={t("When documents use words that may mean something in the vocabulary, or that come up often and mean nothing in it, they wait here.")}
          />
        ) : (
          <ul className="flex flex-col gap-3">
            {waiting.map((item) => (
              <WordsCard
                key={item.id}
                item={item}
                names={names}
                client={canEdit ? client : null}
                onDecided={setDecided}
                selection={many.selection}
              />
            ))}
          </ul>
        )}
        <LoadMore query={words} />
      </section>
      <AcceptedByScf client={client} />
      {links.data.items.length > 0 ? (
        <section aria-labelledby="world-links" className="flex flex-col gap-3">
          <h2
            id="world-links"
            tabIndex={-1}
            className="text-sm font-semibold text-foreground focus:outline-none"
          >
            {t("Links in use")}
          </h2>
          <ul className="flex flex-col divide-y divide-border rounded-lg border border-border bg-card">
            {links.data.items.map((link) => (
              <li
                key={link.id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-sm"
              >
                <div className="flex min-w-0 flex-col gap-1">
                  <p className="text-foreground">
                    {t(
                      "“{phrase}” means {target_key}",
                      {
                        phrase: link.phrase,
                        target_key: names[link.kind].get(link.target_key) ?? link.target_key,
                      },
                    )}
                    {link.inverse ? t(", the other way round") : null}
                  </p>
                  <p className="text-muted-foreground">
                    {link.decided_by === "scf:link"
                      ? t("The vocabulary's own word")
                      : link.decided_by.startsWith("policy:")
                        ? t("Linked by SCF itself")
                        : t(
                          "Linked by {decided_by_name}",
                          { decided_by_name: link.decided_by_name ?? link.decided_by },
                        )}
                    {link.state === "stale"
                      ? t(" · Changed since: waits above")
                      : null}
                  </p>
                </div>
                {canEdit ? (
                  <UndoLink id={link.id} phrase={link.phrase} client={client} />
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

type Names = Record<"relation" | "class", Map<string, string>>;

function vocabularyNames(vocabulary: WorldVocabulary): Names {
  return {
    relation: new Map(vocabulary.relations.map((r) => [r.key, r.label])),
    class: new Map(vocabulary.classes.map((kind) => [kind.key, kind.label])),
  };
}

/** Which half of the vocabulary a suggestion is about, and whether it is of a database (#786). */
function meansOf(item: ProposalOut) {
  const said = item.payload.kind;
  return {
    kind: said === "class" || said === "table" ? "class" : "relation",
    inDatabase: said === "table" || said === "column",
  } as const;
}

function WordsCard({
  item,
  names,
  client,
  onDecided,
  selection,
}: {
  item: ProposalOut;
  names: Names;
  selection: Selection;
  /** Absent for someone who may not decide. */
  client: ScfApiClient | null;
  onDecided: (decided: ProposalOut) => void;
}) {
  const said = item.payload;
  const phrase = String(said.phrase);
  const { kind, inDatabase } = meansOf(item);
  const isNew = item.kind === "vocabulary";
  const uses = item.uses ?? 0;
  const suggested = String(said.target_key ?? "");
  const target = names[kind].get(suggested) ?? suggested;
  return (
    <li className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm">
      {client ? <SelectOne proposal={item} selection={selection} /> : null}
      <div className="flex flex-col gap-1">
        <p className="font-medium text-foreground">
          {isNew
            ? kind === "class" ? t("“{phrase}” is not in the vocabulary. Add it as a kind of thing?", { phrase }) : t("“{phrase}” is not in the vocabulary. Add it as a relation?", { phrase })
            : inDatabase ? said.inverse ? t(
              "The {kind} “{phrase}” of the database {database} may mean {target}, the other way round",
              { kind: codeWords(String(said.kind)), phrase, database: String(said.database), target },
            ) : t(
              "The {kind} “{phrase}” of the database {database} may mean {target}",
              { kind: codeWords(String(said.kind)), phrase, database: String(said.database), target },
            ) : said.inverse ? t("“{phrase}” may mean {target}, the other way round", { phrase, target }) : t("“{phrase}” may mean {target}", { phrase, target })}
        </p>
        <p className="text-muted-foreground">
          {[
            inDatabase
              ? t("Affects no facts")
              : uses === 1 ? t("Affects {uses} fact", { uses }) : t("Affects {uses} facts", { uses }),
            item.rationale,
          ]
            .filter(Boolean)
            .join(" · ")}
        </p>
      </div>
      {item.quotes?.map((quote) => (
        <blockquote
          key={quote}
          className="border-l-2 border-border pl-3 text-muted-foreground"
        >
          {quote}
        </blockquote>
      ))}
      {client ? (
        <Decision
          item={item}
          phrase={phrase}
          names={names}
          client={client}
          onDecided={onDecided}
        />
      ) : null}
    </li>
  );
}

function Decision({
  item,
  phrase,
  names,
  client,
  onDecided,
}: {
  item: ProposalOut;
  phrase: string;
  names: Names;
  client: ScfApiClient;
  onDecided: (decided: ProposalOut) => void;
}) {
  const { kind, inDatabase } = meansOf(item);
  const [target, setTarget] = useState(String(item.payload.target_key ?? ""));
  const [inverse, setInverse] = useState(Boolean(item.payload.inverse));
  const [reason, setReason] = useState("");
  const [unexplained, setUnexplained] = useState(false);
  const decide = useWorldEdit(client);
  const isLink = item.kind === "link";
  const send = (accept: boolean) =>
    decide.mutate(
      async (api) => {
        const said = await api.decideWorldProposal(item.id, {
          accept,
          ...(reason.trim() ? { reason: reason.trim() } : {}),
          ...(accept && isLink ? { target_key: target, ...(inDatabase ? {} : { inverse }) } : {}),
        });
        onDecided(said.proposal);
      },
      // The card goes with its buttons: the focus stays in the list.
      { onSuccess: () => document.getElementById("world-words")?.focus() },
    );
  return (
    <div className="flex flex-col gap-3">
      {isLink ? (
        <SelectField
          label={t("Means")}
          value={target}
          options={[...names[kind]]}
          onChange={setTarget}
        />
      ) : null}
      {isLink && kind === "relation" && !inDatabase ? (
        <CheckField
          label={t("The other way round")}
          checked={inverse}
          onChange={setInverse}
        />
      ) : null}
      <TextField
        label={t("Reason (required to reject)")}
        value={reason}
        onChange={setReason}
      />
      {unexplained && !reason.trim() ? (
        <p role="alert" className="text-destructive">
          {t("Say why you reject it.")}
        </p>
      ) : null}
      {decide.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(decide.error)}
        </p>
      ) : null}
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          size="sm"
          aria-label={`${isLink ? t("Accept") : t("Add")} “${phrase}”`}
          disabled={decide.isPending}
          onClick={() => send(true)}
        >
          {isLink ? t("Accept") : t("Add")}
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          aria-label={t("Reject “{phrase}”", { phrase })}
          disabled={decide.isPending}
          onClick={() => (reason.trim() ? send(false) : setUnexplained(true))}
        >
          {t("Reject")}
        </Button>
      </div>
    </div>
  );
}

function UndoLink({
  id,
  phrase,
  client,
}: {
  id: string;
  phrase: string;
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
        aria-label={t("Undo “{phrase}”", { phrase })}
        disabled={undo.isPending}
        onClick={() =>
          undo.mutate((api) => api.undoWorldLink(id), {
            onSuccess: () => document.getElementById("world-words")?.focus(),
          })
        }
      >
        {t("Undo")}
      </Button>
    </div>
  );
}

function UpkeepLimit({ client }: { client: ScfApiClient }) {
  const upkeep = useWorldUpkeep(client);
  const save = useWorldEdit(client);
  const [calls, setCalls] = useState<string | null>(null);
  if (!upkeep.data) {
    return upkeep.isError ? (
      <p role="alert" className="text-sm text-destructive">
        {errorDetail(upkeep.error)}
      </p>
    ) : null;
  }
  const value = calls ?? String(upkeep.data.calls_per_day);
  return (
    <form
      className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3 text-sm"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate((api) => api.setWorldUpkeep(Number(value)));
      }}
    >
      <TextField
        label={t("Model calls a day for suggestions")}
        required
        pattern="[0-9]{1,5}"
        title={t("A whole number; 0 is off")}
        value={value}
        onChange={setCalls}
      />
      <p className="text-muted-foreground">
        {t(
          "0 is off. {count} is enough for most workspaces. A model only suggests; a person decides, but for what you let SCF accept below. What an agent asks SCF to remember counts too.",
          { count: SUGGESTED_CALLS },
        )}
      </p>
      {save.isError ? (
        <p role="alert" className="text-destructive">
          {errorDetail(save.error)}
        </p>
      ) : null}
      <div className="flex items-center gap-3">
        <Button type="submit" size="sm" disabled={save.isPending}>
          {t("Save")}
        </Button>
        <span role="status" className="text-muted-foreground">
          {save.isSuccess ? t("Saved") : null}
        </span>
      </div>
    </form>
  );
}
