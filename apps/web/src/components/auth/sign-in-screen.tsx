"use client";

import { Loader2, LogIn } from "lucide-react";
import { useId, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { apiClient, type ScfApiClient } from "@/lib/api/client";

export interface SignInScreenProps {
  /** Injectable for tests. */
  client?: ScfApiClient;
  /** Sends the browser to the identity provider; injectable because jsdom cannot navigate. */
  navigate?: (url: string) => void;
}

/** The path to come back to after sign-in: where the visitor was going. */
function currentPath(): string {
  return `${window.location.pathname}${window.location.search}`;
}

/** The `error` the sign-in callback left on the address, if any. */
function callbackError(): string | null {
  return typeof window === "undefined"
    ? null
    : new URLSearchParams(window.location.search).get("error");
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
  const [noProvider, setNoProvider] = useState(false);
  const [error, setError] = useState<string | null>(() =>
    callbackError() ? "Sign-in did not complete. Try again, or ask your administrator." : null,
  );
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
    setNoProvider(false);
    try {
      const found = await client.discoverSso({ email: address });
      if (found.sso && found.redirect) {
        navigate(client.signInUrl(found.redirect, currentPath()));
        return;
      }
      setNoProvider(true);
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
      title="Sign in to Swarm Code Factory"
      description="Enter your work email to continue with your workspace's identity provider."
      action={
        <form onSubmit={submit} className="flex w-full max-w-sm flex-col gap-3 text-left">
          <label htmlFor={fieldId} className="text-sm font-medium">
            Work email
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
          {noProvider ? (
            <p role="status" data-testid="sign-in-no-provider" className="text-sm text-muted-foreground">
              No identity provider is set up for that address. Until one is, the
              first administrator signs in with a single-use link printed by a
              command on the server; once signed in, they can set one up under
              Settings, SSO.
            </p>
          ) : null}
          <Button type="submit" disabled={checking}>
            {checking ? <Loader2 aria-hidden className="animate-spin" /> : null}
            {checking ? "Checking…" : "Continue"}
          </Button>
        </form>
      }
    />
  );
}
