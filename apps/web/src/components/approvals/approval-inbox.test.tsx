import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { act, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CommandPaletteProvider } from "@/components/command-palette";
import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type {
  ApprovalContext,
  ApprovalSummary,
  HeldOutScenario,
} from "@/lib/api/types";

import { ApprovalInbox } from "./approval-inbox";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const gates: ApprovalSummary[] = [
  {
    id: "a1",
    gate_type: "pr",
    status: "pending",
    title: "Merge auth refactor",
    risk_level: "warning",
    requested_actor: "agent:1111",
    requested_at: "2026-07-05T11:00:00Z",
  },
  {
    id: "a2",
    gate_type: "deploy",
    status: "pending",
    title: "Promote to production",
    risk_level: "critical",
    requested_actor: "system",
    requested_at: "2026-07-05T10:00:00Z",
  },
];

function contextFor(id: string): ApprovalContext {
  return {
    approval_id: id,
    gate_type: "pr",
    goal: "Ship the passwordless auth refactor",
    risk_flags: [],
    available_actions: ["approve", "reject", "request_changes", "escalate"],
  };
}

function makeClient(overrides: Partial<ScfApiClient> = {}): ScfApiClient {
  return {
    listApprovals: vi.fn(() => Promise.resolve(gates)),
    approvalCount: vi.fn(() => Promise.resolve({ count: gates.length })),
    getApprovalContext: vi.fn((id: string) => Promise.resolve(contextFor(id))),
    listApprovalDecisions: vi.fn(() => Promise.resolve([])),
    decideApproval: vi.fn((id: string) =>
      Promise.resolve({
        approval_id: id,
        status: "approved" as const,
        outcome: { completed: true },
      }),
    ),
    ...overrides,
  } as unknown as ScfApiClient;
}

function renderInbox(client: ScfApiClient, linkedId?: string, enableRealtime = false) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <CommandPaletteProvider>{children}</CommandPaletteProvider>
      </QueryClientProvider>
    );
  }
  return render(
    <ApprovalInbox client={client} linkedId={linkedId} enableRealtime={enableRealtime} />,
    { wrapper: Wrapper },
  );
}

describe("ApprovalInbox", () => {
  it("renders the queue and auto-selects the first gate's review panel", async () => {
    renderInbox(makeClient());
    expect(await screen.findByTestId("review-panel")).toBeInTheDocument();
    // The detail header (h2) reflects the first, highest-risk gate.
    expect(
      screen.getByRole("heading", { level: 2, name: /merge auth refactor/i }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("pending-count")).toHaveTextContent("2 pending");
  });

  it("says beforehand why a person can't decide a gate, and sends nothing", async () => {
    const reason = "your runner made this change, so another person must decide it";
    const client = makeClient({
      listApprovals: vi.fn(() => Promise.resolve([{ ...gates[0], cannot_decide: reason }])),
    });
    renderInbox(client);
    await screen.findByTestId("review-panel");

    expect(screen.getByTestId("cannot-decide")).toHaveTextContent(
      `You can't decide this gate: ${reason}.`,
    );
    expect(screen.getByTestId("approval-row-a1")).toHaveTextContent("You can't decide this");
    expect(screen.getByTestId("decision-approve")).toBeDisabled();
    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "x" });
    expect(client.decideApproval).not.toHaveBeenCalled();
    expect(screen.queryByTestId("reason-composer")).not.toBeInTheDocument();
  });

  it("opens the gate the link names, not the top of the queue", async () => {
    renderInbox(makeClient(), "a2");
    await screen.findByTestId("review-panel");
    expect(
      screen.getByRole("heading", { level: 2, name: /promote to production/i }),
    ).toBeInTheDocument();
  });

  it("never shows another gate in place of a linked one that is gone", async () => {
    const client = makeClient();
    renderInbox(client, "decided-already");

    expect(await screen.findByTestId("link-gone")).toBeInTheDocument();
    expect(screen.queryByTestId("decision-bar")).not.toBeInTheDocument();
    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
    expect(client.decideApproval).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("approval-row-a1"));
    expect(await screen.findByTestId("review-panel")).toBeInTheDocument();
  });

  it("moves on to the next gate once the linked one is decided", async () => {
    const client = makeClient();
    renderInbox(client, "a2");
    await screen.findByTestId("review-panel");

    vi.mocked(client.listApprovals).mockResolvedValue([gates[0]]);
    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });

    expect(
      await screen.findByRole("heading", { level: 2, name: /merge auth refactor/i }),
    ).toBeInTheDocument();
    expect(client.decideApproval).toHaveBeenCalledWith("a2", expect.anything());
  });

  describe("live", () => {
    const specGate: ApprovalSummary = {
      ...gates[0],
      id: "s1",
      gate_type: "spec",
      title: "Build login",
      workflow_run_id: "w1",
    };
    const planGate: ApprovalSummary = { ...specGate, id: "p1", gate_type: "plan" };
    let listeners: ((event: unknown) => void)[] = [];

    function gateOpens(client: ScfApiClient, queue: ApprovalSummary[]) {
      vi.mocked(client.listApprovals).mockResolvedValue(queue);
      act(() => {
        for (const listener of listeners) {
          listener({ data: JSON.stringify({ type: "approval.requested" }) });
        }
      });
    }

    beforeEach(() => {
      listeners = [];
      vi.stubGlobal(
        "WebSocket",
        class {
          addEventListener(type: string, listener: (event: unknown) => void) {
            if (type === "message") listeners.push(listener);
          }
          removeEventListener() {}
          close() {}
        },
      );
    });
    afterEach(() => vi.unstubAllGlobals());

    it("says the run goes on and offers its next approval when it opens", async () => {
      const client = makeClient({ listApprovals: vi.fn(() => Promise.resolve([specGate, gates[1]])) });
      renderInbox(client, "s1", true);
      await screen.findByTestId("review-panel");

      vi.mocked(client.listApprovals).mockResolvedValue([gates[1]]);
      fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
      const status = screen.getByTestId("run-goes-on");
      await waitFor(() => expect(status).toHaveTextContent(/approved: the run goes on/i));
      expect(status).toHaveAttribute("role", "status");
      expect(within(status).queryByRole("button")).toBeNull();

      gateOpens(client, [gates[1], planGate]);
      fireEvent.click(await within(status).findByRole("button", { name: /next approval: plan/i }));
      expect(
        await screen.findByRole("heading", { level: 2, name: /build login/i }),
      ).toBeInTheDocument();
      expect(status).toHaveTextContent("Its next approval is open: Plan.");
    });

    it("does not say the run goes on when the approval did not move it", async () => {
      const client = makeClient({
        listApprovals: vi.fn(() => Promise.resolve([specGate])),
        decideApproval: vi.fn((id: string) =>
          Promise.resolve({
            approval_id: id,
            status: "approved" as const,
            outcome: { completed: false },
          }),
        ),
      });
      renderInbox(client);
      await screen.findByTestId("review-panel");
      fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
      await waitFor(() =>
        expect(screen.getByTestId("run-goes-on")).toHaveTextContent(/^Decision recorded\./),
      );
    });

    it("keeps the gate under review when a riskier one arrives", async () => {
      const client = makeClient({ listApprovals: vi.fn(() => Promise.resolve([specGate])) });
      renderInbox(client, undefined, true);
      await screen.findByTestId("review-panel");

      gateOpens(client, [gates[1], specGate]);
      await screen.findByTestId("approval-row-a2");
      fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
      await waitFor(() =>
        expect(client.decideApproval).toHaveBeenCalledWith("s1", expect.anything()),
      );
    });

    it("never swaps a gate decided elsewhere for another one", async () => {
      const client = makeClient({ listApprovals: vi.fn(() => Promise.resolve([specGate])) });
      renderInbox(client, undefined, true);
      await screen.findByTestId("review-panel");

      gateOpens(client, [gates[1]]);
      expect(await screen.findByTestId("link-gone")).toBeInTheDocument();
      fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
      expect(client.decideApproval).not.toHaveBeenCalled();
    });
  });

  it("moves the selection with the j key (keyboard-first)", async () => {
    renderInbox(makeClient());
    await screen.findByTestId("review-panel");

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "j" });

    expect(
      await screen.findByRole("heading", {
        level: 2,
        name: /promote to production/i,
      }),
    ).toBeInTheDocument();
  });

  it("approves the selected gate with the 'a' shortcut", async () => {
    const client = makeClient();
    renderInbox(client);
    await screen.findByTestId("review-panel");

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });

    await waitFor(() =>
      expect(client.decideApproval).toHaveBeenCalledWith("a1", {
        decision: "approve",
        note: null,
      }),
    );
  });

  it("asks before approving a gate whose details are missing", async () => {
    const client = makeClient({
      getApprovalContext: vi.fn((id: string) =>
        Promise.resolve({ ...contextFor(id), details_missing: "SCF kept no plan." }),
      ),
    });
    renderInbox(client);
    expect(await screen.findByTestId("details-missing")).toHaveTextContent(
      "SCF kept no plan.",
    );

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
    expect(await screen.findByTestId("reason-composer")).toBeInTheDocument();
    expect(client.decideApproval).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("confirm-decision"));
    await waitFor(() =>
      expect(client.decideApproval).toHaveBeenCalledWith("a1", {
        decision: "approve",
        note: null,
      }),
    );
  });

  it("takes a context that cannot load as missing details", async () => {
    const client = makeClient({
      getApprovalContext: vi.fn(() => Promise.reject(new Error("down"))),
    });
    renderInbox(client);
    expect(
      await screen.findByRole("button", { name: /approve without details/i }),
    ).toBeInTheDocument();
  });

  it("decides nothing while the details are loading", async () => {
    const client = makeClient({
      getApprovalContext: vi.fn(() => new Promise<ApprovalContext>(() => {})),
    });
    renderInbox(client);
    expect(await screen.findByTestId("decision-approve")).toBeDisabled();

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "a" });
    expect(client.decideApproval).not.toHaveBeenCalled();
  });

  it("approves with the reason typed in the decision bar", async () => {
    const client = makeClient();
    renderInbox(client);
    await screen.findByTestId("review-panel");

    fireEvent.change(screen.getByLabelText(/reason \(optional\)/i), {
      target: { value: "  staging relay, agreed with ops  " },
    });
    fireEvent.click(screen.getByTestId("decision-approve"));

    await waitFor(() =>
      expect(client.decideApproval).toHaveBeenCalledWith("a1", {
        decision: "approve",
        note: "staging relay, agreed with ops",
      }),
    );
  });

  it("rejects without a reason when the field is left empty", async () => {
    const client = makeClient();
    renderInbox(client);
    await screen.findByTestId("review-panel");

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "x" });
    fireEvent.click(await screen.findByTestId("confirm-decision"));

    await waitFor(() =>
      expect(client.decideApproval).toHaveBeenCalledWith("a1", {
        decision: "reject",
        note: null,
      }),
    );
  });

  it.each(["approval a1 is already approved", "this approver has already voted on this gate"])(
    "says why the server refused a decision: %s (#870)",
    async (detail) => {
      const client = makeClient({
        decideApproval: vi.fn(() => Promise.reject(new ApiError(409, "conflict", { detail }))),
      });
      renderInbox(client);
      await screen.findByTestId("review-panel");
      fireEvent.click(screen.getByTestId("decision-approve"));

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(`Couldn't record the decision: ${detail}.`);
    },
  );

  it("links a gate's undecided held-out scenarios, and decides them", async () => {
    const draft: HeldOutScenario = {
      id: "s1",
      task_id: "t1",
      title: "Refuses a reused sign-in link",
      files: [{ path: "tests/test_reuse.py", content: "def test_reuse(): ..." }],
      command: "pytest tests/test_reuse.py",
      state: "draft",
    };
    let state = "draft";
    const client = makeClient({
      decideApproval: vi.fn(() =>
        Promise.reject(
          new ApiError(409, "conflict", {
            detail: { error: "held_out_scenarios_undecided", scenario_ids: ["s1"] },
          }),
        ),
      ),
      getApproval: vi.fn(() => Promise.resolve({ ...gates[0], workspace_id: "w1", task_id: "t1" })),
      listHeldOutScenarios: vi.fn(() =>
        Promise.resolve([
          { ...draft, state },
          { ...draft, id: "s2", title: "Another run's" },
        ]),
      ),
      decideHeldOutScenario: vi.fn(() => {
        state = "approved";
        return Promise.resolve({ ...draft, state });
      }),
    } as Partial<ScfApiClient>);
    renderInbox(client);
    await screen.findByTestId("review-panel");
    fireEvent.click(screen.getByTestId("decision-approve"));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("held-out scenarios need a decision first");
    expect(alert).not.toHaveTextContent("already resolved");
    const section = await screen.findByRole("region", { name: "Held-out scenarios" });
    expect(screen.getByRole("link", { name: "Decide them" })).toHaveAttribute(
      "href",
      `#${section.id}`,
    );
    expect(await screen.findByText("pytest tests/test_reuse.py")).toBeInTheDocument();
    expect(screen.queryByText("Another run's")).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Approve scenario: Refuses a reused sign-in link" }),
    );
    expect(await screen.findByText(/all of them are decided/i)).toBeInTheDocument();
    expect(client.decideHeldOutScenario).toHaveBeenCalledWith("t1", "s1", "approve");
  });

  it("opens the reason composer on 'x' and rejects with a note", async () => {
    const client = makeClient();
    renderInbox(client);
    await screen.findByTestId("review-panel");

    fireEvent.keyDown(screen.getByTestId("approval-inbox"), { key: "x" });

    const textarea = await screen.findByLabelText(/reason for rejecting/i);
    fireEvent.change(textarea, { target: { value: "credential store risk" } });
    fireEvent.click(screen.getByTestId("confirm-decision"));

    await waitFor(() =>
      expect(client.decideApproval).toHaveBeenCalledWith("a1", {
        decision: "reject",
        note: "credential store risk",
      }),
    );
  });

  it("filters to the reviewer's own gates via the toggle", async () => {
    const client = makeClient();
    renderInbox(client);
    await screen.findByTestId("review-panel");

    fireEvent.click(screen.getByRole("button", { name: /assigned to me/i }));

    await waitFor(() =>
      expect(client.listApprovals).toHaveBeenCalledWith({
        status: "pending",
        mine: true,
      }),
    );
  });

  it("shows the empty state when the queue is clear", async () => {
    const client = makeClient({
      listApprovals: vi.fn(() => Promise.resolve([])),
    });
    renderInbox(client);
    expect(await screen.findByTestId("empty-queue")).toBeInTheDocument();
    expect(screen.getByText(/queue is clear/i)).toBeInTheDocument();
  });

  it("degrades gracefully when the approvals API errors", async () => {
    const client = makeClient({
      listApprovals: vi.fn(() => Promise.reject(new Error("offline"))),
    });
    renderInbox(client);
    expect(
      await screen.findByText(/live approvals are unavailable/i),
    ).toBeInTheDocument();
  });
});
