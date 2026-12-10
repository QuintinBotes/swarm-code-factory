import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CommandPaletteProvider } from "@/components/command-palette";
import { seriousAxeViolations } from "@/lib/test-axe";

import { V2Shell } from "./v2-shell";

const push = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: () => "/v2/inbox",
  useRouter: () => ({ push }),
}));
vi.mock("@/components/auth/session-gate", () => ({ SessionMenu: () => null }));
vi.mock("@/lib/api/inbox", () => ({ useInboxCount: () => ({ data: { count: 3 } }) }));
// It has its own tests in factory-status.test.tsx.
vi.mock("./factory-status", () => ({ FactoryStatus: () => <span>Factory: Running</span> }));

const DESTINATIONS = ["inbox", "factory", "requests", "shipped", "controls"];

function renderShell() {
  return render(
    <CommandPaletteProvider>
      <V2Shell>
        <input aria-label="Notes" />
      </V2Shell>
    </CommandPaletteProvider>,
  );
}

describe("V2Shell", () => {
  beforeEach(() => push.mockClear());

  it("links the five destinations, and marks where you are", () => {
    renderShell();
    const nav = screen.getByRole("navigation", { name: "Primary" });
    for (const name of DESTINATIONS) {
      expect(within(nav).getByRole("link", { name: new RegExp(name, "i") })).toHaveAttribute(
        "href",
        `/v2/${name}`,
      );
    }
    const inbox = within(nav).getByRole("link", { name: /inbox/i });
    expect(inbox).toHaveAttribute("aria-current", "page");
    expect(inbox).toHaveTextContent("3 waiting");
  });

  it("opens the destinations on keys 1 to 5", () => {
    renderShell();
    for (const key of ["1", "2", "3", "4", "5", "6"]) {
      fireEvent.keyDown(document.body, { key });
    }
    expect(push.mock.calls).toEqual(DESTINATIONS.map((name) => [`/v2/${name}`]));
  });

  it("leaves the keys alone while typing, with a modifier and under a dialog", () => {
    renderShell();
    fireEvent.keyDown(screen.getByLabelText("Notes"), { key: "2" });
    fireEvent.keyDown(document.body, { key: "2", metaKey: true });
    fireEvent.keyDown(document.body, { key: "k", metaKey: true });
    const palette = screen.getByRole("dialog");
    fireEvent.keyDown(palette, { key: "2" });
    expect(push).not.toHaveBeenCalled();

    fireEvent.click(within(palette).getByText("Open Factory"));
    expect(push).toHaveBeenCalledWith("/v2/factory");
  });

  it("has a skip link, a mobile drawer and the factory's status", () => {
    renderShell();
    expect(screen.getByRole("link", { name: /skip to content/i })).toHaveAttribute(
      "href",
      "#main-content",
    );
    expect(screen.getByRole("banner")).toHaveTextContent("Factory: Running");

    fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
    const drawer = screen.getByRole("complementary", { name: "Primary navigation" });
    expect(within(drawer).getAllByRole("link")).toHaveLength(6);
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(
      screen.queryByRole("complementary", { name: "Primary navigation" }),
    ).not.toBeInTheDocument();
  });

  it("has no serious axe violations", async () => {
    renderShell();
    expect(await seriousAxeViolations()).toEqual([]);
  });
});
