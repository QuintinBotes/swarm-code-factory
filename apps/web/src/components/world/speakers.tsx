"use client";

/**
 * Who speaks in a recording (#785): "Speaker 1" until a person says who it is. A name
 * counts for this recording only, because nothing of a voice is kept.
 */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import { useCurrentUser } from "@/lib/api/hooks";
import type { WorldDocumentPageOut } from "@/lib/api/types";

import { t } from "@/lib/i18n";

import { FIELD } from "./world-form";
import { errorDetail } from "./world-format";

export function Speakers({
  document,
  client,
}: {
  document: WorldDocumentPageOut;
  client: ScfApiClient;
}) {
  const role = useCurrentUser(client).data?.role;
  const speakers = Object.entries(document.speakers);
  if (speakers.length === 0) return null;
  const mayName = role === "admin" || role === "member";
  return (
    <section className="flex flex-col gap-2">
      <h2 className="text-sm font-semibold text-foreground">{t("Speakers")}</h2>
      <ul className="flex flex-col gap-2 text-sm">
        {speakers.map(([label, name]) => (
          <li key={label}>
            {mayName ? (
              <NameSpeaker documentId={document.id} label={label} name={name} client={client} />
            ) : (
              (name ?? label)
            )}
          </li>
        ))}
      </ul>
      {mayName ? (
        <p className="text-xs text-muted-foreground">
          {t("A name counts for this recording only. Voices aren't recognised.")}
        </p>
      ) : null}
    </section>
  );
}

function NameSpeaker({
  documentId,
  label,
  name,
  client,
}: {
  documentId: string;
  label: string;
  name: string | null;
  client: ScfApiClient;
}) {
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState(name ?? "");
  const save = useMutation({
    mutationFn: () => client.nameSpeaker(documentId, label, typed.trim() || null),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["world", "document", documentId] }),
  });
  const id = `speaker-${label.replace(/\W/g, "-")}`;
  return (
    <form
      className="flex flex-col gap-1"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      <label htmlFor={id} className="text-xs text-muted-foreground">
        {label}
      </label>
      <div className="flex gap-2">
        <input
          id={id}
          maxLength={200}
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
          className={FIELD}
        />
        <Button
          type="submit"
          variant="outline"
          size="sm"
          disabled={save.isPending || typed.trim() === (name ?? "")}
        >
          {t("Save")}{" "}<span className="sr-only">{t("the name of {label}", { label })}</span>
        </Button>
      </div>
      <div aria-live="polite">
        {save.isError ? (
          <span role="alert" className="text-xs text-danger">
            {errorDetail(save.error)}
          </span>
        ) : null}
      </div>
    </form>
  );
}
