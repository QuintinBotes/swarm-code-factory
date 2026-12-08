import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type ScfApiClient } from "@/lib/api/client";
import type { AgentRunSummary, PmConnection, Principal } from "@/lib/api/types";

import { RunList } from "./run-list";

const push = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }),
}));

const RUN: AgentRunSummary = {
  id: "11111111-1111-4111-8111-111111111111",
  status: "succeeded",
  tracker_ref: "github_issues:acme/widgets#7",
  created_at: "2026-01-01T10:00:00Z",
  finished_at: "2026-01-01T10:05:00Z",
};

const CONNECTION = {
  id: "c0000000-0000-4000-8000-000000000001",
  provider: "github_issues",
  name: "Widgets",
  external_project_key: "acme/widgets",
} as PmConnection;

function makeClient({
  role = "member",
  runs = [RUN],
  start = vi.fn(() =>
    Promise.resolve({ run_id: "22222222-2222-4222-8222-222222222222", status: "pending" }),
  ),
}: {
  role?: string;
  runs?: AgentRunSummary[];
  start?: ReturnType<typeof vi.fn>;
} = {}) {
  const client = {
    me: vi.fn(() => Promise.resolve({ user_id: "u", workspace_id: "w", role } as Principal)),
    listAgentRuns: vi.fn(() => Promise.resolve(runs)),
    listPmConnections: vi.fn(() => Promise.resolve([CONNECTION])),
    startRunFromTracker: start,
  };
  return client;
}

function renderList(client: ReturnType<typeof makeClient>) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return render(<RunList client={client as unknown as ScfApiClient} />, { wrapper: Wrapper });
}

async function openDialogAndSubmit(issue: string) {
  fireEvent.click(await screen.findByRole("button", { name: /start run/i }));
  const dialog = await screen.findByRole("dialog");
  await within(dialog).findByRole("option", { name: /widgets/i });
  fireEvent.change(within(dialog).getByLabelText("Issue"), { target: { value: issue } });
  fireEvent.click(within(dialog).getByRole("button", { name: "Start run" }));
  return dialog;
}

describe("RunList", () => {
  beforeEach(() => push.mockReset());

  it("lists runs with status, source issue and start time, each opening the run's page", async () => {
    renderList(makeClient());

    const link = await screen.findByRole("link", { name: RUN.tracker_ref! });
    expect(link).toHaveAttribute("href", `/runs/${RUN.id}`);
    const row = link.closest("tr")!;
    expect(within(row).getByText(/succeeded/i)).toBeInTheDocument();
    expect(within(row).getByText(new Date(RUN.created_at).toLocaleString())).toBeInTheDocument();
  });

  it("shows an empty state that names the start action", async () => {
    renderList(makeClient({ runs: [] }));

    const empty = await screen.findByTestId("runs-empty");
    expect(empty).toHaveTextContent("No runs yet");
    expect(empty).toHaveTextContent("Start run");
  });

  it("starts a run with only the tracker reference, then opens the new run's page", async () => {
    const client = makeClient();
    renderList(client);

    await openDialogAndSubmit("acme/widgets#42");

    await waitFor(() =>
      expect(push).toHaveBeenCalledWith("/runs/22222222-2222-4222-8222-222222222222"),
    );
    expect(client.startRunFromTracker).toHaveBeenCalledTimes(1);
    expect(client.startRunFromTracker).toHaveBeenCalledWith("github_issues:acme/widgets#42");
  });

  it("sends POST /agent/runs with a body holding tracker_ref and nothing else", async () => {
    const { ScfApiClient: RealClient } = await import("@/lib/api/client");
    const fetchSpy = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ run_id: "r", status: "pending" }), {
          status: 202,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    const real = new RealClient({ baseUrl: "http://api.test", fetch: fetchSpy });

    await real.startRunFromTracker("github_issues:acme/widgets#42");

    const [url, init] = fetchSpy.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("http://api.test/agent/runs");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      tracker_ref: "github_issues:acme/widgets#42",
    });
  });

  it.each([
    [404, "No issue was found for that reference"],
    [422, "repository is not connected"],
    [403, "do not have permission"],
    [503, "run queue is unavailable"],
  ])("shows a distinct message for a %s refusal and adds no run", async (status, message) => {
    const client = makeClient({
      start: vi.fn(() => Promise.reject(new ApiError(status, "refused", {}))),
    });
    renderList(client);
    await screen.findByRole("link", { name: RUN.tracker_ref! });

    const dialog = await openDialogAndSubmit("acme/widgets#42");

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(message);
    expect(push).not.toHaveBeenCalled();
    expect(client.listAgentRuns).toHaveBeenCalledTimes(1);
    expect(screen.getAllByRole("row", { hidden: true })).toHaveLength(2);
  });

  it("does not render the start control for a principal without the run-agent permission", async () => {
    const client = makeClient({ role: "viewer" });
    renderList(client);

    await screen.findByRole("link", { name: RUN.tracker_ref! });
    await waitFor(() => expect(client.me).toHaveBeenCalled());
    // Let the principal's role land before asserting the control is absent.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("button", { name: /start run/i })).not.toBeInTheDocument();
  });

  it("does not offer the start action in the empty state to a viewer", async () => {
    renderList(makeClient({ role: "viewer", runs: [] }));

    const empty = await screen.findByTestId("runs-empty");
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(within(empty).queryByRole("button")).not.toBeInTheDocument();
  });
});
