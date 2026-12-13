import { afterEach, describe, expect, it } from "vitest";

import { SAVED_VIEWS_KEY, loadSavedViews } from "./board/filters";
import { adoptLegacyKey } from "./legacy-storage";

afterEach(() => window.localStorage.clear());

describe("storage keys from before the rename", () => {
  it("moves a value under the old key to the new one", () => {
    window.localStorage.setItem("forge.walkthrough.v1", '{"status":"dismissed"}');
    adoptLegacyKey(window.localStorage, "scf.walkthrough.v1");
    expect(window.localStorage.getItem("scf.walkthrough.v1")).toBe('{"status":"dismissed"}');
    expect(window.localStorage.getItem("forge.walkthrough.v1")).toBeNull();
  });

  it("keeps a value already under the new key", () => {
    window.localStorage.setItem("scf.dev-banner.dismissed.v1", "1");
    window.localStorage.setItem("forge.dev-banner.dismissed.v1", "0");
    adoptLegacyKey(window.localStorage, "scf.dev-banner.dismissed.v1");
    expect(window.localStorage.getItem("scf.dev-banner.dismissed.v1")).toBe("1");
  });

  it("leaves a key with no old name alone", () => {
    window.localStorage.setItem("other", "x");
    adoptLegacyKey(window.localStorage, "other");
    expect(window.localStorage.getItem("other")).toBe("x");
  });

  it("keeps the board views a person saved before the upgrade", () => {
    const views = [{ id: "v1", label: "Mine", filters: {} }];
    window.localStorage.setItem("forge.board.savedViews", JSON.stringify(views));
    expect(loadSavedViews().map((v) => v.label)).toEqual(["Mine"]);
    expect(window.localStorage.getItem(SAVED_VIEWS_KEY)).toBe(JSON.stringify(views));
  });
});
