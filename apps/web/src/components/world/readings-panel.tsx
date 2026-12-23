"use client";

/** The Failed readings tab: documents SCF couldn't read for facts, oldest first. */

import { FileWarning } from "lucide-react";
import Link from "next/link";

import type { ScfApiClient } from "@/lib/api/client";
import type { WorldDocumentOut } from "@/lib/api/types";
import { useWorldFailedReadings } from "@/lib/api/world";

import { rich, t } from "@/lib/i18n";

import { ChangeJob } from "./jobs-view";
import { Paged } from "./paged";
import { documentName, formatTimestamp } from "./world-format";

export function ReadingsPanel({ client }: { client: ScfApiClient }) {
  const readings = useWorldFailedReadings(client);
  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm text-muted-foreground">
        {rich(
          "All background work is on the {link}.",
          {
            link: <Link href="/knowledge/jobs" className="underline">
          {t("Jobs page")}
        </Link>,
          },
        )}
      </p>
      <Paged
        query={readings}
        name={t("Failed readings")}
        icon={<FileWarning aria-hidden />}
        emptyTitle={t("No failed readings")}
        emptyText={t("A document that can't be read for facts shows here, with the reason.")}
      >
        {(items: WorldDocumentOut[]) => (
          <ul className="flex flex-col gap-3">
            {items.map((document) => (
              <li
                key={document.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
              >
                <div className="flex min-w-0 flex-col gap-1">
                  <p className="font-medium text-foreground">
                    {documentName(document)}
                  </p>
                  <p className="text-muted-foreground">
                    {document.error ?? t("No reason was recorded.")} ·{" "}
                    {formatTimestamp(document.created_at)}
                  </p>
                </div>
                <ChangeJob
                  job={{
                    kind: "document",
                    id: document.id,
                    name: documentName(document),
                  }}
                  change="retry"
                  client={client}
                />
              </li>
            ))}
          </ul>
        )}
      </Paged>
    </div>
  );
}
