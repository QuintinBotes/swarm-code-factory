"use client";

import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import type { ScfApiClient } from "@/lib/api/client";
import type { WorldTimeQuery } from "@/lib/api/types";

const SELECT =
  "rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

/** Download the facts or the vocabulary (#776, admins), at the moment the page is set to. */
export function ExportMenu({ client, time }: { client: ScfApiClient; time: WorldTimeQuery }) {
  const id = useId();
  const [what, setWhat] = useState<"facts" | "vocabulary">("facts");
  const [format, setFormat] = useState<"turtle" | "jsonld">("turtle");
  const past = Boolean(time.at || time.as_of);
  return (
    <details className="text-sm">
      <summary className="cursor-pointer font-medium text-foreground">Export</summary>
      <div className="mt-2 flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-4 py-3">
        <label htmlFor={`${id}-what`} className="flex flex-col gap-1">
          What
          <select
            id={`${id}-what`}
            value={what}
            onChange={(event) => setWhat(event.target.value as typeof what)}
            className={SELECT}
          >
            <option value="facts">Facts</option>
            <option value="vocabulary">Vocabulary</option>
          </select>
        </label>
        <label htmlFor={`${id}-format`} className="flex flex-col gap-1">
          Format
          <select
            id={`${id}-format`}
            value={format}
            onChange={(event) => setFormat(event.target.value as typeof format)}
            className={SELECT}
          >
            <option value="turtle">Turtle</option>
            <option value="jsonld">JSON-LD</option>
          </select>
        </label>
        <Button asChild variant="outline">
          <a href={client.worldExportUrl(what, { format, ...time })} download>
            Download
          </a>
        </Button>
        <p className="basis-full text-muted-foreground">
          {what === "vocabulary"
            ? "The vocabulary as it is now."
            : past
              ? "Every fact at the moment set under Time travel."
              : "Every fact as it is now. Set another moment under Time travel."}
        </p>
      </div>
    </details>
  );
}
