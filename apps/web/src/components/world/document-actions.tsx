"use client";

/** Deleting a document, and undoing that for 30 days (#761). */

import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/ui/confirm-button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { WorldDocumentOut } from "@/lib/api/types";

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
  const change = useMutation({
    mutationFn: () =>
      deleted ? client.restoreWorldDocument(document.id) : client.deleteWorldDocument(document.id),
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: ["world"] }),
        queryClient.invalidateQueries({ queryKey: ["knowledge"] }),
      ]),
  });
  const name = documentName(document);
  const mayChange = role === "admin" || role === "member";

  return (
    <div className="flex flex-col items-start gap-1 text-xs">
      {document.deleted_at ? (
        <span className="text-muted-foreground">
          {document.can_restore ? "Deleted" : "Deleted or gone from its source"} on{" "}
          {formatTimestamp(document.deleted_at)}
        </span>
      ) : null}
      {!mayChange ? null : !deleted ? (
        <ConfirmButton
          label="Delete"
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
          Undo <span className="sr-only">deleting {name}</span>
        </Button>
      ) : null}
      <div aria-live="polite">
        {change.isError ? (
          <span role="alert" className="text-danger">
            {errorDetail(change.error)}
          </span>
        ) : null}
      </div>
    </div>
  );
}
