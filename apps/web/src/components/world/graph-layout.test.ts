import { describe, expect, it } from "vitest";

import {
  CHART_COLORS,
  predicateColor,
  predicateColors,
  radialCenter,
  radialLayout,
  treeLayout,
} from "./graph-layout";

describe("radialLayout", () => {
  it("is deterministic: the same count yields the same points", () => {
    expect(radialLayout(7)).toEqual(radialLayout(7));
    expect(radialLayout(24)).toEqual(radialLayout(24));
  });

  it.each([1, 2, 7, 24])("gives distinct positions for n = %i", (count) => {
    const points = radialLayout(count);
    expect(points).toHaveLength(count);
    const distinct = new Set(points.map((point) => `${point.x},${point.y}`));
    expect(distinct.size).toBe(count);
  });

  it("returns no points for zero neighbours", () => {
    expect(radialLayout(0)).toEqual([]);
  });

  it("places every neighbour on the same circle around the centre", () => {
    const center = radialCenter();
    const distances = radialLayout(7).map((point) =>
      Math.hypot(point.x - center.x, point.y - center.y),
    );
    for (const distance of distances) {
      expect(distance).toBeGreaterThan(0);
      expect(distance).toBeCloseTo(distances[0]);
    }
  });

  it("places a single neighbour at the top", () => {
    const center = radialCenter();
    const [point] = radialLayout(1);
    expect(point.x).toBeCloseTo(center.x);
    expect(point.y).toBeLessThan(center.y);
  });
});

describe("treeLayout", () => {
  const ring = (count: number, parentId: string) =>
    Array.from({ length: count }, (_, index) => ({
      id: `${parentId}-${index}`,
      parentId,
    }));
  const focal = { id: "f", parentId: null };

  it.each([0, 1, 17])("is radialLayout for one ring of %i", (count) => {
    const { points, width, height } = treeLayout([focal, ...ring(count, "f")]);
    expect([width, height]).toEqual([640, 480]);
    expect(points.get("f")).toEqual(radialCenter());
    radialLayout(count).forEach((point, index) => {
      expect(points.get(`f-${index}`)?.x).toBeCloseTo(point.x);
      expect(points.get(`f-${index}`)?.y).toBeCloseTo(point.y);
    });
  });

  it("keeps everything apart and inside the drawing, two steps out", () => {
    const steps = [
      focal,
      ...ring(24, "f"),
      ...ring(8, "f-0"),
      ...ring(8, "f-0-7"),
    ];
    const { points, width, height } = treeLayout(steps);
    expect(points.size).toBe(steps.length);
    const all = [...points.values()];
    for (const [index, point] of all.entries()) {
      expect(point.x).toBeGreaterThan(0);
      expect(point.x).toBeLessThan(width);
      expect(point.y).toBeGreaterThan(0);
      expect(point.y).toBeLessThan(height);
      for (const other of all.slice(index + 1)) {
        expect(
          Math.hypot(point.x - other.x, point.y - other.y),
        ).toBeGreaterThan(52);
      }
    }
  });
});

describe("predicateColors", () => {
  it("assigns chart colours to sorted predicate keys in fixed order", () => {
    const colors = predicateColors(["worked_on", "born_in", "born_in", null]);
    expect(colors.get("born_in")).toBe(CHART_COLORS[0]);
    expect(colors.get("worked_on")).toBe(CHART_COLORS[1]);
    expect(colors.size).toBe(2);
  });

  it("falls back to the muted token for a missing predicate", () => {
    const colors = predicateColors(["born_in"]);
    expect(predicateColor(null, colors)).toBe("hsl(var(--muted-foreground))");
    expect(predicateColor("born_in", colors)).toBe(CHART_COLORS[0]);
  });
});
