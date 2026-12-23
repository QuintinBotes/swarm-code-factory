"use client";

import type { ReactNode } from "react";

import { CommandPaletteProvider } from "@/components/command-palette";
import { LanguageProvider } from "@/components/language";
import { QueryProvider } from "@/components/query-provider";
import { Toaster } from "@/components/ui/toast";
import type { Language } from "@/lib/i18n";

/**
 * Client-side provider stack mounted once in the root layout: data fetching
 * (TanStack Query) wraps the language, whose change draws every screen again; that wraps the global Cmd+K command palette, plus the single
 * toast stack every screen's action confirmations render into.
 */
export function Providers({ language, children }: { language: Language; children: ReactNode }) {
  return (
    <QueryProvider>
      <LanguageProvider language={language}>
        <CommandPaletteProvider>
          {children}
          <Toaster />
        </CommandPaletteProvider>
      </LanguageProvider>
    </QueryProvider>
  );
}
