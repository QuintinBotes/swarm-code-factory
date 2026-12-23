/**
 * The app's words, in the person's language (#788).
 *
 * The English text is its own key, so text without a translation shows in English and
 * never as a key. `zh-CN.json` lists each English text beside its Chinese; `Message` is
 * its keys, so text that is not in the catalogue does not compile. A `||note` at the end
 * of a text tells two meanings of one English word apart and is not shown.
 *
 * `t` is a plain function, so labels outside components can use it. It reads the language
 * this page shows, which is set only in the browser: the server serves every person at
 * once, and answers English or, for Chinese, nothing (see `LanguageProvider`). A label in
 * an object made once, when its module loads, is a getter, so that it is read when shown.
 */

import { createElement, Fragment, type ReactNode } from "react";

import type chinese from "./zh-CN.json";

export type Message = keyof typeof chinese;
export type Language = "en" | "zh-CN";

/** Each language by its own name. */
export const LANGUAGES: Record<Language, string> = { en: "English", "zh-CN": "简体中文" };
export const LANGUAGE_COOKIE = "scf-language";

const isLanguage = (value: string | undefined): value is Language =>
  value !== undefined && Object.hasOwn(LANGUAGES, value);

/** What the server shows: the person's choice, else what their browser asks for first. */
export function requestLanguage(
  chosen: string | undefined,
  acceptLanguage: string | null,
): Language {
  if (isLanguage(chosen)) return chosen;
  const wanted = (acceptLanguage ?? "")
    .split(",")
    .map((entry) => {
      const [tag, ...params] = entry.trim().toLowerCase().split(";");
      const q = params.find((param) => param.trim().startsWith("q="));
      return { tag: tag.split("-")[0], q: q ? Number(q.trim().slice(2)) : 1 };
    })
    .filter(({ tag, q }) => (tag === "zh" || tag === "en") && q > 0)
    .sort((a, b) => b.q - a.q)[0];
  return wanted?.tag === "zh" ? "zh-CN" : "en";
}

let translations: Record<string, string> = {};
/** `null` until the catalogue of a page the server sent in Chinese has loaded. */
let shown: Language | null =
  typeof document !== "undefined" && document.documentElement.lang === "zh-CN" ? null : "en";
const listeners = new Set<() => void>();

export const shownLanguage = () => shown;

/** For `useSyncExternalStore`. */
export function subscribeLanguage(onChange: () => void): () => void {
  listeners.add(onChange);
  return () => void listeners.delete(onChange);
}

/** Show the page in `language`. English when the catalogue does not load. */
export async function showLanguage(language: Language): Promise<void> {
  let next = language;
  if (language === "zh-CN") {
    try {
      translations = (await import("./zh-CN.json")).default;
    } catch {
      next = "en";
    }
  }
  if (next === "en") translations = {};
  shown = next;
  document.documentElement.lang = next;
  listeners.forEach((listener) => listener());
}

/** Show `language` now and at the next visit. */
export function chooseLanguage(language: Language): Promise<void> {
  document.cookie = `${LANGUAGE_COOKIE}=${language}; Path=/; Max-Age=31536000; SameSite=Lax`;
  return showLanguage(language);
}

const inLanguage = (text: Message): string => translations[text] ?? text.replace(/\|\|.*$/, "");

/** `text` in the person's language, each `{name}` replaced by its value. */
export function t(text: Message, values: Record<string, string | number> = {}): string {
  return inLanguage(text).replace(/\{(\w+)\}/g, (whole, name: string) =>
    name in values ? String(values[name]) : whole,
  );
}

/** As `t`, for values that are elements, such as a link inside a sentence. */
export function rich(text: Message, values: Record<string, ReactNode>): ReactNode {
  const parts = inLanguage(text)
    .split(/\{(\w+)\}/)
    .map((part, index) => (index % 2 === 0 ? part : values[part]));
  return createElement(Fragment, null, ...parts);
}

/** The locale for dates and numbers: Chinese, or `english`, by default the browser's own. */
export function locale(english?: string): string {
  if (shown === "zh-CN") return "zh-CN";
  if (english) return english;
  const own = typeof navigator === "undefined" ? "" : navigator.language;
  return own.startsWith("en") ? own : "en-US";
}
