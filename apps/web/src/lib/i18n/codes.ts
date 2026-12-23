/** The codes the API sends that a screen shows as words, such as a status. */

import { shownLanguage, t, type Message } from ".";

export const CODES = [
  "default", "workspace", "project", "low", "medium", "high", "max", "critical", "info",
  "notice", "warning", "error", "given", "when", "then", "browse", "installed", "active",
  "revoked", "expired", "total", "embed", "retrieval", "search", "rerank", "generation", "query",
  "triage", "spec", "plan", "build", "test", "verify", "review", "merge", "deploy", "release",
  "observe", "planning", "implementation", "validation", "pending", "queued", "running",
  "waiting", "parked", "passed", "success", "failure", "succeeded", "completed", "failed",
  "skipped", "cancelled", "blocked", "done", "open", "closed", "draft", "in review", "published",
  "approved", "rejected", "proposed", "executing", "executed", "resolved", "dismissed",
  "superseded", "survived", "not run", "not started", "in progress", "requires approval",
  "needs input", "changes requested", "awaiting approval", "could not verify", "unknown", "none",
  "covered", "uncovered", "missing", "partial", "met", "unmet", "unverified", "verified",
  "allow", "deny", "denied", "allowed", "yes", "no", "asserted", "planned", "required",
  "conditional", "hypothetical", "requirement", "condition", "disputed", "user", "agent",
  "system", "service", "team", "member", "task", "run", "approval", "deployment", "incident",
  "policy", "tool", "secret", "workflow", "document", "connection", "mcp connection", "api key",
  "agent run", "workflow run", "pull request", "role assignment", "created", "updated",
  "deleted", "accessed", "requested", "decided", "started", "stopped", "paused", "resumed",
  "login", "logout", "granted", "removed", "added", "changed", "tool call", "tool denied",
  "tool allowed", "state change", "status change", "state changed", "status changed",
  "severity changed", "comment", "action", "communication", "alert", "rollback",
  "remediation proposed", "remediation approved", "runbook started", "runbook completed",
  "postmortem generated", "postmortem published", "task created", "task updated", "task deleted",
  "task status changed", "run created", "run started", "run updated", "run completed",
  "run failed", "approval requested", "approval decided", "approval updated",
  "approval resolved", "incident created", "incident updated", "incident resolved",
  "incident state changed", "deployment requested", "deployment updated", "deployment released",
  "spec updated", "spec approved", "sprint updated", "files changed", "additions", "deletions",
  "title", "description", "summary", "status", "reason", "risk", "environment", "version",
  "branch", "commit", "repository", "tests", "lint", "typecheck", "coverage", "security",
  "criteria", "checks", "verdict", "kind", "severity", "failing test", "output", "stdout",
  "stderr", "notes", "result", "score", "evidence", "test output",
  "modified", "accepted", "primary", "secondary", "manual", "read", "invalidated", "corrected",
  "backlog", "ready", "ready for agent", "doc", "chore", "bug", "spike", "feature",
  "change request", "urgent", "repo", "url", "mcp", "table", "column", "planner", "coder",
  "reviewer", "spec author", "coordinator", "adversary", "terminated", "stale", "syncing", "ok",
] as const satisfies readonly Message[];

/** `code` in Chinese when it is a known one; as it is in English, and when it is not known. */
export function codeWords(code: string): string {
  if (shownLanguage() !== "zh-CN") return code;
  const words = code.replace(/[._-]+/g, " ").trim().toLowerCase();
  const known = CODES.find((one) => one === words);
  return known ? t(known) : code;
}
