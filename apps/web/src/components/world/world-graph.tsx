"use client";

/**
 * The entity neighbourhood graph: an SVG node-link diagram with the focal
 * entity at the centre and its entity neighbours on a deterministic radial
 * layout (see `graph-layout.ts`). Edges are coloured by predicate from the
 * `--chart-1..6` ramp, labelled with the fact's phrase, and arrowed in the
 * direction the statement reads. Neighbour nodes are buttons — click, or
 * Enter/Space when focused, refocuses the graph on them — and the "+N" beside
 * one draws the N things it leads to. The plain "Connections" list below is
 * the text alternative to the diagram.
 */

import { useId, useMemo, type KeyboardEvent } from "react";

import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import {
  GRAPH_WIDTH,
  predicateColor,
  predicateColors,
  treeLayout,
  type GraphPoint,
  type GraphStep,
} from "./graph-layout";

export interface GraphNode extends GraphStep {
  label: string;
  /** How many of the things it leads to are not drawn. */
  more: number;
}

export interface GraphEdge {
  /** Unique per rendered edge (the fact id). */
  id: string;
  /** The thing the fact was found at: the focal one, or one stepped out from. */
  hubId: string;
  neighbourId: string;
  /** `outgoing`: the hub is the subject. `incoming`: the hub is the object. */
  direction: "outgoing" | "incoming";
  /** Edge label: the fact's phrase, falling back to its predicate key. */
  label: string;
  predicateKey: string | null;
}

export interface WorldGraphProps {
  /** The focal thing, then those reached from it, each after the one it was reached from. */
  nodes: GraphNode[];
  edges: GraphEdge[];
  onFocusEntity: (entityId: string) => void;
  /** Draw what a thing leads to as well. */
  onStepOut: (entityId: string) => void;
}

const FOCAL_RADIUS = 30;
const NEIGHBOUR_RADIUS = 26;
const NODE_BUTTON = cn(
  "cursor-pointer focus:outline-none",
  "[&:focus>circle]:stroke-[hsl(var(--ring))]",
  "[&:focus>circle]:[stroke-width:3]",
);

export function truncate(label: string, max: number): string {
  return label.length > max ? `${label.slice(0, max - 1)}…` : label;
}

/** Move `point` toward `toward` by `distance` (keeps arrows off the nodes). */
function trimToward(
  point: GraphPoint,
  toward: GraphPoint,
  distance: number,
): GraphPoint {
  const dx = toward.x - point.x;
  const dy = toward.y - point.y;
  const length = Math.hypot(dx, dy);
  if (length === 0 || distance >= length) {
    return point;
  }
  return {
    x: point.x + (dx / length) * distance,
    y: point.y + (dy / length) * distance,
  };
}

interface DrawnEdge {
  edge: GraphEdge;
  path: string;
  labelPoint: GraphPoint;
  color: string;
}

export function WorldGraph({
  nodes,
  edges,
  onFocusEntity,
  onStepOut,
}: WorldGraphProps) {
  const markerPrefix = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const [focal, ...neighbours] = nodes;
  const { points, width, height } = useMemo(() => treeLayout(nodes), [nodes]);
  const center = points.get(focal.id) as GraphPoint;
  const isWide = width > GRAPH_WIDTH;
  const labelOf = (id: string) =>
    nodes.find((node) => node.id === id)?.label ?? id;
  const steppedOut = new Set([focal.id, ...nodes.map((node) => node.parentId)]);
  const notDrawn = nodes.filter(
    (node) => node.more > 0 && steppedOut.has(node.id),
  );
  const colors = useMemo(
    () => predicateColors(edges.map((edge) => edge.predicateKey)),
    [edges],
  );

  const drawnEdges = useMemo<DrawnEdge[]>(() => {
    // Offset parallel edges (same ends + direction) so their curves
    // and labels do not sit exactly on top of each other.
    const groups = new Map<string, GraphEdge[]>();
    for (const edge of edges) {
      const key = `${edge.hubId}:${edge.neighbourId}:${edge.direction}`;
      const group = groups.get(key) ?? [];
      group.push(edge);
      groups.set(key, group);
    }
    const drawn: DrawnEdge[] = [];
    for (const group of groups.values()) {
      group.forEach((edge, groupIndex) => {
        const ends = [edge.hubId, edge.neighbourId].map((id) => ({
          point: points.get(id),
          radius: id === focal.id ? FOCAL_RADIUS : NEIGHBOUR_RADIUS,
        }));
        const [source, target] =
          edge.direction === "outgoing" ? ends : ends.reverse();
        if (!source.point || !target.point) {
          return;
        }
        const start = trimToward(source.point, target.point, source.radius + 2);
        const end = trimToward(target.point, source.point, target.radius + 10);
        const mid = {
          x: (start.x + end.x) / 2,
          y: (start.y + end.y) / 2,
        };
        const dx = end.x - start.x;
        const dy = end.y - start.y;
        const length = Math.hypot(dx, dy) || 1;
        const offset = (groupIndex - (group.length - 1) / 2) * 22;
        const control = {
          x: mid.x + (-dy / length) * offset,
          y: mid.y + (dx / length) * offset,
        };
        drawn.push({
          edge,
          path: `M ${start.x} ${start.y} Q ${control.x} ${control.y} ${end.x} ${end.y}`,
          labelPoint: {
            x: 0.25 * start.x + 0.5 * control.x + 0.25 * end.x,
            y: 0.25 * start.y + 0.5 * control.y + 0.25 * end.y,
          },
          color: predicateColor(edge.predicateKey, colors),
        });
      });
    }
    return drawn;
  }, [edges, points, focal.id, colors]);

  const markerColors = useMemo(
    () => [...new Set(drawnEdges.map((drawn) => drawn.color))],
    [drawnEdges],
  );
  const markerIdFor = (color: string) =>
    `${markerPrefix}-arrow-${markerColors.indexOf(color)}`;

  /** What makes a drawn shape a button. */
  const button = (label: string, act: () => void) => ({
    role: "button",
    tabIndex: 0,
    "aria-label": label,
    onClick: act,
    onKeyDown: (event: KeyboardEvent<SVGGElement>) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        act();
      }
    },
  });

  return (
    <div className="flex flex-col gap-3">
      <div
        className={cn(
          "rounded-lg border border-border bg-card",
          isWide && "max-h-[640px] overflow-auto",
        )}
      >
        <svg
          viewBox={`0 0 ${width} ${height}`}
          // Never drawn larger than its viewBox, so a wide column cannot blow it up;
          // nor smaller once it has grown, or nobody could read it.
          className={isWide ? "max-w-none" : "max-h-[480px] w-full"}
          {...(isWide ? { width, height } : {})}
          role="group"
          aria-label={t("Graph of {label} and its neighbours", { label: focal.label })}
        >
          <defs>
            {markerColors.map((color, index) => (
              <marker
                key={color}
                id={`${markerPrefix}-arrow-${index}`}
                viewBox="0 0 10 10"
                refX="9"
                refY="5"
                markerWidth="7"
                markerHeight="7"
                orient="auto-start-reverse"
              >
                <path d="M 0 0 L 10 5 L 0 10 z" fill={color} />
              </marker>
            ))}
          </defs>

          {drawnEdges.map(({ edge, path, labelPoint, color }) => (
            <g key={edge.id}>
              <path
                d={path}
                fill="none"
                stroke={color}
                strokeWidth={1.5}
                markerEnd={`url(#${markerIdFor(color)})`}
              />
              <text
                x={labelPoint.x}
                y={labelPoint.y}
                textAnchor="middle"
                fontSize={11}
                fill={color}
                stroke="hsl(var(--card))"
                strokeWidth={3}
                paintOrder="stroke"
              >
                {truncate(edge.label, 28)}
              </text>
            </g>
          ))}

          {neighbours.map((neighbour) => {
            const point = points.get(neighbour.id) as GraphPoint;
            return (
              <g
                key={neighbour.id}
                {...button(t("Focus {label}", { label: neighbour.label }), () =>
                  onFocusEntity(neighbour.id),
                )}
                className={NODE_BUTTON}
              >
                <title>{neighbour.label}</title>
                <circle
                  cx={point.x}
                  cy={point.y}
                  r={NEIGHBOUR_RADIUS}
                  fill="hsl(var(--card))"
                  stroke="hsl(var(--border))"
                  strokeWidth={1.5}
                />
                <text
                  x={point.x}
                  // Outside the node, away from the centre, so no edge crosses it.
                  y={
                    point.y < center.y
                      ? point.y - NEIGHBOUR_RADIUS - 8
                      : point.y + NEIGHBOUR_RADIUS + 16
                  }
                  textAnchor="middle"
                  fontSize={12}
                  fill="hsl(var(--foreground))"
                >
                  {truncate(neighbour.label, 20)}
                </text>
              </g>
            );
          })}

          {neighbours.map((neighbour) => {
            if (neighbour.more === 0 || steppedOut.has(neighbour.id)) {
              return null;
            }
            const point = points.get(neighbour.id) as GraphPoint;
            const x =
              point.x + (point.x < center.x - 1 ? -1 : 1) * NEIGHBOUR_RADIUS;
            return (
              <g
                key={neighbour.id}
                {...button(
                  t("Show {more} more from {label}", { more: neighbour.more, label: neighbour.label }),
                  () => onStepOut(neighbour.id),
                )}
                className={NODE_BUTTON}
              >
                <circle
                  cx={x}
                  cy={point.y}
                  r={13}
                  fill="hsl(var(--muted))"
                  stroke="hsl(var(--border))"
                />
                <text
                  x={x}
                  y={point.y + 4}
                  textAnchor="middle"
                  fontSize={11}
                  fill="hsl(var(--foreground))"
                >
                  +{neighbour.more}
                </text>
              </g>
            );
          })}

          <g aria-label={t("Focused entity: {label}", { label: focal.label })}>
            <title>{focal.label}</title>
            <circle
              cx={center.x}
              cy={center.y}
              r={FOCAL_RADIUS}
              fill="hsl(var(--primary))"
              stroke="hsl(var(--primary))"
              strokeWidth={1.5}
            />
            <text
              x={center.x}
              y={center.y + FOCAL_RADIUS + 16}
              textAnchor="middle"
              fontSize={12}
              fontWeight={600}
              fill="hsl(var(--foreground))"
            >
              {truncate(focal.label, 24)}
            </text>
          </g>

          {neighbours.length === 0 ? (
            <text
              x={center.x}
              y={center.y + FOCAL_RADIUS + 36}
              textAnchor="middle"
              fontSize={12}
              fill="hsl(var(--muted-foreground))"
            >
              {t("No entity connections at this time.")}
            </text>
          ) : null}
        </svg>
      </div>

      {notDrawn.length > 0 ? (
        <p className="text-sm text-muted-foreground">
          {t(
            "Not drawn: {notDrawn}",
            {
              notDrawn: notDrawn
            .map((node) => t("{more} more from {label}", { more: node.more, label: node.label }))
            .join(", "),
            },
          )}
        </p>
      ) : null}

      {colors.size > 0 ? (
        <ul
          aria-label={t("Predicate colours")}
          className="flex flex-wrap gap-x-4 gap-y-1"
        >
          {[...colors.entries()].map(([predicate, color]) => (
            <li
              key={predicate}
              className="flex items-center gap-1.5 text-xs text-muted-foreground"
            >
              <span
                aria-hidden
                className="inline-block h-2 w-4 rounded-sm"
                style={{ backgroundColor: color }}
              />
              {predicate}
            </li>
          ))}
        </ul>
      ) : null}

      <div>
        <h3 className="text-sm font-semibold text-foreground">{t("Connections")}</h3>
        {edges.length === 0 ? (
          <p className="mt-1 text-sm text-muted-foreground">
            {t("No connections at this time.")}
          </p>
        ) : (
          <ul className="mt-1 flex flex-col gap-1">
            {edges.map((edge) => {
              const neighbourLabel = labelOf(edge.neighbourId);
              const hubLabel = labelOf(edge.hubId);
              const text =
                edge.direction === "outgoing"
                  ? `${hubLabel} — ${edge.label} → ${neighbourLabel}`
                  : `${neighbourLabel} — ${edge.label} → ${hubLabel}`;
              return (
                <li key={edge.id}>
                  <button
                    type="button"
                    onClick={() => onFocusEntity(edge.neighbourId)}
                    aria-label={t("{text}. Focus {neighbourLabel}", { text, neighbourLabel })}
                    className="rounded-sm text-left text-sm text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {text}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </div>
  );
}
