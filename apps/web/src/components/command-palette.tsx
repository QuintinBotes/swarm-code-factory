"use client";

import {
  Archive,
  Activity,
  AlertTriangle,
  Cable,
  Compass,
  LifeBuoy,
  Cpu,
  Database,
  Gauge,
  GitBranch,
  RotateCcw,
  KanbanSquare,
  KeyRound,
  Layers,
  LayoutList,
  Plus,
  Rocket,
  Route,
  ScrollText,
  Search,
  ShieldCheck,
  Store,
  TrendingUp,
  Users,
  Workflow,
} from "lucide-react";
import { useRouter } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
  CommandShortcut,
} from "@/components/ui/command";
import { t } from "@/lib/i18n";

interface CommandPaletteContextValue {
  open: boolean;
  setOpen: (open: boolean) => void;
  toggle: () => void;
  /** Register a named set of commands (replaces any prior set with that id). */
  registerCommands: (id: string, commands: CommandAction[]) => void;
  unregisterCommands: (id: string) => void;
}

const CommandPaletteContext = createContext<CommandPaletteContextValue | null>(null);

/** Open/close the command palette, or (un)register dynamic commands. */
export function useCommandPalette(): CommandPaletteContextValue {
  const ctx = useContext(CommandPaletteContext);
  if (!ctx) {
    throw new Error("useCommandPalette must be used within <CommandPaletteProvider>");
  }
  return ctx;
}

/**
 * Non-throwing variant: returns the palette context or `null` when no provider
 * is mounted. Lets chrome (e.g. the top-bar hint) degrade gracefully in
 * isolated renders/tests instead of crashing.
 */
export function useCommandPaletteOptional(): CommandPaletteContextValue | null {
  return useContext(CommandPaletteContext);
}

/**
 * Register a set of page-scoped commands while the calling component is mounted
 * (e.g. the board view contributes "Create task" / "Search knowledge"). Pass a
 * **stable** `commands` reference (memoize it) to avoid re-registration loops.
 */
export function useRegisterCommands(id: string, commands: CommandAction[]): void {
  const { registerCommands, unregisterCommands } = useCommandPalette();
  useEffect(() => {
    registerCommands(id, commands);
    return () => unregisterCommands(id);
  }, [id, commands, registerCommands, unregisterCommands]);
}

export interface CommandAction {
  id: string;
  label: string;
  icon?: ReactNode;
  shortcut?: string;
  group: string;
  run: (router: ReturnType<typeof useRouter>) => void;
}

/**
 * Always-available navigation/create commands. Page-scoped behavioural commands
 * (create-task wired to the API, etc.) are contributed via
 * {@link useRegisterCommands}.
 */
export const DEFAULT_COMMANDS: CommandAction[] = [
  // Work
  {
    id: "go-list",
    get label() { return t("Go to List"); },
    get group() { return t("Work"); },
    icon: <LayoutList />,
    run: (router) => router.push("/"),
  },
  {
    id: "go-board",
    get label() { return t("Go to Board"); },
    get group() { return t("Work"); },
    icon: <KanbanSquare />,
    run: (router) => router.push("/board"),
  },
  {
    id: "go-depth",
    get label() { return t("Go to Board depth"); },
    get group() { return t("Work"); },
    icon: <Layers />,
    run: (router) => router.push("/depth"),
  },
  {
    id: "go-runs",
    get label() { return t("Go to Runs"); },
    get group() { return t("Work"); },
    icon: <Activity />,
    run: (router) => router.push("/runs"),
  },
  {
    id: "go-approvals",
    get label() { return t("Go to Approvals"); },
    get group() { return t("Work"); },
    icon: <ShieldCheck />,
    run: (router) => router.push("/approvals"),
  },
  // Plan
  {
    id: "go-specs",
    get label() { return t("Go to Specs"); },
    get group() { return t("Plan"); },
    icon: <Route />,
    run: (router) => router.push("/specs"),
  },
  {
    id: "go-sprints",
    get label() { return t("Go to Sprints"); },
    get group() { return t("Plan"); },
    icon: <TrendingUp />,
    run: (router) => router.push("/sprints"),
  },
  {
    id: "go-workflow",
    get label() { return t("Go to Workflows"); },
    get group() { return t("Plan"); },
    icon: <Workflow />,
    run: (router) => router.push("/workflow"),
  },
  // Insight
  {
    id: "go-observability",
    get label() { return t("Go to Observability"); },
    get group() { return t("Insight"); },
    icon: <Gauge />,
    run: (router) => router.push("/observability"),
  },
  {
    id: "go-incidents",
    get label() { return t("Go to Incidents"); },
    get group() { return t("Insight"); },
    icon: <AlertTriangle />,
    run: (router) => router.push("/incidents"),
  },
  {
    id: "go-audit",
    get label() { return t("Go to Audit log"); },
    get group() { return t("Insight"); },
    icon: <ScrollText />,
    run: (router) => router.push("/audit"),
  },
  // Admin
  {
    id: "go-deployments",
    get label() { return t("Go to Deployments"); },
    get group() { return t("Admin"); },
    icon: <Rocket />,
    run: (router) => router.push("/deployments"),
  },
  {
    id: "go-marketplace",
    get label() { return t("Go to Marketplace"); },
    get group() { return t("Admin"); },
    icon: <Store />,
    run: (router) => router.push("/marketplace"),
  },
  {
    id: "go-ao-settings",
    get label() { return t("Go to Models & Effort settings"); },
    get group() { return t("Admin"); },
    icon: <Cpu />,
    run: (router) => router.push("/settings/models"),
  },
  {
    id: "go-rbac",
    get label() { return t("Go to Access & roles"); },
    get group() { return t("Admin"); },
    icon: <Users />,
    run: (router) => router.push("/settings/rbac"),
  },
  {
    id: "go-sso",
    get label() { return t("Go to SSO settings"); },
    get group() { return t("Admin"); },
    icon: <KeyRound />,
    run: (router) => router.push("/settings/sso"),
  },
  {
    id: "go-integrations",
    get label() { return t("Go to Integrations"); },
    get group() { return t("Admin"); },
    icon: <Cable />,
    run: (router) => router.push("/settings/integrations"),
  },
  {
    id: "go-repositories",
    get label() { return t("Go to Repositories and routes"); },
    get group() { return t("Admin"); },
    icon: <GitBranch />,
    run: (router) => router.push("/settings/repositories"),
  },
  {
    id: "go-databases",
    get label() { return t("Go to Databases"); },
    get group() { return t("Admin"); },
    icon: <Database />,
    run: (router) => router.push("/settings/databases"),
  },
  {
    id: "go-failed-tasks",
    get label() { return t("Go to Failed tasks"); },
    get group() { return t("Admin"); },
    icon: <RotateCcw />,
    run: (router) => router.push("/settings/failed-tasks"),
  },
  {
    id: "go-workspace-data",
    get label() { return t("Go to Workspace data"); },
    get group() { return t("Admin"); },
    icon: <Archive />,
    run: (router) => router.push("/settings/workspace"),
  },
  // Help
  {
    id: "go-help",
    get label() { return t("Search the guides"); },
    get group() { return t("Help"); },
    icon: <LifeBuoy />,
    run: (router) => router.push("/help"),
  },
  {
    id: "go-walkthrough",
    get label() { return t("Open guided walkthrough"); },
    get group() { return t("Help"); },
    icon: <Compass />,
    run: (router) => router.push("/walkthrough"),
  },
];

export interface BuildBoardCommandsOptions {
  onCreateTask: () => void;
  onSearch?: () => void;
}

/** Board-scoped command set, parameterised by the page's callbacks. */
export function buildBoardCommands({
  onCreateTask,
  onSearch,
}: BuildBoardCommandsOptions): CommandAction[] {
  const commands: CommandAction[] = [
    {
      id: "create-task",
      label: t("Create task"),
      group: t("Create"),
      icon: <Plus />,
      shortcut: "C",
      run: () => onCreateTask(),
    },
  ];
  if (onSearch) {
    commands.push({
      id: "search-knowledge",
      label: t("Search knowledge"),
      group: t("Create"),
      icon: <Search />,
      shortcut: "/",
      run: () => onSearch(),
    });
  }
  return commands;
}

export interface CommandPaletteProviderProps {
  children: ReactNode;
  /** Base commands (defaults to navigation/create). */
  commands?: CommandAction[];
}

export function CommandPaletteProvider({
  children,
  commands = DEFAULT_COMMANDS,
}: CommandPaletteProviderProps) {
  const [open, setOpen] = useState(false);
  const [dynamic, setDynamic] = useState<Record<string, CommandAction[]>>({});
  const router = useRouter();

  const toggle = useCallback(() => setOpen((value) => !value), []);

  const registerCommands = useCallback((id: string, next: CommandAction[]) => {
    setDynamic((prev) => ({ ...prev, [id]: next }));
  }, []);

  const unregisterCommands = useCallback((id: string) => {
    setDynamic((prev) => {
      if (!(id in prev)) {
        return prev;
      }
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  // Cmd+K / Ctrl+K toggles the palette globally.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.metaKey || event.ctrlKey)) {
        event.preventDefault();
        toggle();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [toggle]);

  const value = useMemo(
    () => ({ open, setOpen, toggle, registerCommands, unregisterCommands }),
    [open, toggle, registerCommands, unregisterCommands],
  );

  // Page-contributed actions (e.g. "Create task") lead, then base navigation.
  const allCommands = useMemo(
    () => [...Object.values(dynamic).flat(), ...commands],
    [commands, dynamic],
  );

  const grouped = useMemo(() => {
    const groups = new Map<string, CommandAction[]>();
    for (const command of allCommands) {
      const list = groups.get(command.group) ?? [];
      list.push(command);
      groups.set(command.group, list);
    }
    return Array.from(groups.entries());
  }, [allCommands]);

  return (
    <CommandPaletteContext.Provider value={value}>
      {children}
      <CommandDialog open={open} onOpenChange={setOpen}>
        <CommandInput placeholder={t("Type a command or search…")} />
        <CommandList>
          <CommandEmpty>{t("No results found.")}</CommandEmpty>
          {grouped.map(([group, actions], index) => (
            <div key={group}>
              {index > 0 ? <CommandSeparator /> : null}
              <CommandGroup heading={group}>
                {actions.map((action) => (
                  <CommandItem
                    key={action.id}
                    value={action.label}
                    onSelect={() => {
                      setOpen(false);
                      action.run(router);
                    }}
                  >
                    {action.icon}
                    <span>{action.label}</span>
                    {action.shortcut ? (
                      <CommandShortcut>{action.shortcut}</CommandShortcut>
                    ) : null}
                  </CommandItem>
                ))}
              </CommandGroup>
            </div>
          ))}
        </CommandList>
      </CommandDialog>
    </CommandPaletteContext.Provider>
  );
}
