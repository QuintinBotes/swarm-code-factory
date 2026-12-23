"use client";

/**
 * Import a vocabulary, from a pack or a file: choose it, see what it would add
 * and where it differs, then apply it. An import can be taken out again while
 * nothing uses what it added.
 */

import { useMutation } from "@tanstack/react-query";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTrigger } from "@/components/ui/dialog";
import { ErrorState } from "@/components/ui/error-state";
import type { ScfApiClient } from "@/lib/api/client";
import type {
  WorldClassOut,
  WorldRelationOut,
  WorldVocabularyDifferentOut,
  WorldVocabularyPreviewOut,
  WorldVocabularySource,
} from "@/lib/api/types";
import {
  useWorldEdit,
  useWorldVocabularyImports,
  useWorldVocabularyPacks,
} from "@/lib/api/world";

import { t } from "@/lib/i18n";



import { EditDialog, EntryForm, SelectField } from "./world-form";
import { errorDetail, formatUnknown } from "./world-format";

const HEADING = "vocabulary-imports";
/** The choice of a file of one's own, next to the packs. */
const OWN_FILE = "";
const MAX_FILE_BYTES = 5_000_000;

const FORMATS = {
  ttl: "turtle",
  rdf: "xml",
  owl: "xml",
  xml: "xml",
  jsonld: "json-ld",
  json: "json-ld",
} as const;

/** What a person reads for each field of a kind or a relation. */
const FIELDS: Partial<
  Record<keyof WorldClassOut | keyof WorldRelationOut, string>
> = {
  get label() { return t("name"); },
  get parent_keys() { return t("a kind of"); },
  get disjoint_with() { return t("never also"); },
  get kind() { return t("it is"); },
  get domain_class() { return t("from||where a relation starts"); },
  get range_class() { return t("to||where a relation ends"); },
  get functional() { return t("one value at a time"); },
  get inverse_functional() { return t("one thing at a time per value"); },
  get transitive() { return t("carries on"); },
  get symmetric() { return t("works both ways"); },
  get asymmetric() { return t("never both ways"); },
  get irreflexive() { return t("never to itself"); },
  get inverse_of() { return t("the inverse of"); },
  get sub_property_of() { return t("implies"); },
  iri: "IRI",
};

type Preview = {
  source: WorldVocabularySource;
  found: WorldVocabularyPreviewOut;
};

export function VocabularyImports({
  client,
  canEdit,
}: {
  client: ScfApiClient;
  canEdit: boolean;
}) {
  const imports = useWorldVocabularyImports(client);
  const items = imports.data?.items ?? [];
  return (
    <section aria-labelledby={HEADING} className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-3">
        <h2
          id={HEADING}
          tabIndex={-1}
          className="text-sm font-semibold text-foreground focus:outline-none"
        >
          {t("Imports")}
        </h2>
        {canEdit && imports.data ? (
          <ImportDialog client={client} files={imports.data.files} />
        ) : null}
      </div>
      {imports.isError ? (
        <ErrorState
          title={t("Imports didn't load")}
          description={errorDetail(imports.error)}
          onRetry={() => void imports.refetch()}
        />
      ) : null}
      {imports.data && items.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {t("No vocabulary was imported.")}
        </p>
      ) : null}
      {items.length > 0 ? (
        <ul className="flex flex-col gap-2">
          {items.map((item) => (
            <li
              key={item.id}
              className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-4 py-3 text-sm"
            >
              <div className="min-w-0 break-words">
                <p className="font-medium text-foreground">{item.name}</p>
                <p className="text-muted-foreground">
                  {[
                    `${item.entries} ${item.entries === 1 ? "entry" : "entries"}`,
                    t("imported {created_at}", { created_at: item.created_at.slice(0, 10) }),
                    ...origin(item),
                  ].join(" · ")}
                </p>
              </div>
              {canEdit ? (
                <EditDialog
                  button={t("Take out")}
                  ariaLabel={t("Take out {name}", { name: item.name })}
                  client={client}
                  focusAfter={HEADING}
                >
                  {({ onSubmit, ...form }) => (
                    <EntryForm
                      {...form}
                      title={t("Take out {name}", { name: item.name })}
                      description={t("This removes the kinds and relations it added. If any of them is used, nothing is removed.")}
                      submitLabel={t("Take out")}
                      onSubmit={() =>
                        onSubmit((api) => api.takeOutWorldVocabulary(item.id))
                      }
                    >
                      {null}
                    </EntryForm>
                  )}
                </EditDialog>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}

function origin(from: { source: string | null; licence: string | null }) {
  return [
    from.source ? t("source: {source}", { source: from.source }) : t("no source named"),
    from.licence ? t("licence: {licence}", { licence: from.licence }) : t("no licence named"),
  ];
}

function ImportDialog({
  client,
  files,
}: {
  client: ScfApiClient;
  files: boolean;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button type="button" size="sm">
          {t("Import")}
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <ImportSteps
          client={client}
          files={files}
          onDone={() => setOpen(false)}
        />
      </DialogContent>
    </Dialog>
  );
}

function ImportSteps({
  client,
  files,
  onDone,
}: {
  client: ScfApiClient;
  files: boolean;
  onDone: () => void;
}) {
  const packs = useWorldVocabularyPacks(client);
  const [chosen, setChosen] = useState<string | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const preview = useMutation<Preview, Error, WorldVocabularySource | File>({
    mutationFn: async (from) => {
      const source = from instanceof File ? await readFile(from) : from;
      return { source, found: await client.previewWorldVocabulary(source) };
    },
  });

  if (preview.data) {
    return (
      <PreviewStep
        client={client}
        preview={preview.data}
        onBack={preview.reset}
        onDone={onDone}
      />
    );
  }
  const items = packs.data?.items ?? [];
  const key = chosen ?? items[0]?.key ?? OWN_FILE;
  const pack = items.find((item) => item.key === key);
  const from = pack ? { pack: pack.key } : files ? file : null;
  const failed = preview.error ?? packs.error;
  return (
    <EntryForm
      title={t("Import a vocabulary")}
      description={t("You see what it would change before anything changes.")}
      submitLabel={t("Preview")}
      error={failed ? errorDetail(failed) : null}
      isPending={preview.isPending || from === null}
      onSubmit={() => {
        if (from) {
          preview.mutate(from);
        }
      }}
    >
      <SelectField
        label={t("Vocabulary")}
        value={key}
        options={[
          ...items.map((item): [string, string] => [item.key, item.name]),
          ...(files
            ? [[OWN_FILE, t("A file of your own")] as [string, string]]
            : []),
        ]}
        onChange={setChosen}
      />
      {pack ? (
        <p className="text-sm text-muted-foreground">
          {t(
            "{count} kinds ({kinds}) and {count2} relations · {pack}",
            {
              count: pack.kinds.length,
              kinds: pack.kinds.join(", "),
              count2: pack.relations.length,
              pack: origin(pack).join(" · "),
            },
          )}
        </p>
      ) : files ? (
        <label className="flex flex-col gap-1 text-sm font-medium text-foreground">
          {t("File (Turtle, RDF/XML or JSON-LD, at most 5 MB)")}
          <input
            type="file"
            accept={Object.keys(FORMATS)
              .map((ending) => `.${ending}`)
              .join(",")}
            onChange={(event) => setFile(event.target.files?.[0] ?? null)}
          />
        </label>
      ) : null}
    </EntryForm>
  );
}

async function readFile(file: File): Promise<WorldVocabularySource> {
  const ending = file.name.split(".").pop()?.toLowerCase() ?? "";
  if (!(ending in FORMATS)) {
    throw new Error("Choose a .ttl, .rdf, .owl, .xml, .jsonld or .json file.");
  }
  if (file.size > MAX_FILE_BYTES) {
    throw new Error("The file is larger than 5 MB.");
  }
  return {
    file: {
      name: file.name,
      format: FORMATS[ending as keyof typeof FORMATS],
      content: await file.text(),
    },
  };
}

function PreviewStep({
  client,
  preview: { source, found },
  onBack,
  onDone,
}: {
  client: ScfApiClient;
  preview: Preview;
  onBack: () => void;
  onDone: () => void;
}) {
  const edit = useWorldEdit(client);
  const [theirs, setTheirs] = useState<ReadonlySet<string>>(new Set());
  const summary = useRef<HTMLParagraphElement>(null);
  useEffect(() => summary.current?.focus(), []);

  const nothing = found.new.length === 0 && found.different.length === 0;
  return (
    <EntryForm
      title={t("Import {name}", { name: found.name })}
      description={origin(found).join(" · ")}
      submitLabel={t("Apply")}
      error={edit.isError ? errorDetail(edit.error) : null}
      isPending={edit.isPending || nothing}
      onSubmit={() =>
        edit.mutate(
          (api) =>
            api.importWorldVocabulary({
              ...source,
              version: found.version,
              use_theirs: found.different
                .filter((item) => theirs.has(entryId(item)))
                .map(({ entry, theirs: { key } }) => ({ entry, key })),
            }),
          { onSuccess: onDone },
        )
      }
    >
      <p
        ref={summary}
        tabIndex={-1}
        className="text-sm text-foreground focus:outline-none"
      >
        {found.already_imported
          ? nothing
            ? t("This was imported already.")
            : t("This was imported before. What is missing or different now is listed below.")
          : nothing
            ? t("There is nothing to import.")
            : t("Nothing has changed yet.")}
      </p>
      <PreviewList title={t("New ({count})", { count: found.new.length })}>
        {found.new.map((item) => (
          <li key={entryId(item)}>
            {item.theirs.label}{" "}
            <span className="text-muted-foreground">({sort(item)})</span>
          </li>
        ))}
      </PreviewList>
      <PreviewList title={t("Different ({count})", { count: found.different.length })}>
        {found.different.map((item) => {
          const id = entryId(item);
          return (
            <li key={id} className="flex flex-col gap-1">
              <ul className="text-muted-foreground">
                {differences(item).map(([name, mine, other]) => (
                  <li key={name}>
                    {name}: {mine || t("nothing")} → {other || t("nothing")}
                  </li>
                ))}
              </ul>
              <SelectField
                label={`${item.mine.label} (${sort(item)})`}
                value={theirs.has(id) ? "theirs" : "mine"}
                options={[
                  ["mine", t("Keep mine")],
                  ["theirs", t("Use theirs")],
                ]}
                onChange={(choice) => {
                  const next = new Set(theirs);
                  if (choice === "theirs") {
                    next.add(id);
                  } else {
                    next.delete(id);
                  }
                  setTheirs(next);
                }}
              />
            </li>
          );
        })}
      </PreviewList>
      <PreviewList title={t("Can't be used ({count})", { count: found.unused.length })}>
        {found.unused.map((item) => (
          <li key={item.what}>
            {item.what}: {item.count}
          </li>
        ))}
      </PreviewList>
      <PreviewList
        title={t("Other files it builds on, not fetched ({count})", { count: found.imports.length })}
      >
        {found.imports.map((address) => (
          <li key={address}>{address}</li>
        ))}
      </PreviewList>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="self-start"
        onClick={onBack}
      >
        {t("Choose another, or preview again")}
      </Button>
    </EntryForm>
  );
}

function PreviewList({
  title,
  children,
}: {
  title: string;
  children: ReactNode[];
}) {
  return children.length === 0 ? null : (
    <section aria-label={title} className="text-sm text-foreground">
      <h3 className="mb-1 font-medium">{title}</h3>
      <ul className="flex max-h-60 flex-col gap-1 overflow-y-auto break-words">
        {children}
      </ul>
    </section>
  );
}

function entryId({
  entry,
  theirs,
}: {
  entry: string;
  theirs: { key: string };
}) {
  return `${entry}:${theirs.key}`;
}

function sort({ entry }: { entry: "class" | "relation" }) {
  return entry === "class" ? t("kind") : t("relation");
}

function differences({
  mine,
  theirs,
}: WorldVocabularyDifferentOut): [string, string, string][] {
  const text = (value: unknown) =>
    Array.isArray(value)
      ? value.join(", ")
      : typeof value === "boolean"
        ? value
          ? t("yes")
          : t("no")
        : formatUnknown(value);
  const before = mine as unknown as Record<string, unknown>;
  const after = theirs as unknown as Record<string, unknown>;
  return Object.entries(FIELDS)
    .map(([field, name]): [string, string, string] => [
      name,
      text(before[field]),
      text(after[field]),
    ])
    .filter(([, old, other]) => old !== other);
}
