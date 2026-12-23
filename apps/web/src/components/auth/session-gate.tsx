"use client";

import { CloudOff, LogOut, ShieldCheck } from "lucide-react";
import type { ReactNode } from "react";

import { SignInScreen } from "@/components/auth/sign-in-screen";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useApiSession } from "@/lib/api/use-api-session";
import { rich, t } from "@/lib/i18n";

/**
 * Top-bar session control: who is signed in, and the way out. Signed out, it
 * renders nothing: the {@link SessionGate} shows the sign-in screen instead.
 */
export function SessionMenu({ client = apiClient }: { client?: ScfApiClient } = {}) {
  const { status, principal, signOut } = useApiSession(client);

  if (status !== "signed-in" || !principal) {
    return null;
  }

  return (
    <div className="flex items-center gap-2" data-testid="session-menu">
      <span className="hidden items-center gap-1.5 text-xs text-muted-foreground sm:flex">
        <ShieldCheck aria-hidden className="h-3.5 w-3.5" />
        {principal.email ?? principal.role}
      </span>
      <Button size="sm" variant="ghost" onClick={() => void signOut()} aria-label={t("Sign out")}>
        <LogOut aria-hidden />
        <span className="hidden sm:inline">{t("Sign out")}</span>
      </Button>
    </div>
  );
}

/**
 * Renders `children` once the session cookie resolves to a person, and the
 * sign-in screen when it does not (no session, an expired one, or any request
 * answered 401). Without it, a visitor gets the navigation over skeletons that
 * never resolve, with nothing saying that they are not signed in.
 */
export function SessionGate({
  children,
  client = apiClient,
  navigate,
}: {
  children: ReactNode;
  client?: ScfApiClient;
  navigate?: (url: string) => void;
}) {
  const { status } = useApiSession(client);

  if (status === "loading") {
    // Render nothing rather than flash the sign-in screen at someone signed in.
    return null;
  }
  if (status === "signed-in") {
    return <>{children}</>;
  }
  if (status === "unreachable") {
    return (
      <EmptyState
        data-testid="session-unreachable"
        icon={<CloudOff aria-hidden />}
        title={t("Cannot reach the SCF API")}
        description={
          <>
            {rich(
              "Reaching the API at {baseUrl}. Check that the stack is up, then reload.",
              { baseUrl: <code className="font-mono">{client.baseUrl}</code> },
            )}
          </>
        }
      />
    );
  }
  return <SignInScreen client={client} navigate={navigate} />;
}
