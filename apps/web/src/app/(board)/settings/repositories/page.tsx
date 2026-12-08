import { RepositoriesView } from "@/components/repositories/repositories-view";

/**
 * Repositories and board routes (#487) — the workspace's repository
 * connections, each board's routes to them, and a dry run that resolves a
 * tracker item to the repository it would go to.
 */
export default function RepositoriesPage() {
  return <RepositoriesView />;
}
