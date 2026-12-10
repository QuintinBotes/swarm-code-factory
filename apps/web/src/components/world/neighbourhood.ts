/**
 * What the graph draws: a focal thing, what its facts lead to, and what those
 * stepped out from lead to in turn. Pure functions, no React.
 */

import type { EntityProfileOut, FactOut } from "@/lib/api/types";

import type { GraphStep } from "./graph-layout";
import { shortId } from "./world-format";

/** How many of the things the focal thing leads to are drawn. */
const FOCAL_CAP = 24;
/** And those that one stepped out from leads to. */
const STEP_CAP = 8;

export interface Lead {
  fact: FactOut;
  /** The thing at the fact's other end. A merged thing is the one it became. */
  id: string;
  label: string;
  direction: "outgoing" | "incoming";
}

/** The facts that lead from a thing to another. */
export function leadsFrom(profile: EntityProfileOut): Lead[] {
  const lead = (
    fact: FactOut,
    raw: string,
    direction: Lead["direction"],
  ): Lead => {
    const thing = profile.neighbours[raw];
    return {
      fact,
      id: thing?.id ?? raw,
      label: thing?.label ?? shortId(raw),
      direction,
    };
  };
  return [
    ...profile.facts.flatMap((fact) =>
      fact.object_id ? [lead(fact, fact.object_id, "outgoing")] : [],
    ),
    ...profile.object_of.map((fact) => lead(fact, fact.subject_id, "incoming")),
  ].filter(({ id }) => id !== profile.entity.id);
}

/** How many things a thing leads to that are not among `drawn`. */
export function countMore(
  profile: EntityProfileOut,
  drawn: Set<string>,
): number {
  return new Set(
    leadsFrom(profile)
      .map(({ id }) => id)
      .filter((id) => !drawn.has(id)),
  ).size;
}

export interface Neighbourhood {
  /** The focal thing, then those reached from it, each after the one it was reached from. */
  nodes: (GraphStep & { label: string })[];
  /** The facts between them, each from the thing it was found at. */
  leads: (Lead & { hubId: string })[];
}

/** `steppedOut` is in the order the things were stepped out from. */
export function neighbourhood(
  focal: EntityProfileOut,
  steppedOut: EntityProfileOut[],
): Neighbourhood {
  const nodes: Neighbourhood["nodes"] = [
    { id: focal.entity.id, label: focal.entity.label, parentId: null },
  ];
  const drawn = new Set([focal.entity.id]);
  const hubs: EntityProfileOut[] = [];
  for (const hub of [focal, ...steppedOut]) {
    if (!drawn.has(hub.entity.id)) {
      continue; // Nothing drawn leads to it at this time.
    }
    let room = hubs.length === 0 ? FOCAL_CAP : STEP_CAP;
    hubs.push(hub);
    for (const { id, label } of leadsFrom(hub)) {
      if (room > 0 && !drawn.has(id)) {
        room -= 1;
        drawn.add(id);
        nodes.push({ id, label, parentId: hub.entity.id });
      }
    }
  }
  const leads = new Map<string, Neighbourhood["leads"][number]>();
  for (const hub of hubs) {
    for (const lead of leadsFrom(hub)) {
      if (drawn.has(lead.id) && !leads.has(lead.fact.id)) {
        leads.set(lead.fact.id, { ...lead, hubId: hub.entity.id });
      }
    }
  }
  return { nodes, leads: [...leads.values()] };
}
