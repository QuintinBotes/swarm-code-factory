"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { t } from "@/lib/i18n";

/** A destructive action asks once more before it runs. */
export function ConfirmButton({
  label,
  name,
  pending,
  onConfirm,
}: {
  label: string;
  name: string;
  pending: boolean;
  onConfirm: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (!confirming) {
    return (
      <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(true)}>
        {label} <span className="sr-only">{name}</span>
      </Button>
    );
  }
  return (
    <span className="inline-flex gap-1">
      <Button type="button" variant="destructive" size="sm" disabled={pending} onClick={onConfirm}>
        {t("Confirm {label}", { label: label.toLowerCase() })} <span className="sr-only">{name}</span>
      </Button>
      <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(false)}>
        {t("Cancel")}
      </Button>
    </span>
  );
}
