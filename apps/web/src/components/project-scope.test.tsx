import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentsPage from "@/app/(board)/deployments/page";
import SpecsPage from "@/app/(board)/specs/page";
import SprintsPage from "@/app/(board)/sprints/page";
import WalkthroughPage from "@/app/(board)/walkthrough/page";
import { CommandPaletteProvider } from "@/components/command-palette";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { PROJECT_STORAGE_KEY } from "@/lib/api/projects";

import { ProjectScope } from "./project-scope";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const FIRST = "00000000-0000-4000-8000-0000000000a1";
const SECOND = "00000000-0000-4000-8000-0000000000a2";
const PROJECTS = [
  { id: FIRST, name: "Core" },
  { id: SECOND, name: "Website" },
];

function renderWith(element: ReactElement) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <CommandPaletteProvider>{element}</CommandPaletteProvider>
    </QueryClientProvider>,
  );
}

function renderScope(listProjects: () => Promise<unknown>) {
  return renderWith(
    <ProjectScope client={{ listProjects } as unknown as ScfApiClient}>
      {(projectId) => <p data-testid="screen">{projectId}</p>}
    </ProjectScope>,
  );
}

beforeEach(() => window.localStorage.clear());

describe("ProjectScope", () => {
  it("shows the workspace's only project, without a picker", async () => {
    renderScope(() => Promise.resolve([PROJECTS[0]]));
    expect(await screen.findByTestId("screen")).toHaveTextContent(FIRST);
    expect(screen.queryByLabelText("Project")).toBeNull();
  });

  it("starts on the first project and remembers another choice", async () => {
    const { unmount } = renderScope(() => Promise.resolve(PROJECTS));
    expect(await screen.findByTestId("screen")).toHaveTextContent(FIRST);

    fireEvent.change(screen.getByLabelText("Project"), { target: { value: SECOND } });
    expect(screen.getByTestId("screen")).toHaveTextContent(SECOND);

    unmount();
    renderScope(() => Promise.resolve(PROJECTS));
    expect(await screen.findByTestId("screen")).toHaveTextContent(SECOND);
  });

  it("falls back to the first project when the remembered one is gone", async () => {
    window.localStorage.setItem(PROJECT_STORAGE_KEY, "00000000-0000-4000-8000-0000000000ff");
    renderScope(() => Promise.resolve(PROJECTS));
    expect(await screen.findByTestId("screen")).toHaveTextContent(FIRST);
  });

  it("says so when there is no project", async () => {
    renderScope(() => Promise.resolve([]));
    expect(await screen.findByText("No project yet")).toBeInTheDocument();
  });

  it("offers a retry when the projects don't load", async () => {
    const listProjects = vi
      .fn<() => Promise<unknown>>()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(PROJECTS);
    renderScope(listProjects);
    fireEvent.click(await screen.findByRole("button", { name: /try again|retry/i }));
    expect(await screen.findByTestId("screen")).toHaveTextContent(FIRST);
  });
});

describe("project screens", () => {
  afterEach(() => vi.restoreAllMocks());

  // The screens themselves ask the API for the project's id, whatever it is called.
  it.each([
    ["specs", <SpecsPage key="p" />, "specs"],
    ["sprints", <SprintsPage key="p" />, "sprints"],
    ["deployments", <DeploymentsPage key="p" />, "pipeline"],
    ["walkthrough", <WalkthroughPage key="p" />, "specs"],
  ])("%s asks for a project the API has", async (_name, page, resource) => {
    const request = vi
      .spyOn(apiClient, "request")
      .mockImplementation(async (path: string) => {
        if (path === "/projects") return PROJECTS as never;
        throw new Error("not stubbed");
      });
    renderWith(page);
    await waitFor(() =>
      expect(request.mock.calls.map(([path]) => path)).toContain(
        `/projects/${FIRST}/${resource}`,
      ),
    );
  });
});
