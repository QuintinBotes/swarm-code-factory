import { describe, expect, it } from "vitest";

import type { PullRequestStatus } from "@/lib/api/types";

import { blockedText } from "./pull-request-card";

const OPEN: PullRequestStatus = {
  number: 1,
  url: null,
  state: "open",
  draft: false,
  head_commit: null,
  checks: { passed: 0, failed: 0, pending: 0, failing: [] },
  reviews: [],
  mergeable_state: "clean",
  blocked_reason: null,
  stale: false,
};

describe("blockedText", () => {
  it("says in plain words what blocks the merge, or that nothing does", () => {
    expect(blockedText(OPEN)).toBe("Nothing blocks merging.");
    expect(blockedText({ ...OPEN, blocked_reason: { code: "needs_approval", detail: "0/2" } })).toBe(
      "It needs more approvals (0 of 2).",
    );
    expect(blockedText({ ...OPEN, blocked_reason: { code: "draft", detail: null } })).toBe(
      "It is still a draft.",
    );
    expect(blockedText({ ...OPEN, state: "merged" })).toBe("Merged.");
    expect(blockedText({ ...OPEN, state: "closed" })).toBe("Closed without merging.");
  });
});
