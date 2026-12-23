"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { errorDetail } from "@/components/world/world-format";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type { ChatEvent, ChatMessage } from "@/lib/api/types";
import { t } from "@/lib/i18n";

export const chatKeys = {
  conversations: () => ["chat", "conversations"] as const,
  conversation: (id: string | null) => ["chat", "conversation", id] as const,
  settings: () => ["chat", "settings"] as const,
};

export interface AnswerShown extends Omit<ChatMessage, "status" | "id"> {
  /** Null until the server has said it. */
  id: string | null;
  /** `lost`: the connection went away before the answer was done. */
  status: ChatMessage["status"] | "lost";
}

/** The answer this page asked for, as far as it has arrived. */
export interface Live {
  conversationId: string;
  question: string;
  steps: { tool: string; error: string | null }[];
  answer: AnswerShown;
}

export interface Asked {
  conversationId: string | null;
  question: string;
  retryOf?: string;
  at?: string;
  asOf?: string;
}

const lost = () => t("The connection was lost. This answer isn't complete.");

function applied(live: Live, event: ChatEvent): Live {
  const { answer } = live;
  switch (event.name) {
    case "started":
      return { ...live, answer: { ...answer, id: event.data.message_id } };
    case "step":
      return { ...live, steps: [...live.steps, event.data] };
    case "sources":
      return { ...live, answer: { ...answer, sources: [...answer.sources, ...event.data.items] } };
    case "text":
      return { ...live, answer: { ...answer, text: answer.text + event.data.text } };
    case "done":
      return { ...live, answer: { ...answer, ...event.data } };
    case "error":
      return { ...live, answer: { ...answer, status: "failed", error: event.data.message } };
    default:
      return live;
  }
}

/** Ask one question at a time, and hold what has arrived of its answer. */
export function useAnswer(client: ScfApiClient) {
  const queryClient = useQueryClient();
  const [live, setLive] = useState<Live | null>(null);
  const [refused, setRefused] = useState<string | null>(null);
  const running = useRef<AbortController | null>(null);

  useEffect(() => () => running.current?.abort(), []);

  /** The answer once it has ended, or null when the question was refused. */
  const ask = async (asked: Asked, onConversation: (id: string) => void): Promise<AnswerShown | null> => {
    if (running.current) return null;
    const stop = new AbortController();
    running.current = stop;
    setRefused(null);
    // An object, so that TypeScript sees that `show` changes it.
    const shown: { live: Live | null } = { live: null };
    const show = (next: Live) => {
      shown.live = next;
      setLive(next);
    };
    const end = (status: AnswerShown["status"], error: string | null): AnswerShown | null => {
      if (!shown.live) return null;
      show({ ...shown.live, answer: { ...shown.live.answer, status, error } });
      return shown.live.answer;
    };
    try {
      let { conversationId } = asked;
      if (conversationId === null) {
        conversationId = (await client.createConversation()).id;
        onConversation(conversationId);
      }
      show({
        conversationId,
        question: asked.question,
        steps: [],
        answer: {
          id: null,
          role: "assistant",
          text: "",
          sources: [],
          at: asked.at ?? null,
          as_of: asked.asOf ?? null,
          set_at: asked.at ?? null,
          set_as_of: asked.asOf ?? null,
          status: "running",
          error: null,
          retry_of: asked.retryOf ?? null,
          cost_usd: "0",
          created_at: new Date().toISOString(),
        },
      });
      const events = client.askChat(
        {
          conversation_id: conversationId,
          ...(asked.retryOf ? { retry_of: asked.retryOf } : { question: asked.question }),
          at: asked.at,
          as_of: asked.asOf,
        },
        stop.signal,
      );
      for await (const event of events) {
        if (shown.live) show(applied(shown.live, event));
      }
      if (shown.live?.answer.status !== "running") return shown.live?.answer ?? null;
      return end("lost", lost());
    } catch (error) {
      if (stop.signal.aborted) return end("stopped", null);
      if (shown.live && !(error instanceof ApiError)) return end("lost", lost());
      setLive(null);
      setRefused(errorDetail(error));
      return null;
    } finally {
      running.current = null;
      void queryClient.invalidateQueries({ queryKey: ["chat"] });
    }
  };

  return { live, refused, ask, stop: () => running.current?.abort() };
}
