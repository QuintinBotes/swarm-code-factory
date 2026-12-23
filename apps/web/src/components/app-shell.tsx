"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Archive,
  Activity,
  AlertTriangle,
  Cable,
  Compass,
  Cpu,
  Database,
  Gauge,
  GitBranch,
  RotateCcw,
  Inbox,
  KanbanSquare,
  KeyRound,
  Layers,
  LayoutList,
  MessagesSquare,
  Library,
  LifeBuoy,
  Menu,
  Network,
  Rocket,
  Route,
  ScrollText,
  ShieldCheck,
  Store,
  TrendingUp,
  Trophy,
  Users,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useState, type ComponentType, type ReactNode } from "react";

import { SessionMenu } from "@/components/auth/session-gate";
import { useCommandPaletteOptional } from "@/components/command-palette";
import { InboxCountBadge } from "@/components/inbox/inbox-count-badge";
import { LanguageSelect } from "@/components/language";
import { ThemeToggle } from "@/components/theme-toggle";
import { Button } from "@/components/ui/button";
import { DevBanner } from "@/components/ui/dev-banner";
import { t } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface NavItem {
  label: string;
  href: string;
  icon: LucideIcon;
  /** A live count shown beside the label (the inbox badge). */
  badge?: ComponentType;
  /** The key that opens it, shown beside the label; the shell that sets it binds it. */
  shortcut?: string;
}

export interface NavSection {
  /** Section heading shown above its items. */
  label: string;
  items: NavItem[];
}

/**
 * Primary navigation, grouped into a few labelled sections so the ~18 routes
 * are scannable rather than a flat wall of links:
 * - Work  — the day-to-day execution surfaces
 * - Plan  — what's coming and how it's specified
 * - Insight — health, incidents, and the audit trail
 * - Admin — configuration, access, and distribution
 */
export const NAV_SECTIONS: NavSection[] = [
  {
    get label() { return t("Work"); },
    items: [
      { get label() { return t("Inbox"); }, href: "/inbox", icon: Inbox, badge: InboxCountBadge },
      { get label() { return t("List"); }, href: "/", icon: LayoutList },
      { get label() { return t("Board"); }, href: "/board", icon: KanbanSquare },
      { get label() { return t("Board depth"); }, href: "/depth", icon: Layers },
      { get label() { return t("Runs"); }, href: "/runs", icon: Activity },
      { get label() { return t("Approvals"); }, href: "/approvals", icon: ShieldCheck },
    ],
  },
  {
    get label() { return t("Plan"); },
    items: [
      { get label() { return t("Specs"); }, href: "/specs", icon: Route },
      { get label() { return t("Sprints"); }, href: "/sprints", icon: TrendingUp },
      { get label() { return t("Workflows"); }, href: "/workflow", icon: Workflow },
    ],
  },
  {
    get label() { return t("Insight"); },
    items: [
      { get label() { return t("Observability"); }, href: "/observability", icon: Gauge },
      { get label() { return t("Incidents"); }, href: "/incidents", icon: AlertTriangle },
      { get label() { return t("Leaderboard"); }, href: "/leaderboard", icon: Trophy },
      { get label() { return t("Audit"); }, href: "/audit", icon: ScrollText },
      { get label() { return t("Knowledge graph"); }, href: "/world", icon: Network },
      { get label() { return t("Chat"); }, href: "/chat", icon: MessagesSquare },
      { get label() { return t("Knowledge base"); }, href: "/knowledge", icon: Library },
    ],
  },
  {
    get label() { return t("Admin"); },
    items: [
      { get label() { return t("Deployments"); }, href: "/deployments", icon: Rocket },
      { get label() { return t("Marketplace"); }, href: "/marketplace", icon: Store },
      { get label() { return t("Models & Effort"); }, href: "/settings/models", icon: Cpu },
      { get label() { return t("Access"); }, href: "/settings/rbac", icon: Users },
      { get label() { return t("SSO"); }, href: "/settings/sso", icon: KeyRound },
      { get label() { return t("Integrations"); }, href: "/settings/integrations", icon: Cable },
      { get label() { return t("Repositories"); }, href: "/settings/repositories", icon: GitBranch },
      { get label() { return t("Databases"); }, href: "/settings/databases", icon: Database },
      { get label() { return t("Failed tasks"); }, href: "/settings/failed-tasks", icon: RotateCcw },
      { get label() { return t("Workspace data"); }, href: "/settings/workspace", icon: Archive },
    ],
  },
];

/** Standalone footer links (help / onboarding), kept out of the main sections. */
export const NAV_FOOTER: NavItem[] = [
  { get label() { return t("Help"); }, href: "/help", icon: LifeBuoy },
  { get label() { return t("Walkthrough"); }, href: "/walkthrough", icon: Compass },
];

/** Flat list of every navigable route (sections + footer), for convenience. */
export const BOARD_NAV: NavItem[] = [
  ...NAV_SECTIONS.flatMap((section) => section.items),
  ...NAV_FOOTER,
];

/** True when `href` is the active route (exact for "/", prefix otherwise). */
function isActiveHref(pathname: string | null, href: string): boolean {
  if (!pathname) {
    return false;
  }
  if (href === "/") {
    return pathname === "/";
  }
  return pathname === href || pathname.startsWith(`${href}/`);
}

function NavLink({
  item,
  active,
  onNavigate,
}: {
  item: NavItem;
  active: boolean;
  onNavigate?: () => void;
}) {
  const Icon = item.icon;
  const Badge = item.badge;
  return (
    <Link
      href={item.href}
      aria-current={active ? "page" : undefined}
      aria-keyshortcuts={item.shortcut}
      onClick={onNavigate}
      className={cn(
        "group relative flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-card",
        active
          ? "bg-accent text-accent-foreground"
          : "text-muted-foreground hover:bg-accent/60 hover:text-accent-foreground",
      )}
    >
      {/* Ember active indicator — the one place the brand accent marks "you are here". */}
      <span
        aria-hidden
        className={cn(
          "absolute left-0 top-1/2 h-5 w-0.5 -translate-y-1/2 rounded-full bg-primary transition-opacity",
          active ? "opacity-100" : "opacity-0",
        )}
      />
      <Icon aria-hidden className="h-4 w-4 shrink-0" />
      {item.label}
      {Badge ? <Badge /> : null}
      {item.shortcut ? (
        <kbd
          aria-hidden
          className="ml-auto rounded border border-border px-1 text-[11px] text-muted-foreground"
        >
          {item.shortcut}
        </kbd>
      ) : null}
    </Link>
  );
}

interface SidebarNav {
  sections: NavSection[];
  footer: NavItem[];
}

/** The sidebar body — reused by the desktop rail and the mobile drawer. */
function SidebarContent({
  sections,
  footer,
  onNavigate,
}: SidebarNav & { onNavigate?: () => void }) {
  const pathname = usePathname();
  return (
    <>
      <div className="flex h-14 items-center gap-2 px-5 font-display text-lg font-semibold tracking-tight">
        <span
          aria-hidden
          className="flex h-7 w-7 items-center justify-center rounded-md bg-primary font-mono text-[0.625rem] font-bold text-primary-foreground"
        >
          SCF
        </span>
        Swarm Code Factory
      </div>
      <nav aria-label={t("Primary")} className="flex min-h-0 flex-1 flex-col">
        <div className="flex flex-1 flex-col gap-5 overflow-y-auto px-3 py-3">
          {sections.map((section) => (
            <div key={section.label} className="flex flex-col gap-1">
              <h2 className="px-3 pb-1 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                {section.label}
              </h2>
              {section.items.map((item) => (
                <NavLink
                  key={item.href}
                  item={item}
                  active={isActiveHref(pathname, item.href)}
                  onNavigate={onNavigate}
                />
              ))}
            </div>
          ))}
        </div>
        <div className="flex flex-col gap-1 border-t border-border px-3 py-3">
          {footer.map((item) => (
            <NavLink
              key={item.href}
              item={item}
              active={isActiveHref(pathname, item.href)}
              onNavigate={onNavigate}
            />
          ))}
        </div>
      </nav>
    </>
  );
}

/** Discoverable command-palette trigger. Falls back to a static hint if the
 * palette provider isn't mounted (e.g. isolated tests). */
function CommandPaletteHint() {
  const palette = useCommandPaletteOptional();
  const content = (
    <>
      <span className="hidden sm:inline">{t("Search or jump to…")}</span>
      <span className="sm:hidden">{t("Search")}</span>
      <kbd
        aria-hidden
        className="rounded border border-border bg-muted px-1 font-mono text-[11px] text-muted-foreground"
      >
        ⌘K
      </kbd>
    </>
  );
  const className =
    "inline-flex items-center gap-2 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1";
  if (!palette) {
    return <span className={className}>{content}</span>;
  }
  return (
    <button
      type="button"
      onClick={() => palette.setOpen(true)}
      aria-keyshortcuts="Meta+K Control+K"
      className={className}
    >
      {content}
    </button>
  );
}

export interface AppShellProps extends Partial<SidebarNav> {
  children: ReactNode;
  /** Optional slot rendered on the right of the top bar (e.g. user menu). */
  actions?: ReactNode;
}

/**
 * The board chrome: a grouped sidebar (collapsing to a drawer on small
 * screens), a top bar with the discoverable command palette, and the main
 * content region. Includes a skip link and ARIA-labelled landmarks.
 */
export function AppShell({
  children,
  actions,
  sections = NAV_SECTIONS,
  footer = NAV_FOOTER,
}: AppShellProps): ReactNode {
  const [mobileOpen, setMobileOpen] = useState(false);

  // Close the mobile drawer on Escape.
  useEffect(() => {
    if (!mobileOpen) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setMobileOpen(false);
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [mobileOpen]);

  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <a
        href="#main-content"
        className="sr-only left-4 top-4 z-50 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground focus:not-sr-only focus:absolute focus:outline-none focus:ring-2 focus:ring-ring"
      >
        {t("Skip to content")}
      </a>

      <DevBanner />

      <div className="flex min-h-0 flex-1">
        {/* Desktop rail */}
        <aside className="hidden w-60 shrink-0 flex-col border-r border-border bg-card md:flex">
          <SidebarContent sections={sections} footer={footer} />
        </aside>

        {/* Mobile drawer */}
        {mobileOpen ? (
          <div className="fixed inset-0 z-40 md:hidden">
            <button
              type="button"
              aria-label={t("Close navigation")}
              onClick={() => setMobileOpen(false)}
              className="absolute inset-0 bg-background/70 backdrop-blur-sm"
            />
            <aside
              aria-label={t("Primary navigation")}
              className="absolute inset-y-0 left-0 flex w-64 max-w-[80%] flex-col border-r border-border bg-card shadow-xl"
            >
              <SidebarContent
                sections={sections}
                footer={footer}
                onNavigate={() => setMobileOpen(false)}
              />
            </aside>
          </div>
        ) : null}

        <div className="flex min-w-0 flex-1 flex-col">
          <header className="flex h-14 items-center justify-between gap-4 border-b border-border px-4 sm:px-6">
            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="md:hidden"
                aria-label={t("Open navigation")}
                aria-expanded={mobileOpen}
                onClick={() => setMobileOpen(true)}
              >
                <Menu aria-hidden className="h-5 w-5" />
              </Button>
              <span className="text-sm text-muted-foreground">{t("Workspace")}</span>
            </div>
            <div className="flex items-center gap-3">
              {actions}
              <CommandPaletteHint />
              <LanguageSelect />
              <ThemeToggle />
              <SessionMenu />
            </div>
          </header>

          <main id="main-content" role="main" className="min-w-0 flex-1 overflow-auto p-4 sm:p-6">
            {children}
          </main>
        </div>
      </div>
    </div>
  );
}
