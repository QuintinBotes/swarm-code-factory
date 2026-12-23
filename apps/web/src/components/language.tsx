"use client";

import { Languages } from "lucide-react";
import { Fragment, useEffect, useSyncExternalStore, type ReactNode } from "react";

import {
  chooseLanguage,
  LANGUAGES,
  showLanguage,
  shownLanguage,
  subscribeLanguage,
  t,
  type Language,
} from "@/lib/i18n";

/**
 * Shows the app in `language`, which the server chose, until the person chooses another.
 * A page in Chinese waits for its catalogue, so no English flashes first. The key draws
 * every screen again after a change, as `t` is not a hook.
 */
export function LanguageProvider({
  language,
  children,
}: {
  language: Language;
  children: ReactNode;
}) {
  const shown = useSyncExternalStore(subscribeLanguage, shownLanguage, () =>
    language === "en" ? "en" : null,
  );
  useEffect(() => {
    if (shownLanguage() === null) void showLanguage(language);
  }, [language]);
  return shown === null ? null : <Fragment key={shown}>{children}</Fragment>;
}

/** Chooses the app's language and remembers it. */
export function LanguageSelect() {
  const shown = useSyncExternalStore(subscribeLanguage, shownLanguage, () => "en" as const);
  return (
    <label className="relative inline-flex items-center">
      <Languages aria-hidden className="pointer-events-none absolute left-2 h-4 w-4" />
      <span className="sr-only">{t("Language")}</span>
      <select
        value={shown ?? "en"}
        onChange={(event) => void chooseLanguage(event.target.value as Language)}
        className="h-9 w-9 cursor-pointer appearance-none rounded-md bg-background pl-8 pr-2 text-xs text-transparent hover:bg-accent sm:w-auto sm:text-foreground [&>option]:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {Object.entries(LANGUAGES).map(([language, name]) => (
          <option key={language} value={language} lang={language}>
            {name}
          </option>
        ))}
      </select>
    </label>
  );
}
