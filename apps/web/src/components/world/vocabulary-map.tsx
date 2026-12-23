"use client";

/**
 * The vocabulary's map: the kinds of things in a ring, with an arrow from a
 * relation's one end to its other (solid) and from a kind to each kind it is
 * a kind of (dashed). The list below it says the same in words.
 */

import { useId } from "react";

import type { WorldClassOut, WorldRelationOut } from "@/lib/api/types";

import { t } from "@/lib/i18n";


import { radialLayout, type GraphPoint } from "./graph-layout";
import { truncate } from "./world-graph";

/** The ends of a relation that aren't kinds. */
const ANYTHING = "";
const VALUE = "value";

const HALF_WIDTH = 62;
const HALF_HEIGHT = 16;
/** How far a relation's arrow bends, so that it and a dashed one don't meet. */
const BEND = 26;

const RELATION_COLOR = "hsl(var(--chart-1))";
const PARENT_COLOR = "hsl(var(--muted-foreground))";

interface MapLink {
  from: string;
  to: string;
  label: string;
  isParent: boolean;
}

function linksOf(
  classes: WorldClassOut[],
  relations: WorldRelationOut[],
): MapLink[] {
  return [
    ...classes.flatMap((kind) =>
      kind.parent_keys.map((parent) => ({
        from: kind.key,
        to: parent,
        label: t("a kind of"),
        isParent: true,
      })),
    ),
    ...relations.map((relation) => ({
      from: relation.domain_class ?? ANYTHING,
      to: relation.range_class ?? ANYTHING,
      label: relation.label,
      isParent: false,
    })),
  ];
}

/** One arrow for all the links of one sort between the same two ends. */
function arrowsOf(links: MapLink[]): MapLink[] {
  const arrows = new Map<string, MapLink>();
  for (const link of links) {
    const key = JSON.stringify([link.from, link.to, link.isParent]);
    const arrow = arrows.get(key);
    arrows.set(
      key,
      arrow ? { ...arrow, label: `${arrow.label}, ${link.label}` } : link,
    );
  }
  return [...arrows.values()];
}

/** Where the line from a box's centre to `toward` leaves the box. */
function boxEdge(center: GraphPoint, toward: GraphPoint): GraphPoint {
  const dx = toward.x - center.x;
  const dy = toward.y - center.y;
  const scale =
    1 /
    Math.max(
      Math.abs(dx) / (HALF_WIDTH + 4),
      Math.abs(dy) / (HALF_HEIGHT + 4),
      Number.EPSILON,
    );
  return { x: center.x + dx * scale, y: center.y + dy * scale };
}

function drawArrow(
  from: GraphPoint,
  to: GraphPoint,
  bend: number,
  middleY: number,
): { path: string; label: GraphPoint } {
  if (from === to) {
    const out = from.y < middleY ? -1 : 1;
    const y = from.y + out * (HALF_HEIGHT + 4);
    const far = from.y + out * 70;
    return {
      path: `M ${from.x - 20} ${y} C ${from.x - 50} ${far} ${from.x + 50} ${far} ${from.x + 20} ${y}`,
      label: { x: from.x, y: from.y + out * 64 },
    };
  }
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const length = Math.hypot(dx, dy);
  // Bent to the left of its own direction, so the arrow back bends away.
  const control = {
    x: (from.x + to.x) / 2 - (dy / length) * bend * 2,
    y: (from.y + to.y) / 2 + (dx / length) * bend * 2,
  };
  const start = boxEdge(from, control);
  const end = boxEdge(to, control);
  return {
    path: `M ${start.x} ${start.y} Q ${control.x} ${control.y} ${end.x} ${end.y}`,
    label: {
      x: (start.x + 2 * control.x + end.x) / 4,
      y: (start.y + 2 * control.y + end.y) / 4,
    },
  };
}

export interface VocabularyMapProps {
  classes: WorldClassOut[];
  relations: WorldRelationOut[];
}

export function VocabularyMap({ classes, relations }: VocabularyMapProps) {
  const markerPrefix = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const links = linksOf(classes, relations);
  const nodes = [
    ...new Set([
      ...classes.map((kind) => kind.key),
      ...links.flatMap((link) => [link.from, link.to]),
    ]),
  ];
  const labels = new Map(classes.map((kind) => [kind.key, kind.label]));
  const labelOf = (key: string) =>
    labels.get(key) ??
    (key === ANYTHING ? t("Anything") : key === VALUE ? t("A value") : key);

  // The ring grows with the number of kinds, so their boxes never touch.
  const height = Math.max(400, 44 * nodes.length + 200);
  const width = height + 160;
  const points = radialLayout(nodes.length, { width, height, margin: 100 });
  const pointOf = new Map(nodes.map((key, index) => [key, points[index]]));

  return (
    <div className="flex flex-col gap-3">
      <div
        role="region"
        aria-label={t("Map of kinds and relations")}
        // Focusable, so that a map wider than its place scrolls by keyboard.
        tabIndex={0}
        className="max-h-[560px] overflow-auto rounded-lg border border-border bg-card focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <svg
          viewBox={`0 0 ${width} ${height}`}
          width={width}
          height={height}
          className="mx-auto"
          role="img"
          aria-label={t("The kinds of things and the relations between them, as listed below")}
        >
          <defs>
            {[RELATION_COLOR, PARENT_COLOR].map((color, index) => (
              <marker
                key={color}
                id={`${markerPrefix}-arrow-${index}`}
                viewBox="0 0 10 10"
                refX="9"
                refY="5"
                markerWidth="7"
                markerHeight="7"
                orient="auto"
              >
                <path d="M 0 0 L 10 5 L 0 10 z" fill={color} />
              </marker>
            ))}
          </defs>
          {arrowsOf(links).map((arrow) => {
            const color = arrow.isParent ? PARENT_COLOR : RELATION_COLOR;
            const { path, label } = drawArrow(
              pointOf.get(arrow.from) as GraphPoint,
              pointOf.get(arrow.to) as GraphPoint,
              arrow.isParent ? 0 : BEND,
              height / 2,
            );
            return (
              <g key={JSON.stringify([arrow.from, arrow.to, arrow.isParent])}>
                <path
                  d={path}
                  fill="none"
                  stroke={color}
                  strokeWidth={1.5}
                  strokeDasharray={arrow.isParent ? "5 4" : undefined}
                  markerEnd={`url(#${markerPrefix}-arrow-${arrow.isParent ? 1 : 0})`}
                />
                <text
                  x={label.x}
                  y={label.y}
                  textAnchor="middle"
                  fontSize={11}
                  fill={color}
                  stroke="hsl(var(--card))"
                  strokeWidth={3}
                  paintOrder="stroke"
                >
                  {truncate(arrow.label, 28)}
                </text>
              </g>
            );
          })}
          {nodes.map((key, index) => (
            <g key={key}>
              <title>{labelOf(key)}</title>
              <rect
                x={points[index].x - HALF_WIDTH}
                y={points[index].y - HALF_HEIGHT}
                width={HALF_WIDTH * 2}
                height={HALF_HEIGHT * 2}
                rx={HALF_HEIGHT}
                fill="hsl(var(--card))"
                stroke="hsl(var(--border))"
                strokeWidth={1.5}
              />
              <text
                x={points[index].x}
                y={points[index].y + 4}
                textAnchor="middle"
                fontSize={12}
                fill="hsl(var(--foreground))"
              >
                {truncate(labelOf(key), 17)}
              </text>
            </g>
          ))}
        </svg>
      </div>
      <ul
        aria-label={t("The map as a list")}
        className="flex flex-col gap-1 text-sm text-foreground"
      >
        {links.map((link, index) => (
          <li key={index}>
            {`${labelOf(link.from)} — ${link.label} → ${labelOf(link.to)}`}
          </li>
        ))}
      </ul>
    </div>
  );
}
