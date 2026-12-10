import Link from "next/link";
import { notFound } from "next/navigation";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";

/** The destinations without a screen yet (#621, #622), and where their work is today. */
const TODAY: Record<string, { title: string; href: string }> = {
  factory: { title: "Factory", href: "/runs" },
  requests: { title: "Requests", href: "/specs" },
  shipped: { title: "Shipped", href: "/observability" },
  controls: { title: "Controls", href: "/settings/repositories" },
};

export default async function V2DestinationPage({
  params,
}: {
  params: Promise<{ destination: string }>;
}) {
  const { destination } = await params;
  const today = Object.hasOwn(TODAY, destination) ? TODAY[destination] : notFound();
  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-xl font-semibold">{today.title}</h1>
      <EmptyState
        title="This screen is not built yet"
        action={
          <Button asChild size="sm" variant="outline">
            <Link href={today.href}>Open it in the current app</Link>
          </Button>
        }
      />
    </div>
  );
}
