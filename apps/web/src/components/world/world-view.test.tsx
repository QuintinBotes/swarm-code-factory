import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, ScfApiClient } from "@/lib/api/client";
import type {
  ConflictOut,
  EntityOut,
  EntityProfileOut,
  FactOut,
  ProposalOut,
  WorldAutoAcceptOut,
  WorldClassOut,
  WorldMergeOut,
  WorldRelationOut,
} from "@/lib/api/types";
import { seriousAxeViolations } from "@/lib/test-axe";

import { DocumentView } from "./document-view";
import { JobsView } from "./jobs-view";
import { formatValidBound } from "./world-format";
import { WorldView } from "./world-view";

let mockSearchParams = new URLSearchParams();
const mockReplace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mockReplace, push: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => mockSearchParams,
}));

function entity(id: string, label: string, type = "person"): EntityOut {
  return {
    id,
    label,
    type_key: type,
    type_source: "asserted",
    described: false,
    described_in: null,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function fact(over: Partial<FactOut> = {}): FactOut {
  return {
    id: "f1",
    subject_id: "e1",
    phrase: "worked on",
    predicate_key: "worked_on",
    object_id: "e2",
    value: null,
    layer: "asserted",
    mood: null,
    qualifiers: {},
    confidence: 0.92,
    effective_confidence: 0.92,
    valid_from: "1843-01-01T00:00:00Z",
    valid_from_precision: "year",
    valid_to: null,
    valid_to_precision: "unknown",
    known_on: null,
    known_on_precision: "unknown",
    end_derived: false,
    end_after_period: false,
    source_kind: "agent",
    actor: "agent-1",
    proposal_id: null,
    supersedes_id: null,
    recorded_at: "2026-01-02T00:00:00Z",
    invalidated_at: null,
    invalidated_reason: null,
    evidence: [
      {
        id: "ev1",
        source_ref: "doc:memoir",
        chunk_index: 0,
        quote: "Ada translated the memoir",
        start_offset: 0,
        end_offset: 24,
        doc_time: null,
      },
    ],
    why: null,
    ...over,
  };
}

/** A thing as a profile lists the ones its facts lead to. */
function neighbour({ id, label, type_key }: EntityOut) {
  return { [id]: { id, label, type_key } };
}

const ada = entity("e1", "Ada Lovelace");
const engine = entity("e2", "Analytical Engine", "machine");
const babbage = entity("e3", "Charles Babbage");

function profileFor(id: string): EntityProfileOut {
  if (id === "e1") {
    return {
      entity: ada,
      resolved_id: "e1",
      names: ["Ada Lovelace", "Augusta Ada King"],
      facts: [
        fact(),
        fact({
          id: "f2",
          phrase: "born in",
          predicate_key: "born_in",
          object_id: null,
          value: "London",
          valid_from: "1815-12-10T00:00:00Z",
          valid_from_precision: "day",
          evidence: [],
        }),
      ],
      object_of: [
        fact({
          id: "f3",
          subject_id: "e3",
          phrase: "collaborated with",
          predicate_key: "collaborated_with",
          object_id: "e1",
          evidence: [],
        }),
      ],
      neighbours: { ...neighbour(engine), ...neighbour(babbage) },
      unknown: [],
    };
  }
  if (id === "e2") {
    return {
      entity: engine,
      resolved_id: "e2",
      names: ["Analytical Engine"],
      facts: [],
      object_of: [fact()],
      neighbours: neighbour(ada),
      unknown: [],
    };
  }
  if (id === "e3") {
    return {
      entity: babbage,
      resolved_id: "e3",
      names: ["Charles Babbage"],
      facts: [
        fact({
          id: "f3",
          subject_id: "e3",
          phrase: "collaborated with",
          predicate_key: "collaborated_with",
          object_id: "e1",
          evidence: [],
        }),
      ],
      object_of: [],
      neighbours: neighbour(ada),
      unknown: [],
    };
  }
  throw new ApiError(404, "GET /world/entities failed with 404", {
    detail: "entity not found",
  });
}

const proposal: ProposalOut = {
  id: "p1",
  kind: "fact",
  payload: {
    subject: "Ada Lovelace",
    phrase: "wrote",
    predicate_key: "wrote",
    object: "Notes on the Analytical Engine",
    valid_from: "1843",
  },
  status: "proposed",
  proposer_kind: "agent",
  proposer: "agent-1",
  proposer_name: null,
  rationale: "Found in the memoir translation.",
  gate: {},
  opinion: { verdict: null, confidence: null, reason: "" },
  decided_by: null,
  decided_by_name: null,
  decided_at: null,
  decision_reason: null,
  fact_id: null,
  created_at: "2026-01-03T00:00:00Z",
};

const conflict: ConflictOut = {
  key: "k1",
  kind: "functional_overlap",
  predicate_key: "born_in",
  subject_id: "e1",
  object_id: null,
  fact_ids: ["f2", "f4"],
  facts: [
    { fact_id: "f2", subject_id: "e1", text: "Ada Lovelace born in London" },
    { fact_id: "f4", subject_id: "e3", text: "Charles Babbage born in York" },
  ],
  detail: "Two different birthplaces are asserted.",
};

type MockClient = Record<string, ReturnType<typeof vi.fn>>;

function makeClient(overrides: MockClient = {}): ScfApiClient {
  return {
    baseUrl: "http://api.test",
    worldExportUrl: ScfApiClient.prototype.worldExportUrl,
    me: vi.fn(() =>
      Promise.resolve({ user_id: "u", workspace_id: "w", role: "member" }),
    ),
    listWorldEntities: vi.fn(() =>
      Promise.resolve({ items: [ada, engine, babbage], limit: 50, offset: 0 }),
    ),
    getWorldEntity: vi.fn((id: string) => Promise.resolve(profileFor(id))),
    getWorldEntityChanges: vi.fn(() =>
      Promise.resolve({
        items: [
          {
            kind: "asserted",
            fact_id: "f1",
            occurred_at: "2026-01-02T00:00:00Z",
            reason: null,
            old_value: null,
            new_value: "Analytical Engine",
            fact: fact(),
          },
          {
            kind: "invalidated",
            fact_id: "f9",
            occurred_at: "2026-01-04T00:00:00Z",
            reason: "superseded by a corrected fact",
            old_value: "Bath",
            new_value: "London",
            fact: fact({ id: "f9", phrase: "born in" }),
          },
        ],
      }),
    ),
    listWorldConflicts: vi.fn(() => Promise.resolve({ items: [conflict] })),
    listWorldProposals: vi.fn(() => Promise.resolve({ items: [proposal] })),
    decideWorldProposal: vi.fn(() =>
      Promise.resolve({
        proposal: { ...proposal, status: "accepted" },
        fact: null,
      }),
    ),
    ...overrides,
  } as unknown as ScfApiClient;
}

function renderView(client: ScfApiClient, view?: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return render(view ?? <WorldView client={client} />, { wrapper });
}

async function selectAda(client: ScfApiClient) {
  const utils = renderView(client);
  fireEvent.click(await screen.findByRole("button", { name: /Ada Lovelace/ }));
  await screen.findByRole("heading", { name: "Ada Lovelace" });
  return utils;
}

describe("WorldView", () => {
  it("search → select renders profile facts, evidence and neighbour nodes", async () => {
    const client = makeClient();
    const { container } = await selectAda(client);

    // Facts with precision-aware valid time and provenance.
    expect(screen.getAllByText("worked on").length).toBeGreaterThan(0);
    expect(screen.getAllByText("1843 – open").length).toBeGreaterThan(0);
    expect(screen.getByText("1815-12-10 – open")).toBeInTheDocument();
    expect(screen.getByText("London")).toBeInTheDocument();
    expect(screen.getAllByText("92%").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/agent · agent-1/).length).toBeGreaterThan(0);
    expect(screen.getByText(/Augusta Ada King/)).toBeInTheDocument();

    // Neighbour nodes (outgoing object + incoming subject) with labels.
    expect(
      container.querySelector('g[aria-label="Focus Analytical Engine"]'),
    ).not.toBeNull();
    expect(
      container.querySelector('g[aria-label="Focus Charles Babbage"]'),
    ).not.toBeNull();
    expect(
      screen.getByRole("heading", { name: "Connections" }),
    ).toBeInTheDocument();

    // Evidence expands to its quote and source.
    fireEvent.click(
      screen.getByRole("button", { name: /Evidence for worked on/ }),
    );
    expect(
      await screen.findByText(/Ada translated the memoir/),
    ).toBeInTheDocument();
    expect(screen.getByText("doc:memoir")).toBeInTheDocument();

    // Change timeline.
    expect(
      await screen.findByText("superseded by a corrected fact"),
    ).toBeInTheDocument();
    expect(screen.getByText("born in: Bath → London")).toBeInTheDocument();

    expect(client.getWorldEntity).toHaveBeenCalledWith(
      "e1",
      expect.objectContaining({}),
    );
  });

  it("shows when a fact was known true as different from since when it holds", async () => {
    const known = {
      valid_from: null,
      valid_from_precision: "unknown" as const,
      known_on: "2026-04-14T00:00:00Z",
      known_on_precision: "day" as const,
    };
    await selectAda(
      makeClient({
        getWorldEntity: vi.fn(() =>
          Promise.resolve({
            ...profileFor("e1"),
            facts: [fact(), fact({ id: "f5", ...known })],
            unknown: [
              fact({
                id: "f6",
                ...known,
                known_on: "2026-04-13T00:00:00Z",
                known_on_precision: "week",
              }),
            ],
          }),
        ),
      }),
    );
    expect(screen.getAllByText("1843 – open").length).toBeGreaterThan(0);
    expect(screen.getByText("known true on 2026-04-14")).toBeInTheDocument();
    const later = screen
      .getByRole("heading", { name: "Not known for this time" })
      .closest("section")!;
    expect(
      within(later).getByText(
        "Ada Lovelace worked on Analytical Engine, known true on 2026-W16",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["2026-04-01", "quarter", "2026-Q2"],
    ["2026-04-13", "week", "2026-W16"],
    ["2024-12-30", "week", "2025-W01"],
    ["2020-12-28", "week", "2020-W53"],
  ] as const)("formats %s to the %s as %s", (day, precision, text) => {
    expect(formatValidBound(`${day}T00:00:00Z`, precision)).toBe(text);
  });

  it("says in words that a fact is a plan or a requirement", async () => {
    const client = makeClient({
      getWorldEntity: vi.fn(() =>
        Promise.resolve({
          ...profileFor("e1"),
          facts: [fact({ mood: "plan" })],
          object_of: [
            fact({
              id: "f3",
              subject_id: "e3",
              object_id: "e1",
              phrase: "collaborated with",
              mood: "requirement",
            }),
          ],
        }),
      ),
    });
    await selectAda(client);

    expect(
      screen.getByRole("cell", { name: "plan: worked on" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("cell", { name: "requirement: collaborated with" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Ada Lovelace — plan: worked on →/ }),
    ).toBeInTheDocument();
  });

  it("shows a document's own words under the relation they were linked to", async () => {
    const client = makeClient({
      getWorldEntity: vi.fn((id: string) =>
        Promise.resolve({
          ...profileFor(id),
          facts: [fact({ words: ["was busy with"] })],
        }),
      ),
    });
    await selectAda(client);
    const words = screen.getByText("“was busy with”");
    expect(words.closest("td")).toHaveTextContent(/^worked on/);
  });

  it("marks worked-out and disputed facts, and leads to why", async () => {
    const client = makeClient({
      getWorldEntity: vi.fn((id: string) =>
        Promise.resolve(
          id !== "e1"
            ? profileFor(id)
            : {
                ...profileFor("e1"),
                facts: [
                  fact({
                    layer: "derived",
                    evidence: [],
                    qualifiers: { role: "translator", hours: 3 },
                    confidence: 0.92,
                    effective_confidence: 0.6,
                    why: {
                      rule: "transitive",
                      premises: [
                        {
                          fact_id: "f2",
                          subject_id: "e1",
                          text: "Ada Lovelace lived in London",
                        },
                      ],
                    },
                  }),
                  ...profileFor("e1").facts.slice(1),
                ],
              },
        ),
      ),
    });
    await selectAda(client);

    // In the table and in the graph's list, in words.
    const row = screen
      .getByRole("cell", { name: "worked out: worked on" })
      .closest("tr") as HTMLElement;
    expect(
      screen.getByRole("button", {
        name: /Ada Lovelace — worked out: worked on →/,
      }),
    ).toBeInTheDocument();
    const disputed = (
      await screen.findByRole("cell", { name: "disputed: born in" })
    ).closest("tr") as HTMLElement;

    // The confidence now and as recorded, and the extra detail.
    expect(within(row).getByText("60%")).toBeInTheDocument();
    expect(within(row).getByText("92% when recorded")).toBeInTheDocument();
    expect(within(row).getByText("role: translator")).toBeInTheDocument();
    expect(within(row).getByText("hours: 3")).toBeInTheDocument();
    expect(within(disputed).getByText("92%")).toBeInTheDocument();
    expect(within(disputed).queryByText(/when recorded/)).toBeNull();

    // Why it was worked out leads to the fact it follows from.
    fireEvent.click(
      within(row).getByRole("button", { name: "Why worked out: worked on" }),
    );
    expect(
      screen.getByText(/because the relation carries on from thing to thing/),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Ada Lovelace lived in London" }),
    );
    expect(disputed).toHaveFocus();

    // What it disagrees with is about something else, so that opens.
    fireEvent.click(
      within(disputed).getByRole("button", {
        name: "Charles Babbage born in York",
      }),
    );
    expect(
      await screen.findByRole("heading", { name: "Charles Babbage" }),
    ).toBeInTheDocument();
  });

  it("steps out from a neighbour, and says how many more there are", async () => {
    const others = Array.from({ length: 10 }, (_, index) =>
      entity(`o${index}`, `Other ${index}`),
    );
    const client = makeClient({
      getWorldEntity: vi.fn((id: string) => {
        const other = others.find((one) => one.id === id);
        if (other) {
          return Promise.resolve({
            ...profileFor("e2"),
            entity: other,
            object_of: [],
          });
        }
        if (id !== "e2") {
          return Promise.resolve(profileFor(id));
        }
        return Promise.resolve({
          ...profileFor("e2"),
          facts: others.map((one) =>
            fact({ id: `f-${one.id}`, subject_id: "e2", object_id: one.id }),
          ),
          neighbours: Object.assign(neighbour(ada), ...others.map(neighbour)),
        });
      }),
    });
    const { container } = await selectAda(client);
    const node = (label: string) =>
      container.querySelector(`g[aria-label="${label}"]`);

    const more = await screen.findByLabelText(
      "Show 10 more from Analytical Engine",
    );
    expect(node("Focus Other 0")).toBeNull();
    fireEvent.keyDown(more, { key: "Enter" });

    // Eight of them, and the way back to Ada is not drawn twice.
    await waitFor(() => expect(node("Focus Other 7")).not.toBeNull());
    expect(node("Focus Other 8")).toBeNull();
    expect(
      screen.getByText("Not drawn: 2 more from Analytical Engine"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Show .* more/)).toBeNull();
    expect(
      screen.getByRole("button", {
        name: /Analytical Engine — worked on → Other 0/,
      }),
    ).toBeInTheDocument();

    // Another focus starts afresh.
    fireEvent.click(node("Focus Charles Babbage") as Element);
    await screen.findByRole("heading", { name: "Charles Babbage" });
    expect(node("Focus Other 0")).toBeNull();
  });

  it("lists what was thrown out, a page at a time", async () => {
    const drop = {
      id: "d1",
      source_ref: "doc:memoir",
      reason: "quote_not_in_chunk",
      text: "Ada flew to the moon",
      statement: "Ada Lovelace flew to Moon",
      created_at: "2026-01-05T00:00:00Z",
    };
    const listWorldDrops = vi
      .fn()
      .mockResolvedValueOnce({ items: [drop], next_cursor: 50 })
      .mockResolvedValueOnce({
        items: [
          {
            ...drop,
            id: "d2",
            reason: "something_new",
            text: "cut off",
            statement: null,
          },
        ],
        next_cursor: null,
      });
    renderView(makeClient({ listWorldDrops }));

    fireEvent.click(screen.getByRole("tab", { name: "Thrown out" }));
    expect(
      await screen.findByText("Ada Lovelace flew to Moon"),
    ).toBeInTheDocument();
    expect(screen.getByText("“Ada flew to the moon”")).toBeInTheDocument();
    expect(
      screen.getByText("The document doesn't have these words."),
    ).toBeInTheDocument();
    expect(screen.getByText("doc:memoir")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("something_new")).toBeInTheDocument();
    expect(screen.getByText("“Ada flew to the moon”")).toBeInTheDocument();
    expect(listWorldDrops).toHaveBeenLastCalledWith({ offset: 50 });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("clicking a neighbour node refocuses on it and updates the URL", async () => {
    mockReplace.mockClear();
    const client = makeClient();
    const { container } = await selectAda(client);

    fireEvent.click(
      container.querySelector(
        'g[aria-label="Focus Analytical Engine"]',
      ) as Element,
    );

    expect(
      await screen.findByRole("heading", { name: "Analytical Engine" }),
    ).toBeInTheDocument();
    expect(client.getWorldEntity).toHaveBeenCalledWith(
      "e2",
      expect.objectContaining({}),
    );
    expect(mockReplace).toHaveBeenCalledWith("/world?entity=e2", {
      scroll: false,
    });
  });

  it("Enter on a focused neighbour node refocuses on it", async () => {
    const client = makeClient();
    const { container } = await selectAda(client);

    fireEvent.keyDown(
      container.querySelector(
        'g[aria-label="Focus Charles Babbage"]',
      ) as Element,
      { key: "Enter" },
    );

    expect(
      await screen.findByRole("heading", { name: "Charles Babbage" }),
    ).toBeInTheDocument();
  });

  it("focuses the entity named by ?entity= on load", async () => {
    mockSearchParams = new URLSearchParams("entity=e1");
    try {
      const client = makeClient();
      renderView(client);
      expect(
        await screen.findByRole("heading", { name: "Ada Lovelace" }),
      ).toBeInTheDocument();
      expect(client.getWorldEntity).toHaveBeenCalledWith(
        "e1",
        expect.objectContaining({}),
      );
    } finally {
      mockSearchParams = new URLSearchParams();
    }
  });

  it("passes ISO at and as_of from the time-travel inputs to search and profile", async () => {
    const client = makeClient();
    const listWorldEntities = client.listWorldEntities as ReturnType<
      typeof vi.fn
    >;
    const listWorldConflicts = client.listWorldConflicts as ReturnType<
      typeof vi.fn
    >;
    renderView(client);

    fireEvent.change(screen.getByLabelText("World time (at)"), {
      target: { value: "1843-06-01T00:00" },
    });
    fireEvent.change(screen.getByLabelText("Known as of (as_of)"), {
      target: { value: "2020-01-02T03:04" },
    });

    const at = new Date("1843-06-01T00:00").toISOString();
    const asOf = new Date("2020-01-02T03:04").toISOString();
    await waitFor(() =>
      expect(listWorldEntities).toHaveBeenCalledWith(
        expect.objectContaining({ at, as_of: asOf }),
      ),
    );
    // Conflicts receive `at` only.
    expect(listWorldConflicts).toHaveBeenCalledWith({ at });

    fireEvent.click(
      await screen.findByRole("button", { name: /Ada Lovelace/ }),
    );
    await waitFor(() =>
      expect(client.getWorldEntity).toHaveBeenCalledWith("e1", {
        at,
        as_of: asOf,
      }),
    );

    // "Now" clears both clocks.
    fireEvent.click(screen.getByRole("button", { name: "Now" }));
    await waitFor(() =>
      expect(listWorldEntities).toHaveBeenLastCalledWith(
        expect.objectContaining({ at: undefined, as_of: undefined }),
      ),
    );
  });

  it("debounces search input into the q parameter", async () => {
    const client = makeClient();
    const listWorldEntities = client.listWorldEntities as ReturnType<
      typeof vi.fn
    >;
    renderView(client);

    fireEvent.change(screen.getByLabelText("Search entities"), {
      target: { value: "ada" },
    });

    await waitFor(
      () =>
        expect(listWorldEntities).toHaveBeenCalledWith(
          expect.objectContaining({ q: "ada" }),
        ),
      { timeout: 2000 },
    );
  });

  it("shows conflicts and focuses a conflict's subject in Explore", async () => {
    const client = makeClient();
    renderView(client);

    fireEvent.click(screen.getByRole("tab", { name: "Conflicts" }));
    expect(
      await screen.findByText("Two different birthplaces are asserted."),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /Focus subject.*Ada Lovelace/ }),
    );

    expect(
      await screen.findByRole("heading", { name: "Ada Lovelace" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Explore" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("says what contradicts what, and dismisses it", async () => {
    const client = makeClient({
      dismissWorldConflict: vi.fn(() => Promise.resolve()),
    });
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Conflicts" }));
    expect(await screen.findByText("Two values at once")).toBeInTheDocument();
    expect(screen.getByText("Charles Babbage born in York")).toBeVisible();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Dismiss: Ada Lovelace born in London; Charles Babbage born in York",
      }),
    );
    await waitFor(() =>
      expect(client.dismissWorldConflict).toHaveBeenCalledWith("k1", {}),
    );
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Conflicts" })).toHaveFocus(),
    );
  });

  it("shows the fact and quotes of a suggestion to withdraw it", async () => {
    const client = makeClient({
      listWorldProposals: vi.fn(() =>
        Promise.resolve({
          items: [
            {
              ...proposal,
              kind: "withdraw",
              payload: {},
              rationale: "It says coffee.",
              about: { fact_id: "f1", subject_id: "e1", text: "Acme likes tea" },
              quotes: ["Acme likes coffee."],
            },
          ],
        }),
      ),
    });
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    expect(
      await screen.findByText(/Withdraw “Acme likes tea”/),
    ).toBeInTheDocument();
    expect(screen.getByText("Acme likes coffee.")).toBeInTheDocument();
    expect(screen.getByText("It says coffee.")).toBeInTheDocument();
  });

  it("shows two things that may be one side by side, and asks which", async () => {
    const thing = (id: string, label: string) => ({
      id,
      label,
      type_key: "firm",
      names: [`${label} Ltd`],
      facts: [
        { text: `${label} is in Oslo`, quotes: [`${label} sits in Oslo.`] },
      ],
    });
    const client = makeClient({
      listWorldProposals: vi.fn(() =>
        Promise.resolve({
          items: [
            {
              ...proposal,
              kind: "merge",
              payload: { survivor_id: "e1", merged_id: "e2", embedded: false },
              rationale: "Same initials and place.",
              quotes: ["Northwind Health, also known as NH."],
              things: [thing("e1", "Northwind Health"), thing("e2", "NH")],
            },
          ],
        }),
      ),
    });
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    expect(
      await screen.findByText(
        "Are “Northwind Health” and “NH” the same thing?",
      ),
    ).toBeInTheDocument();
    const nh = within(screen.getByRole("region", { name: "NH" }));
    expect(nh.getByText("NH is in Oslo")).toBeInTheDocument();
    expect(nh.getByText("NH sits in Oslo.")).toBeInTheDocument();
    expect(nh.getByText("Also NH Ltd")).toBeInTheDocument();
    expect(screen.getByText("Same initials and place.")).toBeInTheDocument();
    expect(
      screen.getByText("Northwind Health, also known as NH."),
    ).toBeInTheDocument();
    expect(screen.getByText(/Compared by name only/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Different" }));
    expect(client.decideWorldProposal).not.toHaveBeenCalled();
    expect(screen.getByText("Say why they are different.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Same" }));
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("p1", {
        accept: true,
      }),
    );
  });

  it("Accept posts {accept: true}", async () => {
    const client = makeClient();
    renderView(client);

    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    expect(
      await screen.findByText("Notes on the Analytical Engine"),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Accept" }));

    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("p1", {
        accept: true,
      }),
    );
  });

  it("says what SCF thought of a suggestion only after it was decided", async () => {
    const decided = {
      ...proposal,
      status: "accepted",
      opinion: { verdict: "reject", confidence: 0.8, reason: "Not in the quote." },
    };
    const client = makeClient({
      decideWorldProposal: vi.fn(() =>
        Promise.resolve({ proposal: decided, fact: null }),
      ),
    });
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    const accept = await screen.findByRole("button", { name: "Accept" });
    expect(screen.queryByText(/SCF (would have|had no)/)).toBeNull();
    fireEvent.click(accept);
    const said = await screen.findByText(/SCF would have/);
    expect(said).toHaveTextContent(
      "Accepted. SCF would have rejected it (80% sure): Not in the quote.",
    );
    expect(said).toHaveAttribute("role", "status");
  });

  it("asks why before it rejects a suggestion", async () => {
    const client = makeClient();
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));

    const reject = await screen.findByRole("button", { name: "Reject" });
    fireEvent.click(reject);
    const reason = screen.getByLabelText("Reason (required to reject)");
    expect(reason).toHaveFocus();
    expect(reason).toHaveAccessibleDescription("Say why you reject it.");
    expect(client.decideWorldProposal).not.toHaveBeenCalled();

    fireEvent.change(reason, { target: { value: "Not in the memoir" } });
    expect(screen.queryByText("Say why you reject it.")).toBeNull();
    fireEvent.click(reject);
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("p1", {
        accept: false,
        reason: "Not in the memoir",
      }),
    );
  });

  it.each([
    ["agent", "u1", "Ada Lovelace", "an agent working for Ada Lovelace"],
    ["agent", "run-lessons", null, "an agent (run-lessons)"],
    ["person", "u1", "Ada Lovelace", "Ada Lovelace"],
    ["mcp", "u1", "Ada Lovelace", "Ada Lovelace over MCP"],
  ])(
    "says whose a suggestion by %s %s is",
    async (kind, proposer, name, text) => {
      const client = makeClient({
        listWorldProposals: vi.fn(() =>
          Promise.resolve({
            items: [
              {
                ...proposal,
                proposer_kind: kind,
                proposer,
                proposer_name: name,
              },
            ],
          }),
        ),
      });
      renderView(client);

      fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));

      expect(
        await screen.findByText((content) =>
          content.startsWith(`Proposed by ${text} ·`),
        ),
      ).toBeInTheDocument();
    },
  );

  it("shows the API detail when a decision is refused with 403", async () => {
    const client = makeClient({
      decideWorldProposal: vi.fn(() =>
        Promise.reject(
          new ApiError(403, "POST /world/proposals/p1/decision failed", {
            detail: "a proposer cannot decide their own proposal",
          }),
        ),
      ),
    });
    renderView(client);

    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    fireEvent.click(await screen.findByRole("button", { name: "Accept" }));

    expect(
      await screen.findByText("a proposer cannot decide their own proposal"),
    ).toBeInTheDocument();
  });

  it("renders the workspace empty state when there are no entities", async () => {
    const client = makeClient({
      listWorldEntities: vi.fn(() =>
        Promise.resolve({ items: [], limit: 50, offset: 0 }),
      ),
    });
    renderView(client);

    expect(await screen.findByText("No entities yet")).toBeInTheDocument();
    expect(screen.getByText(/world_propose/)).toBeInTheDocument();
    expect(screen.getByText(/Proposals tab/)).toBeInTheDocument();
    expect(screen.getByText(/ingest/)).toBeInTheDocument();
  });
});

const merge: WorldMergeOut = {
  id: "m1",
  survivor_id: "e1",
  survivor_label: "Ada Lovelace",
  merged_id: "e9",
  merged_label: "A. King",
  actor: "u1",
  actor_name: "Grace Hopper",
  reason: "the same person",
  created_at: "2026-01-05T00:00:00Z",
  reverted_at: null,
  reverted_by: null,
  reverted_by_name: null,
  revert_reason: null,
};

/** The dialog a button opens. */
async function open(button: string) {
  fireEvent.click(await screen.findByRole("button", { name: button }));
  return within(screen.getByRole("dialog"));
}

describe("What waits for a person (#771)", () => {
  const queue = {
    suggestions: 14,
    duplicates: 3,
    links: 0,
    contradictions: 1,
    doubtful: 2,
    failed_readings: 5,
  };

  beforeEach(() => {
    mockSearchParams = new URLSearchParams();
  });

  it("counts each queue on its tab", async () => {
    renderView(
      makeClient({ getWorldQueue: vi.fn(() => Promise.resolve(queue)) }),
    );
    for (const name of [
      "Proposals 14",
      "Duplicates 3",
      "Conflicts 1",
      "Low confidence 2",
      "Failed readings 5",
    ]) {
      expect(await screen.findByRole("tab", { name })).toBeInTheDocument();
    }
    expect(screen.getByRole("tab", { name: "Links" })).toBeInTheDocument();
  });

  it("opens the queue that a link names, oldest first and by page", async () => {
    mockSearchParams = new URLSearchParams("tab=duplicates");
    const page = Array.from({ length: 50 }, (_, i) => ({
      ...proposal,
      id: `p${i}`,
    }));
    const listWorldProposals = vi.fn(({ offset }: { offset: number }) =>
      Promise.resolve({ items: offset === 0 ? page : [proposal] }),
    );
    renderView(makeClient({ listWorldProposals }));
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() =>
      expect(listWorldProposals).toHaveBeenLastCalledWith({
        status: "proposed",
        kind: ["merge"],
        sort: "oldest",
        limit: 50,
        offset: 50,
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Load more" })).toBeNull(),
    );
  });

  it("decides several at once, and says which one could not be", async () => {
    mockSearchParams = new URLSearchParams("tab=proposals");
    const other = {
      ...proposal,
      id: "p2",
      payload: { subject: "Acme", phrase: "is in", object: "Oslo" },
    };
    let waiting = [proposal, other];
    const decideWorldProposals = vi.fn(() => {
      waiting = [other];
      return Promise.resolve({
        items: [
          { proposal_id: "p1", decided: true, error: null, proposal },
          {
            proposal_id: "p2",
            decided: false,
            error: "you suggested this yourself",
            proposal: null,
          },
        ],
      });
    });
    renderView(
      makeClient({
        listWorldProposals: vi.fn(() => Promise.resolve({ items: waiting })),
        decideWorldProposals,
      }),
    );
    fireEvent.click(await screen.findByLabelText("Select all shown"));
    fireEvent.click(screen.getByRole("button", { name: "Reject 2 selected" }));
    expect(screen.getByText("Say why you reject them.")).toBeInTheDocument();
    expect(decideWorldProposals).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Accept 2 selected" }));
    expect(
      await screen.findByText("1 decided, 1 not: see why below."),
    ).toHaveAttribute("role", "status");
    expect(decideWorldProposals).toHaveBeenCalledWith([
      { proposal_id: "p1", accept: true },
      { proposal_id: "p2", accept: true },
    ]);
    expect(
      await screen.findByText("you suggested this yourself"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getAllByLabelText(/^Select “/)).toHaveLength(1),
    );
    expect(screen.getByLabelText("Select “Acme is in Oslo”")).toBeChecked();
  });

  it("offers a viewer nothing to select", async () => {
    mockSearchParams = new URLSearchParams("tab=proposals");
    renderView(
      makeClient({
        me: vi.fn(() =>
          Promise.resolve({ user_id: "u", workspace_id: "w", role: "viewer" }),
        ),
      }),
    );
    await screen.findByText("Notes on the Analytical Engine");
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("lets a person say that a low-confidence fact is right", async () => {
    mockSearchParams = new URLSearchParams("tab=doubtful");
    let items = [fact({ confidence: 0.4 })];
    const confirmWorldFact = vi.fn(() => {
      items = [];
      return Promise.resolve();
    });
    renderView(
      makeClient({
        listWorldFacts: vi.fn(() =>
          Promise.resolve({
            items,
            things: { ...neighbour(ada), ...neighbour(engine) },
            next_cursor: null,
          }),
        ),
        confirmWorldFact,
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: "This is right: Ada Lovelace worked on Analytical Engine",
      }),
    );
    expect(await screen.findByText("No low-confidence facts")).toBeVisible();
    expect(confirmWorldFact).toHaveBeenCalledWith("f1");
    expect(screen.getByRole("tab", { name: "Low confidence" })).toHaveFocus();
  });

  it("shows low-confidence facts, and leads to the thing", async () => {
    mockSearchParams = new URLSearchParams("tab=doubtful");
    const listWorldFacts = vi.fn(() =>
      Promise.resolve({
        items: [fact({ confidence: 0.4 })],
        things: { ...neighbour(ada), ...neighbour(engine) },
        next_cursor: null,
      }),
    );
    renderView(makeClient({ listWorldFacts }));
    expect(
      await screen.findByText("Ada Lovelace worked on Analytical Engine"),
    ).toBeInTheDocument();
    expect(screen.getByText("40% sure")).toBeInTheDocument();
    expect(listWorldFacts).toHaveBeenCalledWith(
      expect.objectContaining({ doubtful: true, offset: 0 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Open Ada Lovelace" }));
    expect(
      await screen.findByRole("heading", { name: "Ada Lovelace" }),
    ).toBeInTheDocument();
  });

  it("shows why a reading failed, and lets an admin retry it", async () => {
    mockSearchParams = new URLSearchParams("tab=readings");
    const changeWorldJob = vi.fn(() => Promise.resolve());
    renderView(
      makeClient({
        me: vi.fn(() =>
          Promise.resolve({ user_id: "u", workspace_id: "w", role: "admin" }),
        ),
        listWorldDocuments: vi.fn(() =>
          Promise.resolve({
            items: [
              {
                id: "d1",
                source_ref: "s/plan.md",
                path: "plan.md",
                error: "the model could not be reached",
                created_at: "2026-01-02T00:00:00Z",
              },
            ],
          }),
        ),
        changeWorldJob,
      }),
    );
    expect(
      await screen.findByText(/the model could not be reached/),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Retry plan.md" }));
    await waitFor(() =>
      expect(changeWorldJob).toHaveBeenCalledWith(
        expect.objectContaining({ kind: "document", id: "d1" }),
        "retry",
      ),
    );
  });

  it("lists what changed lately and who did it", async () => {
    mockSearchParams = new URLSearchParams("tab=activity");
    const change = (id: string, action: string, actor: string | null) => ({
      id,
      action,
      actor,
      created_at: "2026-01-02T00:00:00Z",
      thing_id: actor ? "e1" : null,
      thing: actor ? "Ada Lovelace" : null,
    });
    renderView(
      makeClient({
        listWorldActivity: vi.fn(() =>
          Promise.resolve({
            items: [
              change("a1", "world.fact_superseded", "Grace"),
              change("a2", "world.document_read", null),
              change("a3", "world.something_new", null),
            ],
            next_cursor: null,
          }),
        ),
      }),
    );
    expect(await screen.findByText("Grace corrected a fact")).toBeVisible();
    expect(screen.getByText("SCF read a document")).toBeVisible();
    expect(screen.getByText("SCF something new")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Ada Lovelace" }),
    ).toBeInTheDocument();
  });

  it("lists the jobs with reason and cost, to retry or cancel by an admin only", async () => {
    const job = {
      kind: "document",
      id: "d1",
      name: "plan.md",
      state: "running",
      reason: null,
      cost_usd: 0.0123,
      since: "2026-01-02T00:00:00Z",
      next_attempt_at: null,
      can_retry: false,
      can_cancel: true,
    };
    const jobs = [
      job,
      {
        ...job,
        kind: "sync",
        id: "s1",
        name: "Wiki",
        state: "failed",
        reason: "the source could not be reached",
        cost_usd: null,
        can_retry: true,
        can_cancel: false,
      },
    ];
    const jobsClient = (role: string) =>
      makeClient({
        me: vi.fn(() =>
          Promise.resolve({ user_id: "u", workspace_id: "w", role }),
        ),
        listWorldJobs: vi.fn(() =>
          Promise.resolve({ items: jobs, next_cursor: null }),
        ),
        changeWorldJob: vi.fn(() => Promise.resolve()),
      });
    const admin = jobsClient("admin");
    const { unmount } = renderView(admin, <JobsView client={admin} />);
    const reading = within(await screen.findByRole("row", { name: /plan\.md/ }));
    expect(reading.getByText("Running")).toBeInTheDocument();
    expect(reading.getByText("$0.0123")).toBeInTheDocument();
    const sync = within(screen.getByRole("row", { name: /Wiki/ }));
    expect(sync.getByText("the source could not be reached")).toBeVisible();
    expect(sync.getByText("Not measured")).toBeInTheDocument();

    fireEvent.click(
      await reading.findByRole("button", { name: "Cancel job plan.md" }),
    );
    fireEvent.click(
      reading.getByRole("button", { name: "Confirm cancel job plan.md" }),
    );
    await waitFor(() =>
      expect(admin.changeWorldJob).toHaveBeenCalledWith(
        expect.objectContaining({ kind: "document", id: "d1" }),
        "cancel",
      ),
    );
    fireEvent.click(sync.getByRole("button", { name: "Retry Wiki" }));
    await waitFor(() =>
      expect(admin.changeWorldJob).toHaveBeenCalledWith(
        expect.objectContaining({ kind: "sync", id: "s1" }),
        "retry",
      ),
    );
    unmount();

    const member = jobsClient("member");
    renderView(member, <JobsView client={member} />);
    await screen.findByRole("row", { name: /plan\.md/ });
    await waitFor(() => expect(member.me).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: /Retry|Cancel/ })).toBeNull();
  });
});

describe("Putting the world model right", () => {
  it("corrects a fact, then closes and gives the focus to the page", async () => {
    const correctWorldFact = vi.fn(() => Promise.resolve());
    const client = makeClient({
      correctWorldFact,
      getWorldEntity: vi.fn((id: string) => {
        const profile = profileFor(id);
        return Promise.resolve({
          ...profile,
          facts: profile.facts.map((one) =>
            one.id === "f2"
              ? {
                  ...one,
                  qualifiers: { city: true },
                  // Said as "until 1852": stored as the moment after it.
                  valid_to: "1853-01-01T00:00:00Z",
                  valid_to_precision: "year",
                  end_after_period: true,
                }
              : one,
          ),
        });
      }),
    });
    await selectAda(client);

    const dialog = await open("Correct born in London");
    expect(dialog.queryByLabelText("Relation")).toBeNull();
    expect(dialog.getByLabelText(/^From/)).toHaveValue("1815-12-10");
    expect(dialog.getByLabelText(/^Until/)).toHaveValue("1852");
    fireEvent.change(dialog.getByLabelText("Value"), {
      target: { value: "Marylebone" },
    });
    fireEvent.change(dialog.getByLabelText(/^Until/), {
      target: { value: "" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(correctWorldFact).toHaveBeenCalledWith("f2", {
        subject_id: "e1",
        phrase: "born in",
        predicate_key: "born_in",
        layer: "asserted",
        mood: null,
        qualifiers: { city: true },
        valid_from: "1815-12-10",
        valid_to: null,
        value: "Marylebone",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(
        screen.getByRole("heading", { name: "Ada Lovelace" }),
      ).toHaveFocus(),
    );
    // What the screen shows is read again.
    await waitFor(() =>
      expect(client.getWorldEntityChanges).toHaveBeenCalledTimes(2),
    );
  });

  it("shows a value with its unit, and corrects it with the control for its type", async () => {
    const correctWorldFact = vi.fn(() => Promise.resolve());
    const priced = {
      object_id: null,
      phrase: "costs",
      predicate_key: "costs",
      value_shown: "1,200,000 EUR",
      value: "1.2 million euros",
      value_norm: { type: "amount" as const },
    };
    const active = {
      ...priced,
      phrase: "is active",
      predicate_key: "active",
      value_shown: "yes",
      value: "True",
      value_norm: { type: "boolean" as const },
    };
    const unread = {
      ...priced,
      value_shown: null,
      value: "1,200",
      value_norm: { type: "unread" as const },
    };
    await selectAda(
      makeClient({
        correctWorldFact,
        listWorldClasses: vi.fn(() => Promise.resolve({ items: [] })),
        checkWorldVocabulary: vi.fn(() => Promise.resolve({ items: [] })),
        listWorldRelations: vi.fn(() =>
          Promise.resolve({
            items: [
              relation({
                key: "costs",
                value_type: "amount",
                value_unit: "EUR",
              }),
              relation({ key: "active", value_type: "boolean" }),
            ],
          }),
        ),
        getWorldEntity: vi.fn(() =>
          Promise.resolve({
            ...profileFor("e1"),
            facts: [
              fact({ id: "v1", ...priced }),
              fact({ id: "v2", ...active }),
              fact({ id: "v3", ...unread }),
            ],
          }),
        ),
      }),
    );
    expect(screen.getByText("1,200,000 EUR")).toHaveAttribute(
      "title",
      "1.2 million euros",
    );
    expect(screen.getByText("(kept as text)").parentElement).toHaveTextContent(
      "1,200 (kept as text)",
    );

    const amount = await open("Correct costs 1.2 million euros");
    expect(
      await amount.findByLabelText("Value (an amount in EUR, or with its unit)"),
    ).toHaveValue("1.2 million euros");
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    const dialog = await open("Correct is active True");
    fireEvent.change(await dialog.findByRole("combobox", { name: "Value" }), {
      target: { value: "no" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(correctWorldFact).toHaveBeenCalledWith(
        "v2",
        expect.objectContaining({ value: "no" }),
      ),
    );
  });

  it("corrects which thing a fact points at, by name", async () => {
    const correctWorldFact = vi.fn(() =>
      Promise.reject(
        new ApiError(409, "failed", { detail: "it is already invalidated" }),
      ),
    );
    await selectAda(makeClient({ correctWorldFact }));

    const dialog = await open("Correct worked on Analytical Engine");
    const save = dialog.getByRole("button", { name: "Save" });
    fireEvent.click(save);
    await waitFor(() =>
      expect(correctWorldFact).toHaveBeenLastCalledWith(
        "f1",
        expect.objectContaining({ object_id: "e2" }),
      ),
    );
    expect(await dialog.findByRole("alert")).toHaveTextContent(
      "it is already invalidated",
    );

    fireEvent.change(dialog.getByLabelText("Value"), {
      target: { value: "Difference Engine" },
    });
    fireEvent.click(save);
    await waitFor(() =>
      expect(correctWorldFact).toHaveBeenLastCalledWith(
        "f1",
        expect.objectContaining({ object: "Difference Engine" }),
      ),
    );
  });

  it("withdraws a fact, with a reason", async () => {
    const withdrawWorldFact = vi.fn(() => Promise.resolve());
    await selectAda(makeClient({ withdrawWorldFact }));

    const dialog = await open("Withdraw born in London");
    const withdraw = dialog.getByRole("button", { name: "Withdraw" });
    fireEvent.click(withdraw);
    expect(withdrawWorldFact).not.toHaveBeenCalled();

    fireEvent.change(dialog.getByLabelText("Why"), {
      target: { value: "not_in_source" },
    });
    fireEvent.click(withdraw);
    await waitFor(() =>
      expect(withdrawWorldFact).toHaveBeenCalledWith("f2", {
        reason: "not_in_source",
      }),
    );
  });

  it("renames a thing and changes its kind", async () => {
    const changeWorldEntity = vi.fn(() => Promise.resolve());
    await selectAda(vocabularyClient("member", { changeWorldEntity }));

    const dialog = await open("Rename or change kind");
    fireEvent.change(dialog.getByLabelText("Name"), {
      target: { value: "Countess of Lovelace" },
    });
    const kinds = dialog.getByLabelText("Kind");
    expect(kinds).toHaveValue("person");
    await within(kinds).findByRole("option", { name: "Firm" });
    fireEvent.change(kinds, { target: { value: "firm" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(changeWorldEntity).toHaveBeenCalledWith("e1", {
        label: "Countess of Lovelace",
        type_key: "firm",
      }),
    );
  });

  it("shows what a merge would change, then merges", async () => {
    const mergeWorldEntities = vi.fn(() => Promise.resolve());
    await selectAda(makeClient({ mergeWorldEntities }));

    const dialog = await open("Merge");
    const other = dialog.getByLabelText("The other thing");
    await within(other).findByRole("option", {
      name: "Charles Babbage (person)",
    });
    expect(
      within(other).queryByRole("option", { name: /Ada Lovelace/ }),
    ).toBeNull();
    fireEvent.change(other, { target: { value: "e3" } });

    const preview = await dialog.findByRole("status");
    await within(preview).findByText(/Charles Babbage becomes part of Ada/);
    expect(
      within(preview)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["Ada Lovelace collaborated with Ada Lovelace"]);

    // The other way round.
    fireEvent.change(dialog.getByLabelText("Which one stays"), {
      target: { value: "e3" },
    });
    expect(
      await dialog.findByText(
        /Ada Lovelace becomes part of Charles Babbage, which keeps its name and kind. It's also found as Ada Lovelace, Augusta Ada King./,
      ),
    ).toBeInTheDocument();
    expect(
      dialog.getAllByRole("listitem").map((item) => item.textContent),
    ).toEqual([
      "Charles Babbage worked on Analytical Engine",
      "Charles Babbage born in London",
      "Charles Babbage collaborated with Charles Babbage",
    ]);

    fireEvent.change(dialog.getByLabelText("Why they are the same"), {
      target: { value: "one person" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Merge" }));
    await waitFor(() =>
      expect(mergeWorldEntities).toHaveBeenCalledWith({
        survivor_id: "e3",
        merged_id: "e1",
        reason: "one person",
      }),
    );
  });

  it("lists the merges and undoes one", async () => {
    const undoWorldMerge = vi.fn(() => Promise.resolve());
    renderView(
      makeClient({
        undoWorldMerge,
        listWorldMerges: vi.fn(() =>
          Promise.resolve({
            items: [
              merge,
              {
                ...merge,
                id: "m0",
                merged_label: "C. B.",
                reverted_at: "2026-01-06T00:00:00Z",
                reverted_by: "u2",
                reverted_by_name: "Alan Turing",
                revert_reason: "two people",
              },
            ],
            next_cursor: null,
          }),
        ),
      }),
    );
    fireEvent.click(screen.getByRole("tab", { name: "Merges" }));

    const [live, undone] = await screen.findAllByRole("listitem");
    expect(live).toHaveTextContent("A. King became part of Ada Lovelace");
    expect(live).toHaveTextContent(/Grace Hopper · .* · the same person/);
    expect(undone).toHaveTextContent(/Undone by Alan Turing · .* · two people/);
    expect(within(undone).queryByRole("button")).toBeNull();

    const dialog = await open("Undo: A. King became part of Ada Lovelace");
    fireEvent.change(dialog.getByLabelText("Why (optional)"), {
      target: { value: "a mistake" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(undoWorldMerge).toHaveBeenCalledWith("m1", {
        reason: "a mistake",
      }),
    );
  });

  it.each([
    ["without write access", "viewer", false],
    ["in what SCF knew earlier", "member", true],
  ])("shows no controls on a thing's page %s", async (_, role, earlier) => {
    const client = vocabularyClient(role);
    const { container } = await selectAda(client);
    await waitFor(() => expect(client.me).toHaveBeenCalled());
    if (earlier) {
      await screen.findByRole("button", { name: "Merge" });
      fireEvent.change(screen.getByLabelText("Known as of (as_of)"), {
        target: { value: "2026-02-02T03:04" },
      });
      await screen.findByRole("heading", { name: "Ada Lovelace" });
    }
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: /^(Rename|Merge|Correct|Withdraw)/,
        }),
      ).toBeNull(),
    );
    expect(container).not.toHaveTextContent("Put right");
  });

  it("shows nothing to decide or undo without write access", async () => {
    const client = vocabularyClient("viewer", {
      listWorldMerges: vi.fn(() =>
        Promise.resolve({ items: [merge], next_cursor: null }),
      ),
    });
    renderView(client);
    await waitFor(() => expect(client.me).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("tab", { name: "Proposals" }));
    await screen.findByText(/Found in the memoir translation/);
    expect(screen.queryByLabelText(/^Reason/)).toBeNull();
    expect(
      screen.queryByRole("button", { name: /^(Accept|Reject)/ }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("tab", { name: "Merges" }));
    await screen.findByText("A. King became part of Ada Lovelace");
    expect(screen.queryByRole("button", { name: /^Undo/ })).toBeNull();
  });
});

function kind(key: string, label: string, ...parents: string[]): WorldClassOut {
  return {
    id: key,
    key,
    label,
    parent_keys: parents,
    parent_key: parents[0] ?? null,
    disjoint_with: [],
    iri: null,
  };
}

function relation(over: Partial<WorldRelationOut>): WorldRelationOut {
  return {
    id: null,
    key: "known_as",
    label: "known as",
    kind: "state",
    domain_class: null,
    range_class: "value",
    functional: false,
    inverse_functional: false,
    transitive: false,
    symmetric: false,
    asymmetric: false,
    irreflexive: false,
    value_type: "text",
    value_unit: null,
    value_choices: [],
    inverse_of: null,
    sub_property_of: null,
    iri: null,
    ...over,
  };
}

const worksFor = relation({
  id: "r1",
  key: "works_for",
  label: "works for",
  domain_class: "person",
  range_class: "firm",
  functional: true,
  iri: "https://example.test/works-for",
});

function vocabularyClient(role: string, overrides: MockClient = {}) {
  return makeClient({
    me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
    listWorldClasses: vi.fn(() =>
      Promise.resolve({
        items: [
          kind("firm", "Firm", "organisation", "employer"),
          kind("employer", "Employer"),
          kind("organisation", "Organisation"),
          kind("person", "Person"),
        ],
      }),
    ),
    listWorldRelations: vi.fn(() =>
      Promise.resolve({
        items: [
          relation({}),
          worksFor,
          relation({
            key: "knows",
            label: "knows",
            domain_class: "person",
            range_class: "person",
          }),
          relation({ key: "hired", label: "hired", kind: "event" }),
        ],
      }),
    ),
    checkWorldVocabulary: vi.fn(() =>
      Promise.resolve({
        items: [
          {
            problem: "unused",
            entry: "relation",
            key: "works_for",
            detail: "No fact uses it.",
          },
        ],
      }),
    ),
    listWorldVocabularyImports: vi.fn(() =>
      Promise.resolve({
        items: [
          {
            id: "i1",
            name: "Places",
            source: null,
            licence: "CC0-1.0",
            created_by: "u",
            created_at: "2026-01-02T00:00:00Z",
            entries: 1,
          },
        ],
        files: true,
      }),
    ),
    listWorldVocabularyPacks: vi.fn(() =>
      Promise.resolve({
        items: [
          {
            key: "software_teams",
            name: "Software teams",
            source: "written for SCF",
            licence: "Apache-2.0",
            kinds: ["Service", "Team"],
            relations: ["owns"],
            imported: false,
          },
        ],
      }),
    ),
    ...overrides,
  });
}

async function openVocabulary(client: ScfApiClient) {
  renderView(client);
  fireEvent.click(screen.getByRole("tab", { name: "Vocabulary" }));
  return screen.findByRole("heading", { name: "Kinds of things" });
}

describe("Vocabulary", () => {
  it("lists the entries, what is wrong with them, and a map with its list", async () => {
    await openVocabulary(vocabularyClient("member"));

    const kinds = screen.getByRole("region", { name: "Kinds of things" });
    expect(
      within(kinds).getByText("a kind of Organisation and Employer"),
    ).toBeInTheDocument();
    const relations = screen.getByRole("region", { name: "Relations" });
    expect(
      within(relations).getByText(
        "from Person to Firm · a state, with a start and an end · One value at a time",
      ),
    ).toBeInTheDocument();
    const check = screen.getByRole("region", { name: "Check" });
    expect(within(check).getByRole("listitem")).toHaveTextContent(
      "works for (relation, unused): No fact uses it.",
    );

    const map = screen.getByRole("img", { name: /as listed below/ });
    const boxes = [...map.querySelectorAll("title")].map((t) => t.textContent);
    expect(boxes).toEqual([
      "Firm",
      "Employer",
      "Organisation",
      "Person",
      "Anything",
      "A value",
    ]);
    const list = screen.getByRole("list", { name: "The map as a list" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([
      "Firm — a kind of → Organisation",
      "Firm — a kind of → Employer",
      "Anything — known as → A value",
      "Person — works for → Firm",
      "Person — knows → Person",
      "Anything — hired → A value",
    ]);
    // The two dashed arrows, and one solid one for each pair of ends.
    expect(map.querySelectorAll("path[stroke-dasharray]")).toHaveLength(2);
    expect(map.querySelectorAll("path[marker-end]")).toHaveLength(5);
    expect(map.innerHTML).not.toContain("NaN");
  });

  it("shows no edit controls without write access", async () => {
    const client = vocabularyClient("viewer");
    await openVocabulary(client);
    await waitFor(() => expect(client.me).toHaveBeenCalled());

    expect(screen.getAllByText("Firm").length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("button", { name: /^(Add|Change|Remove|Take out|Import)( |$)/ }),
    ).not.toBeInTheDocument();
  });

  it("adds a kind, then gives the focus back", async () => {
    const createWorldClass = vi.fn(() => Promise.resolve());
    const client = vocabularyClient("member", { createWorldClass });
    await openVocabulary(client);

    const add = await screen.findByRole("button", { name: "Add a kind" });
    add.focus();
    fireEvent.click(add);
    const dialog = screen.getByRole("dialog", { name: "Add a kind" });
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    fireEvent.change(within(dialog).getByLabelText("Key"), {
      target: { value: "bank" },
    });
    fireEvent.change(within(dialog).getByLabelText("Name"), {
      target: { value: "Bank" },
    });
    const parents = within(dialog).getByRole("group", {
      name: "It is a kind of",
    });
    for (const label of ["Firm", "Person", "Employer"]) {
      fireEvent.click(within(parents).getByLabelText(label));
    }
    fireEvent.click(within(parents).getByLabelText("Person")); // and off again
    const save = within(dialog).getByRole("button", { name: "Save" });
    fireEvent.submit(save.closest("form") as HTMLFormElement);

    await waitFor(() =>
      expect(createWorldClass).toHaveBeenCalledWith({
        key: "bank",
        label: "Bank",
        parent_keys: ["firm", "employer"],
        disjoint_with: [],
        iri: null,
      }),
    );
    await waitFor(() => expect(add).toHaveFocus());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() =>
      expect(client.listWorldClasses).toHaveBeenCalledTimes(2),
    );
  });

  it("changes a relation, keeping what was not changed", async () => {
    const updateWorldRelation = vi.fn(() =>
      Promise.reject(
        new ApiError(422, "PUT failed with 422", {
          detail: "unknown relation 'x'",
        }),
      ),
    );
    await openVocabulary(vocabularyClient("admin", { updateWorldRelation }));

    expect(
      screen.queryByRole("button", { name: "Change known as" }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", { name: "Change works for" }),
    );
    const dialog = screen.getByRole("dialog", { name: "Change works for" });
    fireEvent.change(within(dialog).getByLabelText("To"), {
      target: { value: "organisation" },
    });
    fireEvent.click(within(dialog).getByLabelText("One value at a time"));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "unknown relation 'x'",
    );
    expect(updateWorldRelation).toHaveBeenCalledWith("works_for", {
      label: "works for",
      kind: "state",
      domain_class: "person",
      range_class: "organisation",
      functional: false,
      inverse_functional: false,
      transitive: false,
      symmetric: false,
    asymmetric: false,
    irreflexive: false,
      value_type: "text",
      value_unit: null,
      value_choices: [],
      inverse_of: null,
      sub_property_of: null,
      iri: "https://example.test/works-for",
    });
  });

  it("says what a relation's values are", async () => {
    const updateWorldRelation = vi.fn(() => Promise.resolve());
    await openVocabulary(vocabularyClient("member", { updateWorldRelation }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Change works for" }),
    );
    const dialog = within(
      screen.getByRole("dialog", { name: "Change works for" }),
    );
    expect(dialog.queryByLabelText("Its values are")).toBeNull();
    const choose = (label: string | RegExp, value: string) =>
      fireEvent.change(dialog.getByLabelText(label), { target: { value } });
    choose("To", "value");
    choose("Its values are", "amount");
    choose(/^Unit/, "kg");
    choose("Its values are", "choice");
    choose(/^Choices/, "low\n\nhigh");
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(updateWorldRelation).toHaveBeenCalledWith(
        "works_for",
        expect.objectContaining({
          range_class: "value",
          value_type: "choice",
          value_unit: null,
          value_choices: ["low", "high"],
        }),
      ),
    );
  });

  it("removes an entry in use once another takes its place", async () => {
    const deleteWorldRelation = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(409, "DELETE failed with 409", {
          detail: "'works_for' is used by 3 facts",
        }),
      )
      .mockResolvedValueOnce(undefined);
    await openVocabulary(vocabularyClient("member", { deleteWorldRelation }));

    fireEvent.click(
      await screen.findByRole("button", { name: "Remove works for" }),
    );
    const dialog = screen.getByRole("dialog", { name: "Remove works for" });
    const remove = within(dialog).getByRole("button", { name: "Remove" });
    fireEvent.click(remove);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "'works_for' is used by 3 facts",
    );
    expect(deleteWorldRelation).toHaveBeenLastCalledWith(
      "works_for",
      undefined,
    );

    const place = within(dialog).getByLabelText("Put in its place");
    // Only a relation of the same sort can take its place.
    expect(
      within(place)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["nothing", "knows"]);
    fireEvent.change(place, { target: { value: "knows" } });
    fireEvent.click(remove);
    await waitFor(() =>
      expect(deleteWorldRelation).toHaveBeenLastCalledWith(
        "works_for",
        "knows",
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Check" })).toHaveFocus(),
    );
  });

  it("changes and removes a kind", async () => {
    const updateWorldClass = vi.fn(() => Promise.resolve());
    const deleteWorldClass = vi.fn(() => Promise.resolve());
    await openVocabulary(
      vocabularyClient("member", { updateWorldClass, deleteWorldClass }),
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "Change Person" }),
    );
    const dialog = screen.getByRole("dialog", { name: "Change Person" });
    const never = within(dialog).getByRole("group", {
      name: "It is never also",
    });
    expect(within(never).queryByLabelText("Person")).not.toBeInTheDocument();
    fireEvent.click(within(never).getByLabelText("Firm"));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(updateWorldClass).toHaveBeenCalledWith("person", {
        label: "Person",
        parent_keys: [],
        disjoint_with: ["firm"],
        iri: null,
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole("button", { name: "Remove Person" }));
    const removal = screen.getByRole("dialog", { name: "Remove Person" });
    fireEvent.click(within(removal).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(deleteWorldClass).toHaveBeenCalledWith("person", undefined),
    );
  });

  const found = {
    name: "Software teams",
    source: "written for SCF",
    licence: "Apache-2.0",
    version: "v1",
    already_imported: false,
    new: [{ entry: "class", theirs: kind("service", "Service") }],
    different: [
      {
        entry: "class",
        mine: kind("firm", "Firm", "organisation"),
        theirs: kind("firm", "Company"),
      },
      {
        entry: "relation",
        mine: worksFor,
        theirs: { ...worksFor, functional: false },
      },
    ],
    unused: [{ what: "restrictions", count: 3 }],
    imports: ["https://example.test/base"],
  };

  it("imports a pack as previewed, and keeps what is here unless told not to", async () => {
    const previewWorldVocabulary = vi.fn(() => Promise.resolve(found));
    const importWorldVocabulary = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(409, "Conflict", { detail: "the vocabulary changed" }),
      )
      .mockResolvedValue({});
    await openVocabulary(
      vocabularyClient("member", {
        previewWorldVocabulary,
        importWorldVocabulary,
      }),
    );

    const button = await screen.findByRole("button", { name: "Import" });
    button.focus();
    fireEvent.click(button);
    const dialog = within(screen.getByRole("dialog"));
    expect(
      await dialog.findByText(/Service, Team.*licence: Apache-2.0/),
    ).toBeInTheDocument();
    fireEvent.click(dialog.getByRole("button", { name: "Preview" }));

    expect(await dialog.findByText("Nothing has changed yet.")).toHaveFocus();
    expect(previewWorldVocabulary).toHaveBeenCalledWith({
      pack: "software_teams",
    });
    expect(dialog.getByRole("region", { name: "New (1)" })).toHaveTextContent(
      "Service (kind)",
    );
    const different = within(
      dialog.getByRole("region", { name: "Different (2)" }),
    );
    expect(different.getByText("name: Firm → Company")).toBeInTheDocument();
    expect(
      different.getByText("a kind of: organisation → nothing"),
    ).toBeInTheDocument();
    expect(
      different.getByText("one value at a time: yes → no"),
    ).toBeInTheDocument();
    expect(
      dialog.getByRole("region", { name: "Can't be used (1)" }),
    ).toHaveTextContent("restrictions: 3");
    expect(dialog.getByText("https://example.test/base")).toBeInTheDocument();
    expect(different.getByLabelText("Firm (kind)")).toHaveValue("mine");
    expect(different.getByLabelText("works for (relation)")).toHaveValue("mine");
    expect(await seriousAxeViolations()).toEqual([]);

    fireEvent.change(different.getByLabelText("Firm (kind)"), {
      target: { value: "theirs" },
    });
    const apply = dialog.getByRole("button", { name: "Apply" });
    fireEvent.click(apply);
    expect(await dialog.findByRole("alert")).toHaveTextContent(
      "the vocabulary changed",
    );
    expect(importWorldVocabulary).toHaveBeenCalledWith({
      pack: "software_teams",
      version: "v1",
      use_theirs: [{ entry: "class", key: "firm" }],
    });
    fireEvent.click(apply);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(button).toHaveFocus();
  });

  it("previews a file, and has nothing to apply when it was imported already", async () => {
    const previewWorldVocabulary = vi.fn(() =>
      Promise.resolve({
        ...found,
        already_imported: true,
        new: [],
        different: [],
      }),
    );
    await openVocabulary(vocabularyClient("member", { previewWorldVocabulary }));
    fireEvent.click(await screen.findByRole("button", { name: "Import" }));
    const dialog = within(screen.getByRole("dialog"));
    await dialog.findByText(/Service, Team/);
    fireEvent.change(dialog.getByLabelText("Vocabulary"), {
      target: { value: "" },
    });
    const submit = dialog.getByRole("button", { name: "Preview" });
    expect(submit).toBeDisabled();
    const choose = (name: string) =>
      fireEvent.change(dialog.getByLabelText(/^File/), {
        target: { files: [new File([":A a :B ."], name)] },
      });

    choose("notes.pdf");
    fireEvent.click(submit);
    expect(await dialog.findByRole("alert")).toHaveTextContent("Choose a .ttl");
    expect(previewWorldVocabulary).not.toHaveBeenCalled();

    choose("crew.TTL");
    fireEvent.click(submit);
    expect(
      await dialog.findByText("This was imported already."),
    ).toBeInTheDocument();
    expect(previewWorldVocabulary).toHaveBeenCalledWith({
      file: { name: "crew.TTL", format: "turtle", content: ":A a :B ." },
    });
    expect(dialog.getByRole("button", { name: "Apply" })).toBeDisabled();
  });

  it("offers only the packs when no file can be read", async () => {
    await openVocabulary(
      vocabularyClient("member", {
        listWorldVocabularyImports: vi.fn(() =>
          Promise.resolve({ items: [], files: false }),
        ),
      }),
    );
    expect(
      await screen.findByText("No vocabulary was imported."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    const dialog = within(screen.getByRole("dialog"));
    await dialog.findByText(/Service, Team/);
    expect(
      within(dialog.getByLabelText("Vocabulary"))
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Software teams"]);
  });

  it("takes an import out, and says what is in the way", async () => {
    const takeOutWorldVocabulary = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(409, "Conflict", { detail: "place is used by 2 facts" }),
      )
      .mockResolvedValue(undefined);
    await openVocabulary(vocabularyClient("member", { takeOutWorldVocabulary }));

    expect(
      await screen.findByText(
        "1 entry · imported 2026-01-02 · no source named · licence: CC0-1.0",
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", { name: "Take out Places" }),
    );
    const dialog = within(
      screen.getByRole("dialog", { name: "Take out Places" }),
    );
    const confirm = dialog.getByRole("button", { name: "Take out" });
    fireEvent.click(confirm);
    expect(await dialog.findByRole("alert")).toHaveTextContent(
      "place is used by 2 facts",
    );
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Imports" })).toHaveFocus(),
    );
    expect(takeOutWorldVocabulary).toHaveBeenLastCalledWith("i1");
  });
});

const preview = {
  facts: [
    { id: "f2", subject: "Ada Lovelace", phrase: "born in", target: "London" },
  ],
  optional: [
    { id: "f7", subject: "Byron", phrase: "lived in", target: "London" },
  ],
  counts: { world_fact: 1, world_evidence: 2, retrieval_chunk: 1 },
  digest: "d1",
};

async function openRemoval(overrides: MockClient = {}) {
  const client = makeClient({
    me: vi.fn(() => Promise.resolve({ role: "admin" })),
    previewWorldRemoval: vi.fn(() => Promise.resolve(preview)),
    removeWorldFact: vi.fn(() => Promise.resolve({})),
    ...overrides,
  });
  await selectAda(client);
  fireEvent.click(
    await screen.findByRole("button", { name: "Remove for good: disputed: born in" }),
  );
  const dialog = within(await screen.findByRole("dialog"));
  await dialog.findByText("Ada Lovelace born in London");
  return { client, dialog };
}

function confirmRemoval(dialog: ReturnType<typeof within>) {
  fireEvent.change(dialog.getByLabelText("Reason"), {
    target: { value: "personal_data" },
  });
  fireEvent.change(dialog.getByLabelText(/Type .remove. to confirm/), {
    target: { value: "remove" },
  });
  fireEvent.click(dialog.getByRole("button", { name: "Remove for good" }));
}

describe("Removing a fact for good", () => {
  it("is offered to an admin only", async () => {
    await selectAda(
      makeClient({ me: vi.fn(() => Promise.resolve({ role: "member" })) }),
    );
    await screen.findByText("London");
    expect(
      screen.queryByRole("button", { name: /Remove for good/ }),
    ).not.toBeInTheDocument();
  });

  it("says that chats of other people can be among them", async () => {
    const { dialog } = await openRemoval();
    expect(dialog.queryByText(/other people's messages/)).not.toBeInTheDocument();
    cleanup();

    const counts = { ...preview.counts, world_message: 2 };
    const other = await openRemoval({
      previewWorldRemoval: vi.fn(() => Promise.resolve({ ...preview, counts })),
    });
    expect(
      other.dialog.getByText(/other people's messages/),
    ).toBeInTheDocument();
  });

  it("shows what goes and what it can't reach, and asks for the word", async () => {
    const { client, dialog } = await openRemoval();

    expect(
      dialog.getByText("And its words in 2 quotes, 1 search passage."),
    ).toBeInTheDocument();
    expect(dialog.getByText(/can't be undone/)).toBeInTheDocument();
    expect(dialog.getByText(/older backups/)).toBeInTheDocument();
    expect(dialog.getByText(/the original document/)).toBeInTheDocument();
    expect(
      dialog.getByText(/records of past agent work/),
    ).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Remove for good" })).toBeDisabled();
    expect(dialog.getByLabelText("Byron lived in London")).not.toBeChecked();

    confirmRemoval(dialog);

    await waitFor(() =>
      expect(client.removeWorldFact).toHaveBeenCalledWith("f2", {
        reason_kind: "personal_data",
        also_fact_ids: [],
        digest: "d1",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("shows again what goes when another fact is ticked", async () => {
    const both = {
      ...preview,
      facts: [...preview.facts, ...preview.optional],
      optional: [],
      digest: "d2",
    };
    const { client, dialog } = await openRemoval({
      previewWorldRemoval: vi.fn((_id: string, also: string[]) =>
        Promise.resolve(also.length ? both : preview),
      ),
    });

    fireEvent.click(dialog.getByLabelText("Byron lived in London"));
    await waitFor(() =>
      expect(client.previewWorldRemoval).toHaveBeenCalledWith("f2", ["f7"]),
    );
    expect(await dialog.findByLabelText("Byron lived in London")).toBeChecked();
    confirmRemoval(dialog);

    await waitFor(() =>
      expect(client.removeWorldFact).toHaveBeenCalledWith("f2", {
        reason_kind: "personal_data",
        also_fact_ids: ["f7"],
        digest: "d2",
      }),
    );
  });

  it("shows the new list, and asks again, when it changed meanwhile", async () => {
    const changed = {
      ...preview,
      facts: [
        ...preview.facts,
        { id: "f8", subject: "Ada", phrase: "born in", target: "London" },
      ],
      digest: "d3",
    };
    const { dialog } = await openRemoval({
      removeWorldFact: vi.fn(() =>
        Promise.reject(
          new ApiError(409, "failed with 409", {
            detail: { message: "what would be removed has changed", preview: changed },
          }),
        ),
      ),
    });

    confirmRemoval(dialog);

    expect(await dialog.findByText("Ada born in London")).toBeInTheDocument();
    expect(dialog.getByRole("alert")).toHaveTextContent(
      "what would be removed has changed. Check the list again.",
    );
    expect(dialog.getByRole("button", { name: "Remove for good" })).toBeDisabled();
  });

  it("says Removed, when and why, where a past moment knew the fact", async () => {
    const gone = fact({
      id: "f2",
      phrase: "[removed]",
      predicate_key: null,
      object_id: null,
      value: "[removed]",
      removed_at: "2026-02-03T12:00:00Z",
      removed_reason: "personal_data",
      evidence: [],
    });
    const client = makeClient({
      me: vi.fn(() => Promise.resolve({ role: "admin" })),
      getWorldEntity: vi.fn((id: string) =>
        Promise.resolve(
          id === "e1" ? { ...profileFor("e1"), facts: [gone] } : profileFor(id),
        ),
      ),
    });
    await selectAda(client);

    const when = new Date("2026-02-03T12:00:00Z").toLocaleString();
    expect(
      await screen.findByText(`Removed on ${when}: personal data`),
    ).toBeInTheDocument();
    expect(screen.queryByText("[removed]")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Remove for good: \[removed/ }),
    ).not.toBeInTheDocument();
  });
});

const memoir = {
  id: "d1",
  source_ref: "knowledge:s1/docs/memoir.md",
  path: "docs/memoir.md",
  version: 1,
  status: "done",
  error: null,
  created_at: "2026-01-01T00:00:00Z",
  deleted_at: null,
  can_restore: false,
  doc_date: null,
  doc_date_precision: null,
};

function renderDocument(
  over: Record<string, unknown> = {},
  calls: Parameters<typeof makeClient>[0] = {},
) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const client = makeClient({
    me: vi.fn(() => Promise.resolve({ role: "member" })),
    getWorldDocument: vi.fn(() =>
      Promise.resolve({
        ...memoir,
        text: "# Memoir\n\nAda  translated\nthe (first) memoir. <b>Ada</b>",
        read_facts: [
          { id: "f1", subject: "Ada", subject_id: "e1", phrase: "translated", target: "memoir" },
        ],
        speakers: {},
        ...over,
      }),
    ),
    listWorldDocumentVersions: vi.fn(() =>
      Promise.resolve({
        items: [{ ...memoir, id: "d2", version: 2 }, memoir],
      }),
    ),
    ...calls,
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <DocumentView id="d1" client={client} />
    </QueryClientProvider>,
  );
}

describe("Versions of a document", () => {
  const scrollIntoView = vi.fn();

  beforeEach(() => {
    scrollIntoView.mockClear();
    Element.prototype.scrollIntoView = scrollIntoView;
  });

  afterEach(() => {
    window.location.hash = "";
  });

  it("opens a quote's version from the evidence", async () => {
    const quoted = fact();
    quoted.evidence[0]!.document_id = "d1";
    await selectAda(
      makeClient({
        getWorldEntity: vi.fn((id: string) =>
          Promise.resolve(id === "e1" ? { ...profileFor("e1"), facts: [quoted] } : profileFor(id)),
        ),
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Evidence for worked on: 1" }));
    const link = screen.getByRole("link", { name: "doc:memoir" });
    expect(link).toHaveAttribute(
      "href",
      "/world/documents/d1#quote=Ada+translated+the+memoir",
    );
  });

  it("shows the text as it was read, scrolled to the quote, with versions and facts", async () => {
    window.location.hash = `#${new URLSearchParams({ quote: "Ada translated the (first) memoir" })}`;
    const { container } = renderDocument();

    expect(await screen.findByRole("heading", { name: "docs/memoir.md" })).toBeInTheDocument();
    const mark = container.querySelector("mark");
    expect(mark?.textContent).toBe("Ada  translated\nthe (first) memoir");
    expect(scrollIntoView).toHaveBeenCalled();
    expect(container.querySelector("pre b")).toBeNull(); // never rendered as HTML
    expect(await screen.findByRole("link", { name: /Version 2, read/ })).toHaveAttribute(
      "href",
      "/world/documents/d2",
    );
    expect(screen.getByRole("link", { name: "Ada" })).toHaveAttribute(
      "href",
      "/world?entity=e1",
    );
    expect(
      await screen.findByRole("button", { name: "Delete docs/memoir.md" }),
    ).toBeInTheDocument();
  });

  it("says when the quote, or the whole text, is there no longer", async () => {
    window.location.hash = "#quote=Nobody+said+this";
    const { unmount } = renderDocument();
    expect(
      await screen.findByText("The quote is not in this text any more."),
    ).toBeInTheDocument();
    unmount();

    renderDocument({ text: null });
    expect(await screen.findByText("The text of this version is not available.")).toBeInTheDocument();
    expect(screen.getByText("“Nobody said this”")).toBeInTheDocument();
  });

  it("calls a speaker by number until a person names them, in this recording", async () => {
    let speakers: Record<string, string | null> = { "Speaker 1": null, "Speaker 2": "Bo" };
    const nameSpeaker = vi.fn((_id: string, label: string, name: string | null) => {
      speakers = { ...speakers, [label]: name };
      return Promise.resolve(speakers);
    });
    const { container } = renderDocument(
      {},
      {
        getWorldDocument: vi.fn(() =>
          Promise.resolve({
            ...memoir,
            title: "Meeting.m4a",
            text: "<!-- time 0:00:00 0:00:06 Speaker 1 -->\n\nShall we?\n\n<!-- time 0:01:05 0:01:09 Speaker 2 -->\n\nYes.",
            read_facts: [],
            speakers,
          }),
        ),
        nameSpeaker,
      },
    );
    const field = await screen.findByRole("textbox", { name: "Speaker 1" });
    const said = () => container.querySelector("pre")?.textContent;
    expect(said()).toContain("— 0:00:00, Speaker 1 —");
    expect(said()).toContain("— 0:01:05, Bo —");
    fireEvent.change(field, { target: { value: " Ada " } });
    fireEvent.click(screen.getByRole("button", { name: "Save the name of Speaker 1" }));
    await waitFor(() => expect(said()).toContain("— 0:00:00, Ada —"));
    expect(nameSpeaker).toHaveBeenCalledWith("d1", "Speaker 1", "Ada");
  });

  it.each(["Plan.docx", "Talk.pptx", "Prices.XLSX"])(
    "says that the file %s itself is not kept",
    async (title) => {
      renderDocument({ title, text: "Hello." });
      expect(await screen.findByText(/SCF doesn't keep the file itself/)).toBeInTheDocument();
    },
  );

  it("shows the pages of a file, and finds a table's row by its quote", async () => {
    window.location.hash = `#${new URLSearchParams({ quote: "| Plan | Price |\n| Large | 20 |" })}`;
    const { container } = renderDocument({
      title: "Prices.pdf",
      text: "<!-- page 1 -->\n\n| Plan | Price |\n| --- | --- |\n| Small | 10 |\n| Large | 20 |\n\n<!-- page 2 -->",
    });
    expect(await screen.findByText(/SCF doesn't keep the file itself/)).toBeInTheDocument();
    expect(container.querySelector("mark")?.textContent).toBe("| Large | 20 |");
    const text = container.querySelector("pre")?.textContent;
    expect(text).toContain("— page 1 —");
    expect(text).toContain("— page 2 —");
    expect(text).not.toContain("<!--");
  });

  it("says why a file could not be read, and reads it again", async () => {
    const retryDocumentFile = vi.fn(() => Promise.resolve(memoir));
    renderDocument(
      { text: null, index_state: "failed", index_error: "it is locked with a password" },
      { retryDocumentFile },
    );
    expect(
      await screen.findByText("This file could not be read: it is locked with a password."),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Read it again" }));
    await waitFor(() => expect(retryDocumentFile).toHaveBeenCalledWith("d1"));
  });
});

describe("Links tab", () => {
  const words = (part: Partial<ProposalOut>): ProposalOut => ({
    ...proposal,
    kind: "link",
    proposer_kind: "rule",
    proposer: "scf:link",
    rationale: "Same meaning.",
    gate: {},
    ...part,
  });
  const sitsIn = words({
    id: "w1",
    payload: {
      kind: "relation",
      phrase: "sits in",
      target_key: "owns",
      inverse: true,
    },
    uses: 12,
    quotes: ["Acme sits in Berlin."],
  });
  const weighs = words({
    id: "w2",
    kind: "vocabulary",
    payload: { kind: "relation", phrase: "weighs", key: "weighs" },
    rationale: "",
    uses: 1,
  });
  const relation = (key: string, label: string) => ({ key, label });

  const auto = (part: Partial<WorldAutoAcceptOut>): WorldAutoAcceptOut => ({
    kind: "link",
    enabled: false,
    n: 73,
    agreed: 73,
    bound: 0.95001,
    meets_bar: true,
    reversed: 0,
    stopped_at: null,
    stopped_why: null,
    ...part,
  });

  function linksClient(role = "member", more: MockClient = {}): ScfApiClient {
    return makeClient({
      me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
      listWorldProposals: vi.fn((query) =>
        Promise.resolve({ items: query?.automatic ? [] : [sitsIn, weighs] }),
      ),
      listWorldLinks: vi.fn(() =>
        Promise.resolve({
          items: [
            {
              id: "l1",
              kind: "relation",
              phrase: "is owned by",
              target_key: "owns",
              inverse: true,
              state: "stale",
              decided_by: "u9",
              decided_by_name: "Ada Lovelace",
              created_at: "2026-01-03T00:00:00Z",
            },
          ],
        }),
      ),
      listWorldClasses: vi.fn(() => Promise.resolve({ items: [] })),
      listWorldRelations: vi.fn(() =>
        Promise.resolve({
          items: [relation("owns", "owns"), relation("based_in", "based in")],
        }),
      ),
      checkWorldVocabulary: vi.fn(() => Promise.resolve({ items: [] })),
      undoWorldLink: vi.fn(() => Promise.resolve({})),
      getWorldUpkeep: vi.fn(() => Promise.resolve({ calls_per_day: 0 })),
      setWorldUpkeep: vi.fn(() => Promise.resolve({})),
      getWorldAutoAccept: vi.fn(() => Promise.resolve({ items: [auto({})] })),
      setWorldAutoAccept: vi.fn(() => Promise.resolve({})),
      getWorldAgreement: vi.fn(() =>
        Promise.resolve({
          items: [
            {
              kind: "link",
              n: 73,
              agreed: 73,
              bound: 0.95001,
              meets_bar: true,
              rejects: 4,
              rejects_agreed: 3,
            },
            {
              kind: "merge",
              n: 0,
              agreed: 0,
              bound: null,
              meets_bar: false,
              rejects: 0,
              rejects_agreed: 0,
            },
          ],
        }),
      ),
      ...more,
    });
  }

  async function openLinks(client: ScfApiClient) {
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Links" }));
    await screen.findByRole("heading", { name: "Words to decide" });
  }

  it("shows the words to decide with their quotes and what they affect", async () => {
    await openLinks(linksClient());
    expect(
      screen.getByText("“sits in” may mean owns, the other way round"),
    ).toBeInTheDocument();
    expect(screen.getByText("Affects 12 facts · Same meaning.")).toBeVisible();
    expect(screen.getByText("Acme sits in Berlin.")).toBeInTheDocument();
    expect(screen.getByText("Affects 1 fact")).toBeInTheDocument();
    expect(
      screen.getByText(/Linked by Ada Lovelace · Changed since/),
    ).toBeInTheDocument();
  });

  it("shows and accepts what a table and a column of a database may mean", async () => {
    const suggestion = (id: string, said: object) =>
      words({
        id,
        payload: { database: "shop", ...said },
        rationale: "Same name.",
        uses: 0,
      });
    const client = linksClient("member", {
      listWorldProposals: vi.fn(() =>
        Promise.resolve({
          items: [
            suggestion("t1", { kind: "table", phrase: "public.firms", target_key: "company" }),
            suggestion("c1", { kind: "column", phrase: "public.firms.seat", target_key: "owns" }),
          ],
        }),
      ),
      listWorldClasses: vi.fn(() =>
        Promise.resolve({ items: [{ key: "company", label: "Company" }] }),
      ),
    });
    await openLinks(client);
    expect(
      screen.getByText("The table “public.firms” of the database shop may mean Company"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The column “public.firms.seat” of the database shop may mean owns"),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Affects no facts · Same name.")).toHaveLength(2);
    expect(screen.queryByLabelText("The other way round")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept “public.firms”" }));
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("t1", {
        accept: true,
        target_key: "company",
      }),
    );
  });

  it("accepts a link as something else", async () => {
    const client = linksClient();
    await openLinks(client);
    fireEvent.change(await screen.findByLabelText("Means"), {
      target: { value: "based_in" },
    });
    fireEvent.click(screen.getByLabelText("The other way round"));
    fireEvent.click(screen.getByRole("button", { name: "Accept “sits in”" }));
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("w1", {
        accept: true,
        target_key: "based_in",
        inverse: false,
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("heading", { name: "Words to decide" }),
      ).toHaveFocus(),
    );
  });

  it("adds what is missing, and asks why before it rejects it", async () => {
    const client = linksClient();
    await openLinks(client);
    fireEvent.click(await screen.findByRole("button", { name: "Add “weighs”" }));
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenCalledWith("w2", {
        accept: true,
      }),
    );
    const card = screen
      .getByText(/“weighs” is not in the vocabulary/)
      .closest("li") as HTMLElement;
    const reject = within(card).getByRole("button", { name: "Reject “weighs”" });
    fireEvent.click(reject);
    expect(within(card).getByRole("alert")).toHaveTextContent(
      "Say why you reject it.",
    );
    fireEvent.change(
      within(card).getByLabelText("Reason (required to reject)"),
      { target: { value: "Not needed" } },
    );
    fireEvent.click(reject);
    await waitFor(() =>
      expect(client.decideWorldProposal).toHaveBeenLastCalledWith("w2", {
        accept: false,
        reason: "Not needed",
      }),
    );
  });

  it("puts the words in the order asked for", async () => {
    const client = linksClient();
    await openLinks(client);
    const sorts = () =>
      vi
        .mocked(client.listWorldProposals)
        .mock.calls.filter(([query]) => !query?.automatic)
        .map(([query]) => query?.sort);
    expect(sorts()).toEqual(["uses"]);
    fireEvent.change(await screen.findByLabelText("Order"), {
      target: { value: "oldest" },
    });
    await waitFor(() => expect(sorts()).toEqual(["uses", "oldest"]));
  });

  it("undoes a link", async () => {
    const client = linksClient();
    await openLinks(client);
    fireEvent.click(
      await screen.findByRole("button", { name: "Undo “is owned by”" }),
    );
    await waitFor(() =>
      expect(client.undoWorldLink).toHaveBeenCalledWith("l1"),
    );
  });

  it("offers nothing to decide to a viewer, and the limit to an admin only", async () => {
    await openLinks(linksClient("viewer"));
    expect(screen.queryByRole("button", { name: /Accept|Reject|Undo/ })).toBeNull();
    expect(screen.queryByLabelText(/Model calls a day/)).toBeNull();
  });

  it("shows an admin how often SCF is right, and what it thought of a link", async () => {
    const client = linksClient("admin", {
      decideWorldProposal: vi.fn(() =>
        Promise.resolve({
          proposal: {
            ...sitsIn,
            status: "accepted",
            opinion: { verdict: "unsure", confidence: 0.4, reason: "" },
          },
          fact: null,
        }),
      ),
    });
    await openLinks(client);
    expect(
      await screen.findByRole("row", { name: /^Links 73 of 73 95.0% Yes 3 of 4/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("row", { name: "Merges 0 of 0 Nothing yet Not yet 0 of 0 A person decides" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept “sits in”" }));
    expect(await screen.findByText(/SCF wasn't sure/)).toHaveTextContent(
      "Accepted. SCF wasn't sure about it (40% sure).",
    );
  });

  const itself = { name: "SCF accepts easy links by itself" };

  it("lets an admin have SCF accept easy links by itself, and says why not", async () => {
    const client = linksClient("admin", {
      setWorldAutoAccept: vi.fn(() => Promise.reject(new Error("Not often enough"))),
    });
    await openLinks(client);
    const box = await screen.findByRole("checkbox", itself);
    expect(box).not.toBeChecked();
    fireEvent.click(box);
    await waitFor(() =>
      expect(client.setWorldAutoAccept).toHaveBeenCalledWith("link", true),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Not often enough");
  });

  it("can't be switched on below the bar, and says why it stopped", async () => {
    const stopped = auto({
      meets_bar: false,
      stopped_at: "2026-01-03T00:00:00Z",
      stopped_why: "people reversed 2 of its decisions within 7 days",
    });
    await openLinks(
      linksClient("admin", {
        getWorldAutoAccept: vi.fn(() => Promise.resolve({ items: [stopped] })),
      }),
    );
    expect(await screen.findByRole("checkbox", itself)).toBeDisabled();
    expect(screen.getByText(/Stopped .*: people reversed 2/)).toBeInTheDocument();
  });

  it("lists what SCF accepted by itself, to take back", async () => {
    const accepted = words({
      kind: "fact",
      status: "accepted",
      automatic: true,
      decided_by: "policy:world-auto@1",
      decided_at: "2026-01-03T00:00:00Z",
    });
    const statement = { subject_name: "Acme", phrase: "is in" };
    const facts = [
      { id: "a1", value: "Berlin", fact_id: "f1", reversed_at: null },
      { id: "a2", value: "Oslo", fact_id: "f2", reversed_at: "2026-01-04T00:00:00Z" },
    ].map(({ value, ...part }) => ({
      ...accepted,
      ...part,
      payload: { statement: { ...statement, value } },
    }));
    const client = linksClient("member", {
      listWorldProposals: vi.fn((query) =>
        Promise.resolve({ items: query?.automatic ? facts : [] }),
      ),
      withdrawWorldFact: vi.fn(() => Promise.resolve({})),
    });
    await openLinks(client);
    expect(
      await screen.findByRole("heading", { name: "Accepted by SCF itself" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Taken back/)).toBeInTheDocument();
    const buttons = screen.getAllByRole("button", { name: /Withdraw/ });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    await waitFor(() =>
      expect(client.withdrawWorldFact).toHaveBeenCalledWith("f1", { reason: "not_true" }),
    );
  });

  it("lets an admin set the daily limit", async () => {
    const client = linksClient("admin");
    await openLinks(client);
    const field = await screen.findByLabelText(/Model calls a day/);
    expect(field).toHaveValue("0");
    fireEvent.change(field, { target: { value: "50" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(client.setWorldUpkeep).toHaveBeenCalledWith(50));
    expect(await screen.findByText("Saved")).toBeInTheDocument();
  });
});

describe("Rules tab", () => {
  const risk = {
    key: "risk",
    name: "Risky supplier",
    definition: {
      class: "supplier",
      when: {
        match: "all" as const,
        conditions: [{ field: "contract", op: "is_null", value: null }],
        groups: [],
      },
      then: { label: "at risk" },
      include_plans: false,
    },
    enabled: false,
    version: 1,
    problem: "it looks at more than 10,000 things",
  };
  const found = {
    items: [
      {
        rule: "risk",
        thing: { id: "e9", label: "Acme", type_key: "supplier" },
        facts: [{ fact_id: "f1", subject_id: "e9", text: "Acme owes €12k" }],
      },
    ],
    total: 1,
    unclear: 2,
    problem: null,
    next_cursor: null,
  };
  const relation = (key: string, label: string, more = {}) => ({
    key,
    label,
    kind: "state",
    range_class: "value",
    value_type: "text",
    ...more,
  });

  function rulesClient(role = "member", more: MockClient = {}): ScfApiClient {
    return makeClient({
      me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
      listWorldRules: vi.fn(() => Promise.resolve({ items: [risk] })),
      listWorldRuleMatches: vi.fn(() => Promise.resolve(found)),
      previewWorldRule: vi.fn(() => Promise.resolve(found)),
      createWorldRule: vi.fn(() => Promise.resolve(risk)),
      updateWorldRule: vi.fn(() => Promise.resolve(risk)),
      listWorldClasses: vi.fn(() =>
        Promise.resolve({ items: [{ key: "supplier", label: "Supplier" }] }),
      ),
      listWorldRelations: vi.fn(() =>
        Promise.resolve({
          items: [
            relation("contract", "has contract"),
            relation("owes", "owes", { value_type: "amount" }),
            relation("known_as", "known as"),
            relation("label", "label"),
          ],
        }),
      ),
      checkWorldVocabulary: vi.fn(() => Promise.resolve({ items: [] })),
      ...more,
    });
  }

  async function openRules(client: ScfApiClient) {
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "Rules" }));
    await screen.findByText("Risky supplier");
  }

  it("shows what a rule matches, with the facts, and why it gave nothing", async () => {
    await openRules(rulesClient());
    expect(screen.getByText(/looks at more than 10,000 things/)).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Matches of Risky supplier" }),
    );
    expect(await screen.findByText("Acme owes €12k")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "1 match · of 2 more, the facts can't tell",
    );
  });

  it("switches a rule on only after what it matches was seen", async () => {
    const client = rulesClient();
    await openRules(client);
    fireEvent.click(
      await screen.findByRole("button", { name: "Change Risky supplier" }),
    );
    const dialog = screen.getByRole("dialog");
    const on = within(dialog).getByLabelText("On");
    expect(on).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await within(dialog).findByText("Acme owes €12k");
    expect(client.previewWorldRule).toHaveBeenCalledWith({
      definition: risk.definition,
      key: "risk",
    });
    expect(on).toBeEnabled();
    fireEvent.click(on);

    // Another rule than the one that was seen.
    fireEvent.change(within(dialog).getByLabelText("Label"), {
      target: { value: "watch" },
    });
    expect(on).toBeDisabled();
    expect(on).not.toBeChecked();
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(on).toBeEnabled());
    fireEvent.click(on);
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(client.updateWorldRule).toHaveBeenCalledWith("risk", {
        name: "Risky supplier",
        definition: { ...risk.definition, then: { label: "watch" } },
        enabled: true,
      }),
    );
  });

  it("makes a rule of rows, and says why one can't work", async () => {
    const client = rulesClient("member", {
      createWorldRule: vi.fn(() =>
        Promise.reject(new ApiError(422, "failed", { detail: "'owes.sum' needs an amount" })),
      ),
    });
    await openRules(client);
    fireEvent.click(await screen.findByRole("button", { name: "Add a rule" }));
    const dialog = within(screen.getByRole("dialog"));
    const pick = (label: string, value: string) =>
      fireEvent.change(dialog.getByLabelText(label), { target: { value } });
    pick("Key", "big");
    pick("Name", "Big");
    pick("When", "none");
    pick("Relation", "owes");
    pick("Look at", "sum");
    pick("Which", "gt");
    pick("Compared with", "a lot");
    pick("Label", "small");
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(client.createWorldRule).toHaveBeenCalledWith({
        key: "big",
        name: "Big",
        definition: {
          class: "supplier",
          when: {
            match: "none",
            conditions: [{ field: "owes.sum", op: "gt", value: "a lot" }],
            groups: [],
          },
          then: { label: "small" },
          include_plans: false,
        },
        enabled: false,
      }),
    );
    expect(await dialog.findByRole("alert")).toHaveTextContent(
      "'owes.sum' needs an amount",
    );
  });

  it("offers a viewer nothing to change", async () => {
    await openRules(rulesClient("viewer"));
    expect(
      screen.queryByRole("button", { name: /Add a rule|Change|Remove/ }),
    ).toBeNull();
  });
});

describe("What if", () => {
  const plan = {
    id: "s1",
    name: "Move to Paris",
    at: "2026-03-01T00:00:00Z",
    as_of: "2026-02-01T00:00:00Z",
    started_at: "2026-02-01T00:00:00Z",
    owner_name: "Sam",
    can_edit: true,
    changes: [
      {
        action: "change" as const,
        fact_id: "f2",
        fact: "Ada Lovelace born in London",
        text: "Ada Lovelace born in Paris",
        statement: { subject_id: "e1", phrase: "born in", value: "Paris" },
      },
      {
        action: "add" as const,
        fact_id: null,
        fact: null,
        text: null,
        statement: null,
      },
    ],
  };
  const dates = {
    valid_from: "1815-01-01T00:00:00Z",
    valid_from_precision: "year",
    valid_to: null,
    valid_to_precision: "unknown",
  };
  const subject = { id: "e1", label: "Ada Lovelace", type_key: "person" };
  const result = {
    refused: null,
    problems: ["the rule busy looks at too much"],
    added: [
      {
        text: "Ada Lovelace lives in France",
        subject,
        ...dates,
        rule: "transitive",
        because: ["Ada Lovelace born in Paris", "Paris in France"],
      },
    ],
    gone: [
      {
        text: "Ada Lovelace born in London",
        subject,
        ...dates,
        rule: null,
        because: [],
      },
    ],
    conflicts: [
      {
        kind: "functional_overlap",
        detail: "Two different birthplaces.",
        facts: ["Ada Lovelace born in Paris", "Ada Lovelace born in York"],
      },
    ],
    specs: [{ spec_key: "SPEC-7", name: "Birth notices", version: 3 }],
    changed: {
      items: [
        {
          kind: "asserted",
          fact_id: "f8",
          occurred_at: "2026-02-03T00:00:00Z",
          reason: null,
          old_value: null,
          new_value: "Rome",
          fact: fact({ id: "f8", phrase: "visited" }),
        },
      ],
      things: { e1: subject },
      next_cursor: null,
    },
  };

  function scenarioClient(role = "member", more: MockClient = {}) {
    const mine = role !== "viewer";
    return makeClient({
      me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role })),
      listWorldScenarios: vi.fn(() =>
        Promise.resolve({ items: [{ ...plan, can_edit: mine }] }),
      ),
      getWorldScenario: vi.fn(() =>
        Promise.resolve({ ...plan, can_edit: mine }),
      ),
      getWorldScenarioResult: vi.fn(() => Promise.resolve(result)),
      createWorldScenario: vi.fn(() =>
        Promise.resolve({ ...plan, id: "s2", changes: [] }),
      ),
      setWorldScenarioChanges: vi.fn(() => Promise.resolve(plan)),
      deleteWorldScenario: vi.fn(() => Promise.resolve()),
      suggestWorldScenario: vi.fn(() =>
        Promise.resolve({ proposal_ids: ["p1", "p2"] }),
      ),
      listWorldClasses: vi.fn(() => Promise.resolve({ items: [] })),
      listWorldRelations: vi.fn(() =>
        Promise.resolve({
          items: [
            {
              key: "born_in",
              label: "born in",
              range_class: "value",
              value_type: "text",
            },
          ],
        }),
      ),
      checkWorldVocabulary: vi.fn(() => Promise.resolve({ items: [] })),
      ...more,
    });
  }

  async function openPlan(client: ScfApiClient) {
    renderView(client);
    fireEvent.click(screen.getByRole("tab", { name: "What if" }));
    fireEvent.change(await screen.findByLabelText("Scenario"), {
      target: { value: "s1" },
    });
    await screen.findByRole("heading", { name: "Would be so" });
  }

  it("shows the changes, and all that would follow from them", async () => {
    await openPlan(scenarioClient());

    expect(
      screen.getByText("Scenario: nothing here is real"),
    ).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Changes" })).toHaveTextContent(
      "Change: Ada Lovelace born in London → Ada Lovelace born in Paris",
    );
    const follows = screen.getByRole("region", { name: "What would follow" });
    for (const text of [
      /Ada Lovelace lives in France/,
      /Because the relation carries on from thing to thing, from: Ada Lovelace born in Paris; Paris in France/,
      /^Ada Lovelace born in London/,
      /Ada Lovelace born in Paris and Ada Lovelace born in York/,
      /Birth notices/,
      /the rule busy looks at too much/,
      /Ada Lovelace visited: nothing → Rome/,
    ]) {
      expect(within(follows).getAllByText(text).length).toBeGreaterThan(0);
    }
    expect(await seriousAxeViolations()).toEqual([]);
  });

  it("says which limit it goes over, and shows no half result", async () => {
    renderView(
      scenarioClient("member", {
        getWorldScenarioResult: vi.fn(() =>
          Promise.resolve({
            ...result,
            refused: "This took longer than 30 seconds to work out.",
          }),
        ),
      }),
    );
    fireEvent.click(screen.getByRole("tab", { name: "What if" }));
    fireEvent.change(await screen.findByLabelText("Scenario"), {
      target: { value: "s1" },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This took longer than 30 seconds",
    );
    expect(screen.queryByRole("heading", { name: "Would be so" })).toBeNull();
    expect(screen.queryByText(/What really changed/)).toBeNull();
  });

  it("adds a fact beside the changes that are there, and undoes one", async () => {
    const client = scenarioClient();
    await openPlan(client);
    const kept = {
      action: "change",
      fact_id: "f2",
      statement: plan.changes[0].statement,
    };

    const dialog = await open("Add a fact");
    fireEvent.change(dialog.getByLabelText("Thing"), {
      target: { value: "Byron" },
    });
    await dialog.findByRole("option", { name: "born in" });
    fireEvent.change(dialog.getByLabelText("Relation"), {
      target: { value: "born_in" },
    });
    fireEvent.change(dialog.getByLabelText("Value"), {
      target: { value: "Dover" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() =>
      expect(client.setWorldScenarioChanges).toHaveBeenCalledWith("s1", [
        kept,
        {
          action: "add",
          fact_id: null,
          statement: {
            subject: "Byron",
            phrase: "born in",
            predicate_key: "born_in",
            valid_from: null,
            valid_to: null,
            value: "Dover",
          },
        },
      ]),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(
      screen.getByRole("button", {
        name: "Undo: Ada Lovelace born in London → Ada Lovelace born in Paris",
      }),
    );
    await waitFor(() =>
      expect(client.setWorldScenarioChanges).toHaveBeenLastCalledWith("s1", []),
    );
  });

  it("starts from a fact and the moments that are set, and leaves the fact as it is", async () => {
    const client = scenarioClient();
    await selectAda(client);
    fireEvent.change(screen.getByLabelText("Known as of (as_of)"), {
      target: { value: "2026-01-05T10:00" },
    });

    const dialog = await open("What if: born in London");
    fireEvent.change(dialog.getByLabelText("What if"), {
      target: { value: "change" },
    });
    fireEvent.change(dialog.getByLabelText("Value"), {
      target: { value: "Paris" },
    });
    fireEvent.change(dialog.getByLabelText("Its name"), {
      target: { value: "Paris" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "See what follows" }));

    await screen.findByText("Scenario: nothing here is real");
    expect(client.createWorldScenario).toHaveBeenCalledWith({
      name: "Paris",
      at: undefined,
      as_of: new Date("2026-01-05T10:00").toISOString(),
    });
    expect(client.setWorldScenarioChanges).toHaveBeenCalledWith("s2", [
      {
        action: "change",
        fact_id: "f2",
        statement: expect.objectContaining({ subject_id: "e1", value: "Paris" }),
      },
    ]);
    expect(client.getWorldScenario).toHaveBeenCalledWith("s2");
    expect(screen.getAllByRole("heading", { name: "What if" })[0]).toHaveFocus();
  });

  it("keeps no new scenario when the fact can't go in it", async () => {
    const client = scenarioClient("member", {
      setWorldScenarioChanges: vi.fn(() =>
        Promise.reject(new ApiError(422, "no", { detail: "not this one" })),
      ),
    });
    await selectAda(client);
    const dialog = await open("What if: born in London");
    fireEvent.change(dialog.getByLabelText("Its name"), {
      target: { value: "Gone" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "See what follows" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("not this one");
    expect(client.deleteWorldScenario).toHaveBeenCalledWith("s2");
  });

  it("turns into suggestions, and is thrown away, each only when asked", async () => {
    const client = scenarioClient();
    await openPlan(client);

    let dialog = await open("Turn into suggestions");
    expect(client.suggestWorldScenario).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("button", { name: "Suggest" }));
    expect(
      await screen.findByText("2 suggestions wait on the Proposals tab."),
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    dialog = await open("Throw away");
    fireEvent.click(dialog.getByRole("button", { name: "Throw away" }));
    await waitFor(() =>
      expect(screen.queryByText("Scenario: nothing here is real")).toBeNull(),
    );
    expect(client.deleteWorldScenario).toHaveBeenCalledWith("s1");
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "What if" })).toHaveFocus(),
    );
  });

  it("lets a viewer read one, and change nothing", async () => {
    await openPlan(scenarioClient("viewer"));
    for (const name of [
      "Start a scenario",
      "Add a fact",
      "Turn into suggestions",
      "Throw away",
      /^Undo/,
    ]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
  });
});

describe("export (#776)", () => {
  it("gives an admin a download of the facts at the moment that is set, or the vocabulary", async () => {
    renderView(makeClient({ me: vi.fn(() => Promise.resolve({ role: "admin" })) }));
    fireEvent.click(await screen.findByText("Export"));
    const download = screen.getByRole("link", { name: "Download" });
    expect(download).toHaveAttribute("href", "http://api.test/world/export?format=turtle");

    fireEvent.change(screen.getByLabelText("Known as of (as_of)"), {
      target: { value: "2026-05-01T10:00" },
    });
    fireEvent.change(screen.getByLabelText("Format"), { target: { value: "jsonld" } });
    const asOf = encodeURIComponent(new Date("2026-05-01T10:00").toISOString());
    expect(download).toHaveAttribute(
      "href",
      `http://api.test/world/export?format=jsonld&as_of=${asOf}`,
    );
    fireEvent.change(screen.getByLabelText("What"), { target: { value: "vocabulary" } });
    expect(download).toHaveAttribute("href", "http://api.test/world/export/ontology?format=jsonld");
    expect(await seriousAxeViolations()).toEqual([]);
  });

  it("is not there for a member", async () => {
    await selectAda(makeClient());
    expect(screen.queryByText("Export")).toBeNull();
  });
});
