import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ScfApiClient } from "@/lib/api/client";
import type { ChatConversationDetail, ChatMessage, ChatSource } from "@/lib/api/types";
import { seriousAxeViolations } from "@/lib/test-axe";

import { ChatView } from "./chat-view";

const address = vi.hoisted(() => ({ params: new URLSearchParams(), replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: address.replace }),
  useSearchParams: () => address.params,
}));

const fact: ChatSource = {
  number: 1,
  kind: "fact",
  id: "f1",
  source: "knowledge:s1/notes/apollo.md",
  text: "Apollo is led by Ana",
  quote: "Ana leads Apollo",
  document_id: "d1",
  labels: ["plan"],
  subject_id: "e1",
  valid_from: "2026-03",
  valid_to: null,
  recorded_at: null,
  path: null,
  start_line: null,
  end_line: null,
  at: null,
  as_of: null,
};
const passage: ChatSource = {
  ...fact,
  number: 2,
  kind: "passage",
  id: "p1",
  text: '<img src="x"> [read me](https://example.com)',
  quote: null,
  document_id: null,
  labels: [],
  subject_id: null,
  valid_from: null,
  path: "rollout.md",
  start_line: 3,
  end_line: 4,
};

function message(over: Partial<ChatMessage>): ChatMessage {
  return {
    id: "m",
    role: "user",
    text: "",
    sources: [],
    at: null,
    as_of: null,
    status: "done",
    error: null,
    set_at: null,
    set_as_of: null,
    retry_of: null,
    cost_usd: "0",
    created_at: "2026-12-22T10:00:00Z",
    ...over,
  };
}

const saved: ChatMessage[] = [
  message({ id: "q1", text: "Who leads Apollo?" }),
  message({
    id: "a1",
    role: "assistant",
    text: "Ana leads it [1]. See https://example.com [2].",
    sources: [fact, passage],
    at: "2026-03-14T12:00:00Z",
  }),
];

/** A server that holds one conversation, and answers a question with what the test sends. */
function server(messages: ChatMessage[] = [], role = "member") {
  const conversation: ChatConversationDetail = {
    id: "c1",
    title: "Apollo",
    created_at: "2026-12-22T10:00:00Z",
    last_asked_at: "2026-12-22T10:00:00Z",
    messages,
  };
  const asked: unknown[] = [];
  const signals: AbortSignal[] = [];
  let stream: ReadableStreamDefaultController<Uint8Array>;
  let deleted = false;
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input));
    const route = `${init?.method ?? "GET"} ${pathname}`;
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    switch (route) {
      case "GET /auth/me":
        return json({ user_id: "u", workspace_id: "w", role });
      case "GET /world/conversations":
        return json({ items: deleted ? [] : [conversation], total: deleted ? 0 : 1 });
      case "POST /world/conversations":
        return json(conversation, 201);
      case "GET /world/conversations/c1":
        return json(conversation);
      case "PATCH /world/conversations/c1":
        conversation.title = body.title;
        return json(conversation);
      case "DELETE /world/conversations/c1":
        deleted = true;
        return new Response(null, { status: 204 });
      case "GET /world/settings/chat":
        return json({ questions_per_day: 200 });
      case "PUT /world/settings/chat":
        return json(body);
      case "POST /world/chat": {
        asked.push(body);
        signals.push(init!.signal!);
        const answer = new ReadableStream<Uint8Array>({
          start(controller) {
            stream = controller;
            init!.signal!.addEventListener("abort", () =>
              controller.error(new DOMException("aborted", "AbortError")),
            );
          },
        });
        return new Response(answer);
      }
      default:
        throw new Error(`no route ${route}`);
    }
  });
  return {
    asked,
    signals,
    conversation,
    fetch,
    client: new ScfApiClient({ baseUrl: "http://api.test", fetch: fetch as typeof globalThis.fetch }),
    raw: (text: string) => stream.enqueue(new TextEncoder().encode(text)),
    send(name: string, data: unknown) {
      this.raw(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    },
    close: () => stream.close(),
    drop: () => stream.error(new TypeError("network error")),
  };
}

function show(client: ScfApiClient) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ChatView client={client} />
    </QueryClientProvider>,
  );
}

async function ask(question: string) {
  await userEvent.type(screen.getByLabelText("Your question"), `${question}{Enter}`);
}

/** The text of an answer, not what a screen reader is told. */
const ANSWER = { selector: "p[aria-busy]" };

beforeEach(() => {
  address.params = new URLSearchParams();
  address.replace.mockClear();
});

describe("ChatView", () => {
  it("shows the answer as it is written, and announces it once, when it is done", async () => {
    const api = server();
    show(api.client);
    await ask("Who leads Apollo?");
    await waitFor(() => expect(api.asked).toHaveLength(1));
    expect(api.asked[0]).toEqual({ conversation_id: "c1", question: "Who leads Apollo?" });
    expect(address.replace).toHaveBeenCalledWith("/chat?c=c1", { scroll: false });

    api.send("started", { message_id: "a1" });
    api.send("step", { tool: "world_facts", error: null });
    api.send("sources", { items: [fact] });
    // Cut in the middle of an event, as a network does.
    api.raw('event: text\ndata: {"text": "Ana ');
    api.raw('leads it [1]. ", "sources": [1]}\n\n');
    expect(await screen.findByText(/Ana leads it/, ANSWER)).toBeVisible();
    expect(screen.getByText("Looked with world facts")).toBeVisible();
    expect(screen.getByText(/Ana leads it/, ANSWER).closest("[aria-live], [role=status]")).toBeNull();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();

    api.send("text", { text: "She is new. (no source)", sources: [] });
    api.send("done", { status: "done", at: null, as_of: null });
    api.close();
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "Answer: Ana leads it [1]. She is new. (no source)",
      ),
    );
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    expect(await seriousAxeViolations()).toEqual([]);
  });

  it("opens a source beside the answer, by keyboard, and goes back to its number", async () => {
    address.params = new URLSearchParams("c=c1");
    show(server(saved).client);
    const one = await screen.findByRole("button", { name: "Source 1" });
    one.focus();
    await userEvent.keyboard("{Enter}");

    const panel = screen.getByRole("complementary", { name: "Source" });
    expect(within(panel).getByRole("heading", { name: "Source 1" })).toHaveFocus();
    expect(within(panel).getByText("Ana leads Apollo").tagName).toBe("MARK");
    expect(within(panel).getByText("plan")).toBeVisible();
    expect(within(panel).getByRole("link", { name: /knowledge graph/ })).toHaveAttribute(
      "href",
      "/world?entity=e1",
    );
    expect(await seriousAxeViolations()).toEqual([]);
    await userEvent.keyboard("{Escape}");
    expect(one).toHaveFocus();

    await userEvent.click(screen.getByRole("button", { name: "Source 2" }));
    expect(screen.getByText("rollout.md, lines 3 to 4")).toBeVisible();
    // What a document says is text: no picture is loaded, and no link made.
    expect(screen.getByText(passage.text)).toBeVisible();
    expect(document.querySelector("img")).toBeNull();
    expect(document.querySelector('a[href*="example.com"]')).toBeNull();
  });

  it("shows the query and the rows of a database, as text", async () => {
    address.params = new URLSearchParams("c=c1");
    const rows: ChatSource = {
      ...passage,
      number: 1,
      kind: "rows",
      source: "Shop",
      path: null,
      text: "The first 2 rows; there are more",
      sql: 'SELECT "t0"."name" FROM "public"."orders" AS "t0" WHERE "t0"."state" = $1',
      parameters: ["open"],
      columns: ["public.orders.id", "public.orders.name"],
      rows: [
        ["1", '<img src="x">'],
        ["2", null],
      ],
    };
    show(server([saved[0]!, { ...saved[1]!, text: "Two are open [1].", sources: [rows] }]).client);
    await userEvent.click(await screen.findByRole("button", { name: "Source 1" }));
    const panel = within(screen.getByRole("complementary", { name: "Source" }));
    expect(panel.getByText("Shop")).toBeVisible();
    const table = panel.getByRole("table", { name: "The first 2 rows; there are more" });
    expect(
      within(table)
        .getAllByRole("row")
        .map((row) => row.textContent),
    ).toEqual(["public.orders.idpublic.orders.name", '1<img src="x">', "2empty"]);
    expect(document.querySelector("img")).toBeNull();
    expect(panel.getByText(/^SELECT/)).not.toBeVisible(); // Folded.
    await userEvent.click(panel.getByText("The query"));
    expect(panel.getByText(/^SELECT/)).toBeVisible();
    expect(panel.getByText("$1 = open")).toBeVisible();
    expect(await seriousAxeViolations()).toEqual([]);
  });

  it("stops the answer and keeps what was written", async () => {
    const api = server();
    show(api.client);
    await ask("Who?");
    await screen.findByRole("button", { name: "Stop" });
    api.send("started", { message_id: "a1" });
    api.send("sources", { items: [fact] });
    api.send("text", { text: "Ana leads it [1]. ", sources: [1] });
    await screen.findByText(/Ana leads it/, ANSWER);

    await userEvent.click(screen.getByRole("button", { name: "Stop" }));

    expect(api.signals[0].aborted).toBe(true);
    expect(await screen.findByText("Stopped. This answer isn't complete.")).toBeVisible();
    expect(screen.getByText(/Ana leads it/, ANSWER)).toBeVisible();
    expect(screen.getByLabelText("Your question")).toHaveFocus();
  });

  it("retries and keeps the first answer", async () => {
    address.params = new URLSearchParams("c=c1");
    const api = server(saved);
    show(api.client);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.asked).toEqual([{ conversation_id: "c1", retry_of: "a1" }]));
    api.send("started", { message_id: "a2" });
    api.send("text", { text: "It is Bo.", sources: [] });
    api.send("done", { status: "done", at: null, as_of: null });
    api.close();

    expect(await screen.findByText("It is Bo.", ANSWER)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Answer 1" }));
    expect(screen.getByText(/Ana leads it/, ANSWER)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Answer 2" }));
    expect(screen.getByText("It is Bo.", ANSWER)).toBeVisible();
    expect(screen.getAllByText("Who leads Apollo?")).toHaveLength(1);
  });

  it("retries a retry about the moment a person set, not one the model chose", async () => {
    address.params = new URLSearchParams("c=c1");
    const retried = { role: "assistant", retry_of: "a1", at: "2026-03-14T12:00:00Z" } as const;
    const api = server([...saved, message({ ...retried, id: "a2", text: "It is Bo." })]);
    const { unmount } = show(api.client);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.asked).toEqual([{ conversation_id: "c1", retry_of: "a1" }]));
    unmount();

    const set = { ...retried, id: "a2", text: "It is Bo.", set_at: "2026-03-14T12:00:00Z" };
    const other = server([...saved, message(set)]);
    show(other.client);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(other.asked).toEqual([
        { conversation_id: "c1", retry_of: "a1", at: "2026-03-14T12:00:00Z" },
      ]),
    );
  });

  it("keeps the text when the connection drops, and says so", async () => {
    const api = server();
    show(api.client);
    await ask("Who?");
    await waitFor(() => expect(api.asked).toHaveLength(1));
    api.send("started", { message_id: "a1" });
    api.send("text", { text: "Ana leads it. (no source) ", sources: [] });
    await screen.findByText(/Ana leads it/, ANSWER);
    // The server saved less than was seen: what was seen stays.
    api.conversation.messages = [
      message({ id: "q1", text: "Who?" }),
      message({ id: "a1", role: "assistant", status: "stopped" }),
    ];

    api.drop();

    expect(
      await screen.findByText("The connection was lost. This answer isn't complete."),
    ).toBeVisible();
    await waitFor(() => expect(screen.getAllByText("Who?")).toHaveLength(1));
    expect(screen.getByText(/Ana leads it/, ANSWER)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.asked[1]).toEqual({ conversation_id: "c1", retry_of: "a1" }));
  });

  it("shows the moment of an answer, and asks again about another", async () => {
    address.params = new URLSearchParams("c=c1");
    const api = server(saved);
    show(api.client);
    await userEvent.click(await screen.findByText(/^About .*14.* as known today/));
    const known = screen.getByLabelText("Known by");
    await userEvent.type(known, "2026-05-01T10:00");
    await userEvent.click(screen.getByRole("button", { name: "Ask again" }));

    await waitFor(() => expect(api.asked).toHaveLength(1));
    expect(api.asked[0]).toEqual({
      conversation_id: "c1",
      retry_of: "a1",
      at: "2026-03-14T12:00:00.000Z",
      as_of: new Date("2026-05-01T10:00").toISOString(),
    });
  });

  it("puts a refused question back, with the reason", async () => {
    const api = server();
    const answer = api.fetch.getMockImplementation()!;
    api.fetch.mockImplementation(async (input, init) =>
      String(input).endsWith("/world/chat")
        ? new Response(JSON.stringify({ detail: "It can ask again tomorrow." }), { status: 429 })
        : answer(input, init),
    );
    show(api.client);
    await ask("Who?");
    expect(await screen.findByRole("alert")).toHaveTextContent("It can ask again tomorrow.");
    expect(screen.getByLabelText("Your question")).toHaveValue("Who?");
  });

  it("lists, renames and deletes a conversation", async () => {
    const api = server(saved);
    show(api.client);
    const list = screen.getByRole("navigation", { name: "Conversations" });
    await userEvent.click(await within(list).findByRole("button", { name: "Apollo" }));
    await screen.findByText(/Ana leads it/, ANSWER);

    await userEvent.click(screen.getByRole("button", { name: "Rename" }));
    await userEvent.clear(screen.getByLabelText("Title"));
    await userEvent.type(screen.getByLabelText("Title"), "Apollo, March{Enter}");
    expect(await screen.findByRole("heading", { name: "Apollo, March" })).toBeVisible();
    expect(await within(list).findByRole("button", { name: "Apollo, March" })).toBeVisible();

    await userEvent.click(screen.getByRole("button", { name: /^Delete/ }));
    await userEvent.click(screen.getByRole("button", { name: /^Confirm delete/ }));
    await waitFor(() => expect(within(list).queryByText("Apollo, March")).toBeNull());
    expect(screen.queryByText(/Ana leads it/, ANSWER)).toBeNull();
  });

  it("lets only an admin set the daily number", async () => {
    const label = "Questions a day for the workspace (0 is off)";
    const { unmount } = show(server().client);
    await screen.findByRole("button", { name: "Apollo" });
    expect(screen.queryByLabelText(label)).toBeNull();
    unmount();

    const api = server([], "admin");
    show(api.client);
    const number = await screen.findByLabelText(label);
    await userEvent.clear(number);
    await userEvent.type(number, "50{Enter}");
    await waitFor(() =>
      expect(api.fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body).toBe(
        '{"questions_per_day":50}',
      ),
    );
  });
});
