"use client";

import { KeyRound, TriangleAlert } from "lucide-react";
import { useState } from "react";

import { CopyField } from "@/components/sso/copy-field";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { ScfApiClient } from "@/lib/api/client";
import { useReplacePmWebhookSecret } from "@/lib/api/pm";
import type { PmConnection, PmConnectionWithSecret } from "@/lib/api/types";

import { t } from "@/lib/i18n";

import { providerLabel } from "./pm-meta";

/**
 * A connection's webhook secret, shown once: right after connecting (`created`),
 * or after the admin confirms making a new one, which ends the old one at once.
 */
export function WebhookSecretDialog({
  connection,
  created,
  client,
  errorMessage,
  onClose,
}: {
  connection: PmConnection;
  created?: PmConnectionWithSecret;
  client: ScfApiClient;
  errorMessage: (error: unknown) => string;
  onClose: () => void;
}) {
  const replace = useReplacePmWebhookSecret(client);
  const [shown, setShown] = useState(created);
  const provider = providerLabel(connection.provider);

  return (
    <Dialog open onOpenChange={(open) => (open ? undefined : onClose())}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 font-display">
            <KeyRound aria-hidden className="h-5 w-5 text-primary" />
            {shown ? t("Copy the webhook secret") : t("Make a new webhook secret?")}
          </DialogTitle>
          <DialogDescription>
            {shown
              ? t("Enter both values in the webhook settings at {provider}.", { provider })
              : t(
                "The old secret stops working at once. SCF refuses every event from {provider} until you enter the new one there.",
                { provider },
              )}
          </DialogDescription>
        </DialogHeader>

        {shown ? (
          <div className="flex min-w-0 flex-col gap-4" data-testid="pm-webhook-secret">
            <div className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning">
              <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
              <span>
                {t("The secret is shown only this once. If you lose it, make a new one.")}
              </span>
            </div>
            <CopyField
              label={t("Webhook address")}
              value={client.pmWebhookUrl(shown.provider, shown.id)}
            />
            <CopyField label={t("Webhook secret")} value={shown.webhook_secret} />
            <div className="flex justify-end">
              <button
                type="button"
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {t("I've saved it")}
              </button>
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-4">
            {replace.isError ? (
              <p role="alert" className="text-sm text-danger">
                {errorMessage(replace.error)}
              </p>
            ) : null}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-md border border-border px-3 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {t("Cancel")}
              </button>
              <button
                type="button"
                data-testid="pm-webhook-secret-confirm"
                disabled={replace.isPending}
                onClick={() =>
                  replace.mutate(connection.id, { onSuccess: setShown })
                }
                className="inline-flex h-9 items-center rounded-md bg-primary px-4 text-sm font-semibold text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
              >
                {t("Make new secret")}
              </button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
