import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";

import ts from "typescript";
import { describe, expect, it } from "vitest";

import { CODES } from "./codes";
import { findText } from "./find-text";
import chinese from "./zh-CN.json";

const SRC = `${import.meta.dirname}/../..`;
const files = (readdirSync(SRC, { recursive: true }) as string[]).filter(
  (file) => /\.tsx?$/.test(file) && !/\.test\.|\.d\.ts$|^lib\/i18n\//.test(file),
);
const read = (file: string) => readFileSync(`${SRC}/${file}`, "utf8");
const placeholders = (text: string) => [...new Set(text.match(/\{\w+\}/g))].sort();

/** The texts a file asks `t` or `rich` for. */
function asked(file: string): string[] {
  const texts: string[] = [];
  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node) && /^(t|rich)$/.test(node.expression.getText())) {
      const [text] = node.arguments;
      if (ts.isStringLiteral(text)) texts.push(text.text);
    }
    ts.forEachChild(node, visit);
  };
  visit(ts.createSourceFile(file, read(file), ts.ScriptTarget.Latest, true));
  return texts;
}

describe("the catalogue", () => {
  it("has every text that a screen shows", () => {
    expect(
      files.flatMap((file) =>
        findText(file, read(file)).map(({ line, text }) => `${file}:${line} ${text}`),
      ),
    ).toEqual([]);
  });

  it("has a Chinese text for each English one, with the same placeholders", () => {
    for (const [english, translated] of Object.entries(chinese)) {
      expect(translated.trim(), english).not.toBe("");
      expect(placeholders(translated), english).toEqual(placeholders(english));
    }
  });

  // The server renders for everybody at once, so what it renders would stay English.
  it("is read only by files that run in the browser", () => {
    const onServer = new Set<string>();
    const walk = (file: string) => {
      if (onServer.has(file) || /^"use client"/.test(read(file))) return;
      onServer.add(file);
      for (const [, path] of read(file).matchAll(/ from "((?:@|\.\.?)\/[^"]+)"/g)) {
        const base = path.startsWith("@/") ? path.slice(2) : join(dirname(file), path);
        const found = [`${base}.tsx`, `${base}.ts`, `${base}/index.ts`].find((one) =>
          files.includes(one),
        );
        if (found) walk(found);
      }
    };
    files.filter((file) => file.startsWith("app/")).forEach(walk);
    expect([...onServer].filter((file) => asked(file).length > 0)).toEqual(["app/layout.tsx"]);
  });

  it("has nothing that no screen uses", () => {
    const used = new Set<string>([...CODES, ...files.flatMap(asked)]);
    expect(Object.keys(chinese).filter((text) => !used.has(text))).toEqual([]);
  });
});

describe("findText", () => {
  it.each([
    ["text in an element", "<p>Loading</p>"],
    ["a label", '<button aria-label="Close" />'],
    ["a choice of texts", '<p>{ready ? "yes" : "—"}</p>'],
    ["a label in an object", 'const LABELS = { done: "Done" };'],
    ["a sentence in a helper", 'function why() { return "Nobody asked."; }'],
    ["a text in a switch", 'function why(x: string) { switch (x) { case "a": return "Nobody"; } }'],
    ["words around a value", "const age = `${days}d ago`;"],
    ["a figure with its unit", "<Tile value={`${days} days`} />"],
  ])("finds %s", (_, code) => {
    expect(findText("x.tsx", code)).toHaveLength(1);
  });

  it.each([
    ["text from the catalogue", '<p title={t("Close")}>{t("Loading")}</p>'],
    ["a class", '<p className="Flex items-center" id="Main" />'],
    ["code", "<code>Make up</code>"],
    ["a comparison", 'if (event.key === "Escape") stop();'],
    ["an error for a developer", 'throw new Error("No such thing");'],
    ["a product's name", "<p>GitHub</p>"],
  ])("leaves %s", (_, code) => {
    expect(findText("x.tsx", code)).toEqual([]);
  });
});
