"use client";

/** Deleting a document, and undoing that for 30 days (#761). */

import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/ui/confirm-button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { WorldDocumentOut } from "@/lib/api/types";

import { t } from "@/lib/i18n";

import { documentName, errorDetail, formatTimestamp } from "./world-format";

export function DocumentActions({
  document,
  client,
}: {
  document: WorldDocumentOut;
  client: ScfApiClient;
}) {
  const role = useCurrentUser(client).data?.role;
  const queryClient = useQueryClient();
  const deleted = document.deleted_at !== null;
  const unread = !deleted && document.index_state === "failed";
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: ["world"] }),
      queryClient.invalidateQueries({ queryKey: ["knowledge"] }),
    ]);
  const retry = useMutation({
    mutationFn: () => client.retryDocumentFile(document.id),
    onSuccess: refresh,
  });
  const change = useMutation({
    mutationFn: () =>
      deleted ? client.restoreWorldDocument(document.id) : client.deleteWorldDocument(document.id),
    onSuccess: refresh,
  });
  const name = documentName(document);
  const mayChange = role === "admin" || role === "member";

  return (
    <div className="flex flex-col items-start gap-1 text-xs">
      {document.deleted_at ? (
        <span className="text-muted-foreground">
          {document.can_restore ? t("Deleted on {deleted_at}", { deleted_at: formatTimestamp(document.deleted_at) }) : t(
            "Deleted or gone from its source on {deleted_at}",
            { deleted_at: formatTimestamp(document.deleted_at) },
          )}
        </span>
      ) : null}
      {mayChange && unread ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={retry.isPending}
          onClick={() => retry.mutate()}
        >
          {t("Read it again")}
        </Button>
      ) : null}
      {!mayChange ? null : !deleted ? (
        <ConfirmButton
          label={t("Delete")}
          name={name}
          pending={change.isPending}
          onConfirm={() => change.mutate()}
        />
      ) : document.can_restore ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={change.isPending}
          onClick={() => change.mutate()}
        >
          {t("Undo")}{" "}<span className="sr-only">{t("deleting {name}", { name })}</span>
        </Button>
      ) : null}
      <div aria-live="polite">
        {change.isError || retry.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(change.error ?? retry.error)}
          </span>
        ) : null}
      </div>
    </div>
  );
}
