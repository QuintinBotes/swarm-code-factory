"use client";

import {
  ArrowLeft,
  Factory,
  Inbox,
  MessageSquarePlus,
  PackageCheck,
  SlidersHorizontal,
} from "lucide-react";
import { useRouter } from "next/navigation";
import type { ReactNode } from "react";

import { AppShell, type NavItem } from "@/components/app-shell";
import { useRegisterCommands, type CommandAction } from "@/components/command-palette";
import { InboxCountBadge } from "@/components/inbox/inbox-count-badge";

import { FactoryStatus } from "./factory-status";
import { useHotkeys } from "./use-hotkeys";

function NeedsYouBadge() {
  return <InboxCountBadge className="bg-needs-you text-needs-you-foreground" />;
}

/** The five destinations, on keys 1 to 5. */
const V2_NAV: NavItem[] = [
  { label: "Inbox", href: "/v2/inbox", icon: Inbox, shortcut: "1", badge: NeedsYouBadge },
  { label: "Factory", href: "/v2/factory", icon: Factory, shortcut: "2" },
  { label: "Requests", href: "/v2/requests", icon: MessageSquarePlus, shortcut: "3" },
  { label: "Shipped", href: "/v2/shipped", icon: PackageCheck, shortcut: "4" },
  { label: "Controls", href: "/v2/controls", icon: SlidersHorizontal, shortcut: "5" },
];

const SECTIONS = [{ label: "Destinations", items: V2_NAV }];
const FOOTER: NavItem[] = [{ label: "Current app", href: "/", icon: ArrowLeft }];

const COMMANDS: CommandAction[] = V2_NAV.map(({ label, href, icon: Icon, shortcut }) => ({
  id: `v2-${label}`,
  label: `Open ${label}`,
  group: "Destinations",
  icon: <Icon />,
  shortcut,
  run: (router) => router.push(href),
}));

/** The /v2 chrome (#620): the app's shell with five destinations and the factory's status. */
export function V2Shell({ children }: { children: ReactNode }) {
  const router = useRouter();
  useRegisterCommands("v2", COMMANDS);
  useHotkeys((event) => {
    const item = V2_NAV.find(({ shortcut }) => shortcut === event.key);
    if (item) router.push(item.href);
  });
  return (
    <div data-shell="v2">
      <AppShell sections={SECTIONS} footer={FOOTER} actions={<FactoryStatus />}>
        {children}
      </AppShell>
    </div>
  );
}
