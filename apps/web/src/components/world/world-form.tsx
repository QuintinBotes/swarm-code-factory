"use client";

/** The forms that change the world model, and the dialog they open in. */

import { useState, type FormEvent, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import type { ScfApiClient } from "@/lib/api/client";
import { useWorldEdit, type WorldEdit } from "@/lib/api/world";

import { errorDetail } from "./world-format";

export const FIELD =
  "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export interface FormProps {
  error: string | null;
  isPending: boolean;
  onSubmit: (change: WorldEdit) => void;
}

/** A button, and the form it opens. The form closes once its change is made. */
export function EditDialog({
  button,
  ariaLabel,
  client,
  focusAfter,
  children,
}: {
  button: string;
  ariaLabel?: string;
  client: ScfApiClient;
  /** The id of what takes the focus after a change that takes the button away. */
  focusAfter?: string;
  children: (form: FormProps) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const edit = useWorldEdit(client);
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        edit.reset();
        setOpen(next);
      }}
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={ariaLabel}
        >
          {button}
        </Button>
      </DialogTrigger>
      <DialogContent
        className="max-h-[90vh] overflow-y-auto"
        onCloseAutoFocus={(event) => {
          if (focusAfter && edit.isSuccess) {
            event.preventDefault();
            document.getElementById(focusAfter)?.focus();
          }
        }}
      >
        {children({
          error: edit.isError ? errorDetail(edit.error) : null,
          isPending: edit.isPending,
          onSubmit: (change) =>
            edit.mutate(change, { onSuccess: () => setOpen(false) }),
        })}
      </DialogContent>
    </Dialog>
  );
}

export function EntryForm({
  title,
  description,
  submitLabel,
  error,
  isPending,
  onSubmit,
  children,
}: {
  title: string;
  description: string;
  submitLabel: string;
  error: string | null;
  isPending: boolean;
  onSubmit: () => void;
  children: ReactNode;
}) {
  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(event: FormEvent) => {
        event.preventDefault();
        onSubmit();
      }}
    >
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription>{description}</DialogDescription>
      </DialogHeader>
      {children}
      {error ? (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      ) : null}
      <Button type="submit" disabled={isPending} className="self-start">
        {submitLabel}
      </Button>
    </form>
  );
}

export function TextField({
  label,
  value,
  onChange,
  ...input
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  required?: boolean;
  maxLength?: number;
  pattern?: string;
  title?: string;
  type?: "text" | "password" | "number" | "datetime-local";
  min?: number;
  max?: number;
  autoComplete?: string;
}) {
  return (
    <label className="flex flex-col gap-1 text-sm font-medium text-foreground">
      {label}
      <input
        type="text"
        {...input}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className={FIELD}
      />
    </label>
  );
}

export function SelectField({
  label,
  value,
  options,
  onChange,
  required,
}: {
  label: string;
  value: string | null;
  options: [value: string, label: string][];
  onChange: (value: string) => void;
  required?: boolean;
}) {
  const chosen = value ?? "";
  return (
    <label className="flex flex-col gap-1 text-sm font-medium text-foreground">
      {label}
      <select
        required={required}
        value={chosen}
        onChange={(event) => onChange(event.target.value)}
        className={FIELD}
      >
        {options.map(([key, name]) => (
          <option key={key} value={key}>
            {name}
          </option>
        ))}
        {/* An entry can name one that is gone: show it, so it can be changed. */}
        {options.every(([key]) => key !== chosen) ? (
          <option value={chosen}>{chosen}</option>
        ) : null}
      </select>
    </label>
  );
}

export function CheckField({
  label,
  checked,
  onChange,
}: {
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="flex items-center gap-2 text-sm text-foreground">
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
      />
      {label}
    </label>
  );
}
