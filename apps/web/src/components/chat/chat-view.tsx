"use client";

/**
 * Chat (`/chat`, #774): the caller's own conversations at the left, the answers in
 * the middle, and an opened source at the right. Nobody else sees a conversation.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { MessagesSquare } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/ui/confirm-button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Loading, Skeleton } from "@/components/ui/skeleton";
import { errorDetail } from "@/components/world/world-format";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { ChatConversationDetail, ChatMessage, ChatSource } from "@/lib/api/types";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { ChatAnswer, FIELD, type Moment } from "./chat-answer";
import { ChatSourcePanel } from "./chat-source";
import { chatKeys, useAnswer, type AnswerShown, type Live } from "./use-answer";

const untitled = () => t("New conversation");

/** A question with every answer it was given. */
interface Turn {
  key: string;
  question: string;
  answers: AnswerShown[];
}

function turnsOf(messages: ChatMessage[], live: Live | null): Turn[] {
  const turns: Turn[] = [];
  const byAnswer = new Map<string, Turn>();
  for (const message of messages) {
    if (message.role === "user") {
      turns.push({
        key: message.id,
        question: message.text,
        answers: [],
      });
      continue;
    }
    const turn = message.retry_of ? byAnswer.get(message.retry_of) : turns.at(-1);
    if (!turn) continue;
    byAnswer.set(message.id, turn);
    turn.answers.push(message);
  }
  if (live) {
    const { answer } = live;
    const known = answer.id ? byAnswer.get(answer.id) : undefined;
    if (known) {
      known.answers = known.answers.map((one) => (one.id === answer.id ? answer : one));
    } else if (answer.retry_of) {
      byAnswer.get(answer.retry_of)?.answers.push(answer);
    } else {
      turns.push({
        key: "live",
        question: live.question,
        answers: [answer],
      });
    }
  }
  return turns;
}

export function ChatView({ client = apiClient }: { client?: ScfApiClient }) {
  const router = useRouter();
  const inAddress = useSearchParams()?.get("c") ?? null;
  // The one picked here, else the one in the address.
  const [picked, setPicked] = useState<string | null | undefined>(undefined);
  const id = picked === undefined ? inAddress : picked;
  const [question, setQuestion] = useState("");
  const [opened, setOpened] = useState<{ source: ChatSource; from: HTMLElement } | null>(null);
  const [announced, setAnnounced] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const boxId = useId();

  const { live, refused, ask, stop } = useAnswer(client);
  const isAdmin = useCurrentUser(client).data?.role === "admin";
  const conversation = useQuery({
    queryKey: chatKeys.conversation(id),
    queryFn: () => client.getConversation(id ?? ""),
    enabled: id !== null,
    // One that another tab asked for, or that the server is still closing.
    refetchInterval: (query) =>
      query.state.data?.messages.some((message) => message.status === "running") ? 2000 : false,
  });

  const open = (next: string | null) => {
    setPicked(next);
    setOpened(null);
    router.replace(next ? `/chat?c=${encodeURIComponent(next)}` : "/chat", { scroll: false });
  };

  const busy = live?.answer.status === "running";
  const messages = conversation.data?.messages ?? [];
  // What the server saved takes over once it is final; a lost answer stays as it was seen.
  const saved = messages.some(
    (message) => message.id === live?.answer.id && message.status !== "running",
  );
  const mine =
    live && live.conversationId === id && (busy || live.answer.status === "lost" || !saved)
      ? live
      : null;
  const turns = turnsOf(messages, mine);

  const send = async (asked: { question: string; retryOf?: string } & Moment) => {
    setAnnounced("");
    const isNew = asked.retryOf === undefined;
    if (isNew) setQuestion("");
    const answer = await ask({ conversationId: id, ...asked }, open);
    if (answer) {
      const unfinished = answer.status === "stopped" ? t("Stopped.") : (answer.error ?? "");
      setAnnounced(t("Answer: {text} {unfinished}", { text: answer.text, unfinished }).trim());
    } else if (isNew) {
      setQuestion(asked.question);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <h1 className="font-display text-2xl font-semibold tracking-tight text-foreground">{t("Chat")}</h1>
        <p className="text-sm text-muted-foreground">
          {t("Ask what SCF knows. Each claim has a number that opens its source. Only you see your conversations.")}
        </p>
      </div>
      <div
        className={cn(
          "grid items-start gap-6 lg:grid-cols-[14rem_minmax(0,1fr)]",
          opened && "xl:grid-cols-[14rem_minmax(0,1fr)_20rem]",
        )}
      >
        <div className="flex flex-col gap-4">
          <Conversations client={client} current={id} onOpen={open} />
          {isAdmin ? <DailyNumber client={client} /> : null}
        </div>

        <section aria-label={t("Conversation")} className="flex min-w-0 flex-col gap-4">
          {conversation.data ? (
            <Title
              key={conversation.data.id + conversation.data.title}
              conversation={conversation.data}
              client={client}
              onDeleted={() => open(null)}
            />
          ) : null}
          {conversation.isError ? (
            <ErrorState
              title={t("The conversation didn't load")}
              description={errorDetail(conversation.error)}
              onRetry={() => void conversation.refetch()}
            />
          ) : null}
          {id !== null && conversation.isPending && !mine ? (
            <Loading label={t("Loading conversation…")}>
              <Skeleton className="h-24 w-full" />
            </Loading>
          ) : null}
          {id === null && !mine ? (
            <EmptyState
              icon={<MessagesSquare aria-hidden className="h-5 w-5" />}
              title={t("Ask a question")}
              description={t("The answer comes from the facts and documents of this workspace.")}
            />
          ) : null}
          {turns.map((turn) => (
            <TurnView
              key={turn.answers[0]?.id ?? turn.key}
              turn={turn}
              steps={(answer) => (answer === mine?.answer ? mine.steps : [])}
              busy={busy}
              onOpen={(source, from) => setOpened({ source, from })}
              onAsk={(answer, moment) =>
                void send({
                  question: turn.question,
                  retryOf: turn.answers[0].id ?? answer.id ?? undefined,
                  ...moment,
                })
              }
            />
          ))}
          {refused ? (
            <p role="alert" className="text-sm text-danger">
              {refused}
            </p>
          ) : null}
          <form
            className="flex flex-col gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              if (question.trim() !== "" && !busy) void send({ question });
            }}
          >
            <label htmlFor={boxId} className="text-sm font-medium text-foreground">
              {t("Your question")}
            </label>
            <textarea
              id={boxId}
              ref={box}
              rows={3}
              maxLength={4000}
              value={question}
              onChange={(event) => setQuestion(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
              className={FIELD}
            />
            <div className="flex gap-2">
              <Button type="submit" disabled={busy || question.trim() === ""}>
                {t("Ask")}
              </Button>
              {busy ? (
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    stop();
                    box.current?.focus();
                  }}
                >
                  {t("Stop")}
                </Button>
              ) : null}
            </div>
          </form>
        </section>

        {opened ? (
          <ChatSourcePanel
            source={opened.source}
            onClose={() => {
              setOpened(null);
              opened.from.focus();
            }}
          />
        ) : null}
      </div>
      <p role="status" className="sr-only">
        {announced}
      </p>
    </div>
  );
}

function TurnView({
  turn,
  steps,
  busy,
  onOpen,
  onAsk,
}: {
  turn: Turn;
  steps: (answer: AnswerShown) => Live["steps"];
  busy: boolean;
  onOpen: (source: ChatSource, from: HTMLElement) => void;
  onAsk: (answer: AnswerShown, moment: Moment) => void;
}) {
  // The last answer, until an earlier one is picked; a new answer shows itself again.
  const count = turn.answers.length;
  const [pick, setPick] = useState({ index: 0, of: 0 });
  const index = pick.of === count ? pick.index : count - 1;
  const answer = turn.answers[index];
  return (
    <article aria-label={turn.question} className="flex flex-col gap-2">
      <p className="self-end whitespace-pre-wrap break-words rounded-lg bg-secondary px-4 py-2 text-sm text-secondary-foreground">
        {turn.question}
      </p>
      {count > 1 ? (
        <div role="group" aria-label={t("Answers")} className="flex gap-1">
          {turn.answers.map((one, number) => (
            <Button
              key={one.id ?? "live"}
              type="button"
              size="sm"
              variant={number === index ? "secondary" : "ghost"}
              aria-pressed={number === index}
              onClick={() => setPick({ index: number, of: count })}
            >
              {t("Answer {number}", { number: number + 1 })}
            </Button>
          ))}
        </div>
      ) : null}
      {answer ? (
        <ChatAnswer
          key={answer.id ?? "live"}
          answer={answer}
          steps={steps(answer)}
          busy={busy}
          onOpen={onOpen}
          onRetry={() =>
            // Again as it was asked: about the moment the person set for it, if they set one.
            onAsk(answer, { at: answer.set_at ?? undefined, asOf: answer.set_as_of ?? undefined })
          }
          onMove={(moment) => onAsk(answer, moment)}
        />
      ) : null}
    </article>
  );
}

function Conversations({
  client,
  current,
  onOpen,
}: {
  client: ScfApiClient;
  current: string | null;
  onOpen: (id: string | null) => void;
}) {
  const list = useQuery({
    queryKey: chatKeys.conversations(),
    queryFn: () => client.listConversations(),
  });
  return (
    <nav aria-label={t("Conversations")} className="flex flex-col gap-2">
      <Button type="button" variant="outline" size="sm" onClick={() => onOpen(null)}>
        {untitled()}
      </Button>
      {list.isError ? (
        <p role="alert" className="text-sm text-danger">
          {errorDetail(list.error)}
        </p>
      ) : null}
      <ul className="flex max-h-96 flex-col gap-1 overflow-y-auto">
        {list.data?.items.map(({ id, title }) => (
          <li key={id}>
            <button
              type="button"
              aria-current={id === current ? "true" : undefined}
              onClick={() => onOpen(id)}
              className={cn(
                "w-full truncate rounded-md px-2 py-1 text-left text-sm hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                id === current ? "bg-secondary text-secondary-foreground" : "text-foreground",
              )}
            >
              {title || untitled()}
            </button>
          </li>
        ))}
      </ul>
      {list.data && list.data.total > list.data.items.length ? (
        <p className="text-xs text-muted-foreground">
          {t(
            "The last {count} of {total} are listed.",
            { count: list.data.items.length, total: list.data.total },
          )}
        </p>
      ) : null}
    </nav>
  );
}

function Title({
  conversation,
  client,
  onDeleted,
}: {
  conversation: ChatConversationDetail;
  client: ScfApiClient;
  onDeleted: () => void;
}) {
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState<string | null>(null);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["chat"] });
  const rename = useMutation({
    mutationFn: (title: string) => client.renameConversation(conversation.id, title),
    onSuccess: async () => {
      await refresh();
      setTyped(null);
    },
  });
  const remove = useMutation({
    mutationFn: () => client.deleteConversation(conversation.id),
    onSuccess: () => {
      onDeleted();
      queryClient.removeQueries({ queryKey: chatKeys.conversation(conversation.id) });
      return queryClient.invalidateQueries({ queryKey: chatKeys.conversations() });
    },
  });
  const title = conversation.title || untitled();
  const error = rename.error ?? remove.error;
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {typed === null ? (
          <h2 className="min-w-0 break-words text-lg font-semibold text-foreground">{title}</h2>
        ) : (
          <form
            className="flex flex-1 gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              rename.mutate(typed);
            }}
          >
            <input
              aria-label={t("Title")}
              autoFocus
              required
              maxLength={200}
              value={typed}
              onChange={(event) => setTyped(event.target.value)}
              className={cn(FIELD, "flex-1")}
            />
            <Button type="submit" size="sm" disabled={typed.trim() === "" || rename.isPending}>
              {t("Save")}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setTyped(null)}>
              {t("Cancel")}
            </Button>
          </form>
        )}
        {typed === null ? (
          <span className="flex gap-1">
            <Button type="button" variant="ghost" size="sm" onClick={() => setTyped(title)}>
              {t("Rename")}
            </Button>
            <ConfirmButton
              label={t("Delete")}
              name={title}
              pending={remove.isPending}
              onConfirm={() => remove.mutate()}
            />
          </span>
        ) : null}
      </div>
      {error ? (
        <p role="alert" className="text-sm text-danger">
          {errorDetail(error)}
        </p>
      ) : null}
    </div>
  );
}

/** How many questions the workspace may ask in a day (admins). */
function DailyNumber({ client }: { client: ScfApiClient }) {
  const id = useId();
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState<string | null>(null);
  const settings = useQuery({
    queryKey: chatKeys.settings(),
    queryFn: () => client.getChatSettings(),
  });
  const save = useMutation({
    mutationFn: (questions_per_day: number) => client.setChatSettings({ questions_per_day }),
    onSuccess: (saved) => {
      queryClient.setQueryData(chatKeys.settings(), saved);
      setTyped(null);
    },
  });
  if (!settings.data) return null;
  return (
    <form
      className="flex flex-col gap-1 text-xs text-muted-foreground"
      onSubmit={(event) => {
        event.preventDefault();
        if (typed !== null) save.mutate(Number(typed));
      }}
    >
      <label htmlFor={id}>{t("Questions a day for the workspace (0 is off)")}</label>
      <div className="flex gap-2">
        <input
          id={id}
          type="number"
          min={0}
          max={10000}
          required
          value={typed ?? String(settings.data.questions_per_day)}
          onChange={(event) => setTyped(event.target.value)}
          className={cn(FIELD, "w-24")}
        />
        {typed !== null ? (
          <Button type="submit" size="sm" variant="outline" disabled={save.isPending}>
            {t("Save")}
          </Button>
        ) : null}
      </div>
      {save.isError ? (
        <p role="alert" className="text-danger">
          {errorDetail(save.error)}
        </p>
      ) : null}
    </form>
  );
}
