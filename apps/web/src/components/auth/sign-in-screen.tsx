"use client";

import { Loader2, LogIn } from "lucide-react";
import { useId, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { t } from "@/lib/i18n";

export interface SignInScreenProps {
  /** Injectable for tests. */
  client?: ScfApiClient;
  /** Sends the browser to the identity provider; injectable because jsdom cannot navigate. */
  navigate?: (url: string) => void;
}

/** The path to come back to after sign-in: where the visitor was going, less any old callback error. */
function currentPath(): string {
  const params = new URLSearchParams(window.location.search);
  params.delete("error");
  const query = params.toString();
  return `${window.location.pathname}${query ? `?${query}` : ""}`;
}

/**
 * What each `?error=` code the API's sign-in callback sends back means. The API
 * sends only these codes, never the identity provider's own text.
 */
export const CALLBACK_ERROR_MESSAGES: Record<string, string> = {
  get expired() { return t("That sign-in expired or was already used. Start again."); },
  get idp_error() {
    return t("Your identity provider did not complete the sign-in. Try again, or ask your administrator.");
  },
  get invalid_response() {
    return t("The identity provider's answer could not be verified. Try again, or ask your administrator.");
  },
  get not_allowed() {
    return t("Your account is not allowed into this workspace. Ask your administrator to add you.");
  },
  get unavailable() {
    return t("Sign-in through your identity provider is not available right now. Ask your administrator.");
  },
};

/**
 * How an administrator gets in without an identity provider. It holds only the address
 * the visitor typed, quoted for a shell: nothing here says what exists on the server.
 */
function signInLinkCommand(email: string): string {
  return `scf-cli admin sign-in-link --email='${email.replaceAll("'", `'\\''`)}'`;
}

/** The message for the `error` the sign-in callback left on the address, if any. */
function callbackError(): string | null {
  if (typeof window === "undefined") return null;
  const code = new URLSearchParams(window.location.search).get("error");
  if (code === null) return null;
  return Object.hasOwn(CALLBACK_ERROR_MESSAGES, code)
    ? CALLBACK_ERROR_MESSAGES[code]!
    : t("Sign-in did not complete. Try again, or ask your administrator.");
}

/**
 * The way in for a visitor without a session.
 *
 * It asks for a work email, asks the API which identity provider owns that
 * address (home-realm discovery), and sends the browser there with the current
 * path as `next`, so sign-in ends on the page that was asked for. The identity
 * provider's callback sets an HTTP-only session cookie; nothing is stored here.
 */
export function SignInScreen({
  client = apiClient,
  navigate = (url) => window.location.assign(url),
}: SignInScreenProps) {
  const [email, setEmail] = useState("");
  const [checking, setChecking] = useState(false);
  /** The address no identity provider owns, as it was when checked. */
  const [noProvider, setNoProvider] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(callbackError);
  const fieldId = useId();

  async function submit(event: FormEvent) {
    event.preventDefault();
    const address = email.trim();
    if (!address.includes("@")) {
      setError("Enter your work email.");
      return;
    }
    setChecking(true);
    setError(null);
    setNoProvider(null);
    try {
      const found = await client.discoverSso({ email: address });
      if (found.sso && found.redirect) {
        navigate(client.signInUrl(found.redirect, currentPath()));
        return;
      }
      setNoProvider(address);
    } catch {
      setError(`Could not reach the API at ${client.baseUrl}. Check that the stack is up.`);
    } finally {
      setChecking(false);
    }
  }

  return (
    <EmptyState
      data-testid="sign-in-screen"
      icon={<LogIn aria-hidden />}
      title={t("Sign in to Swarm Code Factory")}
      description={t("Enter your work email to continue with your workspace's identity provider.")}
      action={
        <form onSubmit={submit} className="flex w-full max-w-sm flex-col gap-3 text-left">
          <label htmlFor={fieldId} className="text-sm font-medium">
            {t("Work email")}
          </label>
          <input
            id={fieldId}
            type="email"
            autoComplete="email"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            className="h-10 rounded-md border border-input bg-background px-3 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
          />
          {error ? (
            <p role="alert" data-testid="sign-in-error" className="text-sm text-destructive">
              {error}
            </p>
          ) : null}
          {noProvider !== null ? (
            <div
              role="status"
              data-testid="sign-in-no-provider"
              className="flex flex-col gap-2 text-sm text-muted-foreground"
            >
              <p>
                {t("No identity provider is set up for that address. Until one is, an administrator signs in with a single-use link, which this command prints in the API container:")}
              </p>
              <code className="select-all break-words rounded-md border border-border bg-muted px-3 py-2 font-mono text-xs text-foreground">
                {signInLinkCommand(noProvider)}
              </code>
              <p>
                {t("The address must be the administrator's. If the installation has several workspaces, the command asks for one.")}
              </p>
              <p>
                {t("Open the link it prints. Once signed in, they can set up an identity provider under Settings, SSO.")}
              </p>
            </div>
          ) : null}
          <Button type="submit" disabled={checking}>
            {checking ? <Loader2 aria-hidden className="animate-spin" /> : null}
            {checking ? t("Checking…") : t("Continue")}
          </Button>
        </form>
      }
    />
  );
}
