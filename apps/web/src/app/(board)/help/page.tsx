import { HelpView } from "@/components/walkthrough/help-view";

/** Search and read SCF's own guides; `?page=` opens one. */
export default async function HelpPage({
  searchParams,
}: {
  searchParams: Promise<{ page?: string | string[] }>;
}) {
  const { page } = await searchParams;
  const guide = typeof page === "string" ? page : undefined;
  return <HelpView key={guide} page={guide} />;
}
