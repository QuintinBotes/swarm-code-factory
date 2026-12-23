import type { Metadata } from "next";
import { cookies, headers } from "next/headers";
import type { ReactNode } from "react";

import { LANGUAGE_COOKIE, requestLanguage, t } from "@/lib/i18n";
import { THEME_INIT_SCRIPT } from "@/lib/theme";

import { Providers } from "./providers";

import "./globals.css";

export const metadata: Metadata = {
  title: "Swarm Code Factory",
  description: t("Swarm Code Factory — From specification to shipped software."),
};

export default async function RootLayout({
  children,
}: {
  children: ReactNode;
}) {
  // The middleware's per-request CSP nonce; without it the theme script is blocked.
  const request = await headers();
  const nonce = request.get("x-nonce") ?? undefined;
  const language = requestLanguage(
    (await cookies()).get(LANGUAGE_COOKIE)?.value,
    request.get("accept-language"),
  );
  return (
    <html lang={language} suppressHydrationWarning>
      <head>
        <script
          nonce={nonce}
          suppressHydrationWarning
          dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }}
        />
      </head>
      <body className="min-h-screen bg-background font-sans text-foreground antialiased">
        <Providers language={language}>{children}</Providers>
      </body>
    </html>
  );
}
