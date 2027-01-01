import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

// `text-<status>-foreground` is the ink for a SOLID `bg-<status>` fill; it is
// near-black in the dark theme. On a translucent tint (`bg-<status>/10`) the
// page background shows through, so that ink is dark-on-dark. Use
// `text-foreground` (or the bright `text-<status>`) on tints instead.
const STATUSES = ["warning", "success", "danger", "destructive"];
const SRC = join(__dirname, "..");

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sourceFiles(path);
    return /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name) ? [path] : [];
  });
}

describe("theme contrast", () => {
  it("never puts solid-fill foreground ink on a translucent status tint", () => {
    const offenders: string[] = [];
    for (const file of sourceFiles(SRC)) {
      for (const literal of readFileSync(file, "utf8").match(/"[^"\n]*"/g) ??
        []) {
        for (const status of STATUSES) {
          // Unprefixed only: `hover:bg-x/90` darkens a solid fill, it is not a tint.
          const tint = new RegExp(`(^|[\\s"])bg-${status}/\\d+`);
          const ink = new RegExp(`\\btext-${status}-foreground\\b`);
          if (tint.test(literal) && ink.test(literal)) {
            offenders.push(`${file.slice(SRC.length + 1)}: ${literal}`);
          }
        }
      }
    }
    expect(offenders).toEqual([]);
  });

  it.each([
    ["light", /:root \{([\s\S]*?)\n  \}/],
    ["dark", /\n  \.dark \{([\s\S]*?)\n  \}/],
  ])("reads red at 4.5:1 or more in the %s theme", (_theme, block) => {
    const css =
      readFileSync(join(SRC, "app/globals.css"), "utf8").match(block)?.[1] ??
      "";
    const color = (name: string) =>
      hslToRgb(
        css.match(new RegExp(`--${name}: ([\\d.]+) ([\\d.]+)% ([\\d.]+)%;`)) ??
          [],
      );
    for (const red of ["danger", "destructive"]) {
      for (const other of ["background", "card", `${red}-foreground`]) {
        expect(contrast(color(red), color(other))).toBeGreaterThanOrEqual(4.5);
      }
    }
  });
});

function hslToRgb(match: ArrayLike<string>): number[] {
  const [h, s, l] = [
    Number(match[1]),
    Number(match[2]) / 100,
    Number(match[3]) / 100,
  ];
  return [0, 8, 4].map((n) => {
    const k = (n + h / 30) % 12;
    return l - s * Math.min(l, 1 - l) * Math.max(-1, Math.min(k - 3, 9 - k, 1));
  });
}

function luminance(rgb: number[]): number {
  const [r = NaN, g = NaN, b = NaN] = rgb.map((c) =>
    c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4,
  );
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: number[], b: number[]): number {
  const [low = NaN, high = NaN] = [luminance(a), luminance(b)].sort(
    (x, y) => x - y,
  );
  return (high + 0.05) / (low + 0.05);
}
