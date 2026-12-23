/**
 * Presentation helpers for the world view: precision-aware valid-time
 * formatting, API error surfacing, and defensive rendering of a proposal's
 * free-form payload and gate records. Pure functions, no React.
 */

import { ApiError } from "@/lib/api/client";
import type {
  ConflictOut,
  FactOut,
  ProposalOut,
  WorldFactText,
  WorldPrecision,
  WorldRemovalReason,
} from "@/lib/api/types";

/**
 * The human-readable failure for an error: the API's `detail` string when
 * the server sent one (FastAPI puts the reason there — including the 403 a
 * proposer gets for deciding their own proposal), else the error message.
 */
export function errorDetail(error: unknown): string {
  if (error instanceof ApiError) {
    const body = error.body;
    if (body && typeof body === "object" && "detail" in body) {
      const detail = (body as { detail?: unknown }).detail;
      if (typeof detail === "string" && detail !== "") {
        return detail;
      }
      if (detail && typeof detail === "object" && "message" in detail) {
        return String(detail.message);
      }
      if (Array.isArray(detail)) {
        const messages = detail
          .map((item) =>
            item && typeof item === "object" && "msg" in item
              ? String((item as { msg?: unknown }).msg ?? "")
              : "",
          )
          .filter((message) => message !== "");
        if (messages.length > 0) {
          return messages.join("; ");
        }
      }
    }
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "Something went wrong";
}

/** Render any payload value defensively (strings pass through, rest JSON). */
export function formatUnknown(value: unknown): string {
  if (value === null || value === undefined) {
    return "";
  }
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

/** The ISO week a day is in (`2026-W16`); its Thursday says which year it is of. */
function isoWeek(date: Date): string {
  const thursday = new Date(date);
  thursday.setUTCDate(date.getUTCDate() + 4 - (date.getUTCDay() || 7));
  const year = thursday.getUTCFullYear();
  const days = (thursday.getTime() - Date.UTC(year, 0, 1)) / 86_400_000;
  return `${year}-W${pad2(Math.floor(days / 7) + 1)}`;
}

/**
 * Format one valid-time bound honouring its precision: a year for `year`
 * (`2019`), a month for `month`, a date for `day`, and a fuller timestamp
 * below that. Bounds are read in UTC so a year-precision bound never
 * shifts into the neighbouring year for viewers behind UTC.
 */
export function formatValidBound(
  value: string | null,
  precision: WorldPrecision,
): string | null {
  if (!value) {
    return null;
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  const year = String(date.getUTCFullYear());
  const month = pad2(date.getUTCMonth() + 1);
  const day = pad2(date.getUTCDate());
  switch (precision) {
    case "year":
      return year;
    case "quarter":
      return `${year}-Q${Math.floor(date.getUTCMonth() / 3) + 1}`;
    case "month":
      return `${year}-${month}`;
    case "week":
      return isoWeek(date);
    case "day":
    case "unknown":
      return `${year}-${month}-${day}`;
    case "hour":
      return `${year}-${month}-${day} ${pad2(date.getUTCHours())}:00`;
    case "minute":
      return `${year}-${month}-${day} ${pad2(date.getUTCHours())}:${pad2(date.getUTCMinutes())}`;
    case "second":
      return `${year}-${month}-${day} ${pad2(date.getUTCHours())}:${pad2(date.getUTCMinutes())}:${pad2(date.getUTCSeconds())}`;
    default:
      return `${year}-${month}-${day}`;
  }
}

/**
 * What a fact says, marked when it is a plan, a requirement or a condition, when
 * SCF worked it out, and when another fact disagrees with it.
 */
export function factPhrase(fact: FactOut, disputed = false): string {
  const phrase = fact.phrase || fact.predicate_key || "—";
  const marks = [
    fact.mood,
    fact.layer === "derived" && "worked out",
    disputed && "disputed",
  ].filter(Boolean);
  return marks.length > 0 ? `${marks.join(", ")}: ${phrase}` : phrase;
}

/** The facts each disputed fact disagrees with, by its id. */
export function disputedFacts(
  conflicts: ConflictOut[],
): Map<string, WorldFactText[]> {
  const disputes = new Map<string, WorldFactText[]>();
  for (const { facts } of conflicts) {
    for (const { fact_id } of facts) {
      const known = disputes.get(fact_id) ?? [];
      const others = facts.filter(
        (other) =>
          other.fact_id !== fact_id &&
          known.every((one) => one.fact_id !== other.fact_id),
      );
      disputes.set(fact_id, [...known, ...others]);
    }
  }
  return disputes;
}

/**
 * A fact's valid time as `from – to` ("unknown" start, "open" end), or the day it was
 * known true on when nobody knows its start.
 */
export function formatValidRange(
  fact: Pick<
    FactOut,
    "valid_from" | "valid_from_precision" | "valid_to" | "valid_to_precision"
  > &
    Partial<Pick<FactOut, "known_on" | "known_on_precision">>,
): string {
  const known = formatValidBound(
    fact.known_on ?? null,
    fact.known_on_precision ?? "unknown",
  );
  if (!fact.valid_from && known) {
    const end = formatValidBound(fact.valid_to, fact.valid_to_precision);
    return `known true on ${known}${end ? `, until ${end}` : ""}`;
  }
  const from =
    formatValidBound(fact.valid_from, fact.valid_from_precision) ?? "unknown";
  const to = formatValidBound(fact.valid_to, fact.valid_to_precision) ?? "open";
  return `${from} – ${to}`;
}

/** A `datetime-local` value as an ISO string (empty/invalid means "now"). */
export function toIso(value: string): string | undefined {
  if (value === "") {
    return undefined;
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

/** A recorded-at / created-at instant, in the viewer's locale. */
export function formatTimestamp(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

/** The kinds of reason a fact is removed for. */
export const REMOVAL_REASONS: Record<WorldRemovalReason, string> = {
  personal_data: "Personal data",
  agreement_ended: "An agreement ended",
  added_by_mistake: "Added by mistake",
  other: "Another reason",
};

/** What is left to say of a fact that was removed for good. */
export function formatRemoved(fact: FactOut): string {
  const reason = REMOVAL_REASONS[fact.removed_reason as WorldRemovalReason];
  const on = fact.removed_at ? ` on ${formatTimestamp(fact.removed_at)}` : "";
  return `Removed${on}${reason ? `: ${reason.toLowerCase()}` : ""}`;
}

/** Confidence as a whole-number percentage (`0.92` → `92%`). */
export function formatConfidence(confidence: number): string {
  return `${Math.round(confidence * 100)}%`;
}

/** A short, recognisable form of a UUID for when no label is loaded yet. */
export function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id;
}

/**
 * The statement keys a proposal payload may carry, in reading order. Only
 * keys actually present (and non-empty) are rendered — the payload is a
 * free-form record, so anything unexpected is shown after these.
 */
export const PROPOSAL_PAYLOAD_KEYS = [
  "subject",
  "subject_id",
  "phrase",
  "predicate_key",
  "object",
  "object_id",
  "value",
  "valid_from",
  "valid_to",
  "layer",
  "mood",
  "confidence",
] as const;

export interface PayloadEntry {
  key: string;
  value: string;
}

/** Flatten a proposal payload into renderable key/value rows, defensively. */
export function proposalPayloadEntries(
  payload: Record<string, unknown>,
): PayloadEntry[] {
  const entries: PayloadEntry[] = [];
  const seen = new Set<string>();
  const push = (key: string) => {
    if (seen.has(key) || !(key in payload)) {
      return;
    }
    seen.add(key);
    const value = formatUnknown(payload[key]);
    if (value !== "") {
      entries.push({ key, value });
    }
  };
  for (const key of PROPOSAL_PAYLOAD_KEYS) {
    push(key);
  }
  for (const key of Object.keys(payload).sort()) {
    push(key);
  }
  return entries;
}

/** A suggestion in one line, to tell it from the others. */
export function proposalName(proposal: ProposalOut): string {
  const { payload, things } = proposal;
  if (proposal.about) {
    return proposal.about.text;
  }
  if (things && things.length > 0) {
    return things.map((thing) => thing.label).join(" and ");
  }
  const said = [payload.subject, payload.phrase, payload.object ?? payload.value]
    .map(formatUnknown)
    .filter(Boolean)
    .join(" ");
  return said || proposal.kind;
}

/** Who proposed this: a person, or an agent and the person it worked for. */
export function proposedBy(proposal: ProposalOut): string {
  const name = proposal.proposer_name;
  if (proposal.proposer_kind === "agent") {
    return name
      ? `an agent working for ${name}`
      : `an agent (${proposal.proposer})`;
  }
  if (proposal.proposer_kind === "document") {
    return "SCF, from a scan or a recording that is unclear";
  }
  return proposal.proposer_kind === "mcp"
    ? `${name ?? proposal.proposer} over MCP`
    : (name ?? proposal.proposer);
}

/** What a document is called, or where it is without the source's id. */
export function documentName(document: {
  title?: string | null;
  path: string | null;
  source_ref: string;
}): string {
  return document.title ?? document.path ?? sourceName(document.source_ref);
}

export function sourceName(sourceRef: string): string {
  return sourceRef.replace(/^knowledge:[^/]*\//, "");
}

/** Seconds as "1:02:05". */
function clock(seconds: number): string {
  const two = (n: number) => String(Math.floor(n) % 60).padStart(2, "0");
  return `${Math.floor(seconds / 3600)}:${two(seconds / 60)}:${two(seconds)}`;
}

/** Where in a file that isn't text itself a passage is from: "page 12", "0:01:05, Speaker 2". */
export function passagePlace(metadata: Record<string, unknown> | undefined): string | null {
  const { page, slide, sheet, cells, start, speaker } = metadata ?? {};
  if (typeof start === "number") return `${clock(start)}, ${String(speaker)}`;
  if (typeof page === "number") return `page ${page}`;
  if (typeof slide === "number") return `slide ${slide}`;
  return typeof sheet === "string" ? `${sheet}, ${String(cells)}` : null;
}

/** A document's text with its marks of a place, `<!-- page 12 -->`, made readable. */
export function readableMarks(
  text: string,
  speakers: Record<string, string | null> = {},
): string {
  return text
    .replace(
      /^<!-- time (\S+) \S+ (Speaker \d+) -->$/gm,
      (_, start: string, label: string) => `— ${start}, ${speakers[label] ?? label} —`,
    )
    .replace(/^<!-- (page|slide) (\d+) -->$/gm, "— $1 $2 —")
    .replace(/^<!-- sheet (.+) ([A-Z]+\d+:[A-Z]+\d+) -->$/gm, "— $1, $2 —");
}

/** Whether a document came from a file that SCF took the text of, and didn't keep. */
export function isReadFile(document: { title?: string | null; path: string | null }): boolean {
  return /\.(pdf|docx|pptx|xlsx|png|jpe?g|tiff?|wav|mp3|m4a|ogg|flac)$/i.test(document.title ?? document.path ?? "");
}

/**
 * The start and end of `quote` in `text`, however either is spaced. A quote from a table
 * may have the table's heading row above its own; then it is the row that is found.
 */
export function findQuote(text: string, quote: string): [number, number] | null {
  const row = quote.trim().split("\n").at(-1) ?? "";
  return findWords(text, quote) ?? (row.includes("|") ? findWords(text, row) : null);
}

function findWords(text: string, quote: string): [number, number] | null {
  const letters = [...quote.replace(/\s+/g, "")];
  if (letters.length === 0) return null;
  const pattern = letters.map((c) => c.replace(/[.*+?^${}()|[\]\\/-]/g, "\\$&")).join("\\s*");
  const match = new RegExp(pattern).exec(text);
  return match ? [match.index, match.index + match[0].length] : null;
}

const WITHDRAWN: Record<string, string> = {
  source_deleted: "source deleted",
  unstated: "no document states it any more",
};

/** Why a fact was withdrawn, in words. */
export function formatWithdrawn(reason: string): string {
  return WITHDRAWN[reason] ?? reason;
}
