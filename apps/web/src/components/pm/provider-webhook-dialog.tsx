"use client";

import { KeyRound } from "lucide-react";
import { type FormEvent, useState } from "react";

import { CopyField } from "@/components/sso/copy-field";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { ScfApiClient } from "@/lib/api/client";
import { useEnterPmWebhookSecret, useStartPmWebhookSetup } from "@/lib/api/pm";
import type { PmConnection, PmProvider } from "@/lib/api/types";
import { t } from "@/lib/i18n";

import { providerLabel } from "./pm-meta";

/** Where the provider shows the secret that it signs with; Asana sends its own. */
const SECRET_HINTS: Partial<Record<PmProvider, string>> = {
  get clickup() { return t("ClickUp returns it when you create the webhook."); },
  get linear() { return t("It is on the webhook's page in Linear."); },
  get monday() { return t("The signing secret of the monday.com app that creates the webhook."); },
  get trello() { return t("The secret of the Trello app that the API key belongs to."); },
};
const HANDSHAKE: PmProvider[] = ["asana", "monday"];

/** Whether this provider makes the webhook secret itself, so SCF's is of no use to it. */
export function makesItsOwnSecret(provider: PmProvider): boolean {
  return provider in SECRET_HINTS || HANDSHAKE.includes(provider);
}

const BUTTON =
  "inline-flex h-9 items-center rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50";

/** Set up the webhook of a provider that makes the secret itself (#1083). */
export function ProviderWebhookDialog({
  connection,
  client,
  errorMessage,
  onClose,
}: {
  connection: PmConnection;
  client: ScfApiClient;
  errorMessage: (error: unknown) => string;
  onClose: () => void;
}) {
  const start = useStartPmWebhookSetup(client);
  const enter = useEnterPmWebhookSecret(client);
  const [secret, setSecret] = useState("");
  const provider = providerLabel(connection.provider);
  const hint = SECRET_HINTS[connection.provider];
  const error = start.error ?? enter.error;

  return (
    <Dialog open onOpenChange={(open) => (open ? undefined : onClose())}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 font-display">
            <KeyRound aria-hidden className="h-5 w-5 text-primary" />
            {t("Set up the webhook")}
          </DialogTitle>
          <DialogDescription>
            {t("Create a webhook at {provider} that sends to this address.", { provider })}
          </DialogDescription>
        </DialogHeader>
        <div className="flex min-w-0 flex-col gap-4" data-testid="pm-provider-webhook">
          <CopyField label={t("Webhook address")} value={connection.webhook_url} />
          {HANDSHAKE.includes(connection.provider) ? (
            <div className="flex flex-col items-start gap-2">
              <p className="text-sm text-muted-foreground">
                {connection.provider === "asana"
                  ? t("First press Start. SCF then accepts one request from Asana to set the webhook up, for 15 minutes. The webhook you had before stops working.")
                  : t("First press Start. SCF then answers one check of the address by monday.com, for 15 minutes. Start again for each webhook.")}
              </p>
              <button
                type="button"
                disabled={start.isPending}
                onClick={() => start.mutate(connection.id)}
                className={BUTTON}
              >
                {t("Start")}
              </button>
              {start.isSuccess ? (
                <p role="status" className="text-sm">
                  {t("SCF is waiting. Create the webhook at {provider} now.", { provider })}
                </p>
              ) : null}
            </div>
          ) : null}
          {hint ? (
            <form
              className="flex flex-col gap-2"
              onSubmit={(e: FormEvent) => {
                e.preventDefault();
                enter.mutate(
                  { connectionId: connection.id, secret: secret.trim() },
                  { onSuccess: onClose },
                );
              }}
            >
              <label className="flex flex-col gap-1.5 text-sm font-medium">
                {t("Webhook secret from {provider}", { provider })}
                <input
                  type="password"
                  autoComplete="off"
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  className="h-9 rounded-md border border-input bg-background px-3 font-mono text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              </label>
              <p className="text-xs text-muted-foreground">
                {hint} {t("It replaces the secret there is, and SCF never shows it again.")}
              </p>
              <button
                type="submit"
                disabled={!secret.trim() || enter.isPending}
                className={`${BUTTON} self-end`}
              >
                {t("Save secret")}
              </button>
            </form>
          ) : null}
          {error ? (
            <p role="alert" className="text-sm text-danger">
              {errorMessage(error)}
            </p>
          ) : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}
