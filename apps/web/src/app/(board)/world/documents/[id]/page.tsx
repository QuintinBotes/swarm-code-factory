import { DocumentView } from "@/components/world/document-view";

/** `/world/documents/{id}`: one version of a document read for facts. */
export default async function WorldDocumentPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <DocumentView id={id} />;
}
