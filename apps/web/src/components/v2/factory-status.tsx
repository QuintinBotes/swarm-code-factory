"use client";

import { CircleCheck, CirclePause, Pause, Play } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { toast } from "@/components/ui/toast";
import { apiClient, type ScfApiClient } from "@/lib/api/client";
import { useFactoryStatus, useSetFactoryPause } from "@/lib/api/factory";
import { useApiSession } from "@/lib/api/use-api-session";
import { t } from "@/lib/i18n";

/**
 * Whether the factory is running, and an admin's Pause or Resume (#610). Nothing
 * on an API without the pause routes.
 */
export function FactoryStatus({ client = apiClient }: { client?: ScfApiClient }) {
  const { status: session, principal } = useApiSession(client);
  const { data } = useFactoryStatus(session === "signed-in", client);
  const change = useSetFactoryPause(client);
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");

  if (!data) {
    return null;
  }
  // A pause of one repository leaves the factory running; the other two stop it.
  const stop = data.pauses.find((pause) => pause.scope !== "repository");
  const Icon = data.paused ? CirclePause : CircleCheck;
  const label = stop ? t("Paused") : data.paused ? t("Partly paused") : t("Running");

  const pause = () =>
    change.mutate(
      { pause: reason.trim() },
      {
        onSuccess: () => {
          setAsking(false);
          setReason("");
        },
        onError: () => toast.error(t("Could not pause the factory.")),
      },
    );
  const resume = (everywhere: boolean) =>
    change.mutate(
      { resume: { everywhere } },
      { onError: () => toast.error(t("Could not resume the factory.")) },
    );

  return (
    <div data-testid="factory-status" className="flex items-center gap-2 text-sm">
      <span
        title={data.pauses.map((p) => `${p.covers}: ${p.reason}`).join("\n") || undefined}
        className="flex items-center gap-1.5 text-muted-foreground"
      >
        <Icon aria-hidden className="h-4 w-4" />
        <span className="sr-only">{t("Factory:")}{" "}</span>
        {label}
        {data.autonomy_disabled ? t(", people approve everything") : null}
      </span>
      {principal?.role !== "admin" ? null : stop ? (
        <Button
          size="sm"
          variant="outline"
          disabled={change.isPending}
          onClick={() => resume(stop.scope === "every_workspace")}
        >
          <Play aria-hidden />
          {t("Resume")}
        </Button>
      ) : (
        <Button size="sm" variant="outline" onClick={() => setAsking(true)}>
          <Pause aria-hidden />
          {t("Pause")}
        </Button>
      )}
      <Dialog open={asking} onOpenChange={setAsking}>
        <DialogContent>
          <DialogTitle>{t("Pause the factory")}</DialogTitle>
          <DialogDescription>
            {t("No new run starts, and runs in flight wait at their next step until you resume.")}
          </DialogDescription>
          <form
            className="flex flex-col gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              pause();
            }}
          >
            <label htmlFor="pause-reason" className="text-sm font-medium">
              {t("Reason")}
            </label>
            <input
              id="pause-reason"
              maxLength={500}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              className="h-10 rounded-md border border-input bg-background px-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <Button type="submit" disabled={change.isPending || !reason.trim()}>
              {t("Pause the factory")}
            </Button>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
