import { useMediaQuery } from "@/hooks/useMediaQuery";
import { useEffect, useRef, useState } from "react";
import { Book, Cpu, Languages, LayoutPanelLeft, MessageCircle, PanelLeft, Settings, Star, Wrench, type LucideIcon } from "lucide-react";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import {
  defaultPageFor,
  useTaskStore,
  type ModuleId,
  type Route,
} from "@/store/useTaskStore";
import { IconButton } from "./IconButton";
import styles from "./Rail.module.css";

interface PageChildSpec {
  page: Route["page"];
  label: string;
}

interface ChildGroupSpec {
  kind: "group";
  id: string;
  label: string;
  children: ReadonlyArray<PageChildSpec>;
}

type ChildSpec = PageChildSpec | ChildGroupSpec;

interface ModuleSpec {
  id: ModuleId;
  label: string;
  /** Null = leaf (no children, navigates to its default page on click). */
  children: ReadonlyArray<ChildSpec> | null;
}

const RAIL_EXPANDED_STORAGE_KEY = "transoria.rail.expanded";
const RAIL_COLLAPSED_STORAGE_KEY = "transoria.rail.collapsed";
const GITHUB_URL = "https://github.com/oodadoudou/Transoria";

const MODULE_ICONS: Record<ModuleId, LucideIcon> = {
  model: Cpu,
  translation: Languages,
  glossary: Book,
  comic: LayoutPanelLeft,
  assistant: MessageCircle,
  "general-tools": Wrench,
  "app-settings": Settings,
};

function buildTree(messages: ReturnType<typeof useMessages>): {
  modules: ReadonlyArray<ModuleSpec>;
  workspace: ReadonlyArray<ModuleSpec>;
} {
  const t = messages.pages.translation;
  const g = messages.pages.glossary;
  const gt = messages.pages.generalTools;

  return {
    modules: [
      {
        id: "model",
        label: messages.rail.model,
        children: null,
      },
      {
        id: "translation",
        label: messages.rail.translation,
        children: [
          { page: "run", label: t.run },
          { page: "glossary", label: t.glossary },
          { page: "proofreading", label: t.proofreading },
          { page: "presets", label: t.presets },
          { page: "prompt", label: t.prompt },
          { page: "settings", label: t.settings },
          {
            kind: "group",
            id: "rules",
            label: t.rulesGroup,
            children: [
              { page: "textPreserve", label: t.textPreserve },
              { page: "preReplacement", label: t.preReplacement },
              { page: "postReplacement", label: t.postReplacement },
            ],
          },
        ],
      },
      {
        id: "glossary",
        label: messages.rail.glossary,
        children: [
          { page: "run", label: g.run },
          { page: "review", label: g.review },
          { page: "presets", label: g.presets },
          { page: "prompt", label: g.prompt },
          { page: "settings", label: g.settings },
        ],
      },
      {
        id: "comic",
        label: messages.rail.comic,
        children: [
          { page: "main", label: messages.pages.comic.main },
          { page: "presets", label: messages.pages.comic.presets },
          { page: "prompt", label: messages.pages.comic.prompt },
          { page: "settings", label: messages.pages.comic.settings },
        ],
      },
      {
        id: "assistant",
        label: `${messages.rail.assistant} (beta)`,
        children: null,
      },
      {
        id: "general-tools",
        label: messages.rail.generalTools,
        children: [
          { page: "epubTools", label: gt.epubTools },
        ],
      },
    ],
    workspace: [
      {
        id: "app-settings",
        label: messages.rail.appSettings,
        children: null,
      },
    ],
  };
}

function loadExpandedModules(): ReadonlySet<ModuleId> {
  if (typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(RAIL_EXPANDED_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    const modules = parsed.filter(isModuleId);
    return new Set(modules);
  } catch {
    return new Set();
  }
}

function saveExpandedModules(expanded: ReadonlySet<ModuleId>): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(
      RAIL_EXPANDED_STORAGE_KEY,
      JSON.stringify([...expanded]),
    );
  } catch {
    // Manual sidebar state is optional.
  }
}

function isModuleId(value: unknown): value is ModuleId {
  return (
    value === "model" ||
    value === "translation" ||
    value === "glossary" ||
    value === "comic" ||
    value === "assistant" ||
    value === "general-tools" ||
    value === "app-settings"
  );
}

function isChildGroup(child: ChildSpec): child is ChildGroupSpec {
  return "kind" in child && child.kind === "group";
}

function loadCollapsed(): boolean {
  try {
    return window.localStorage.getItem(RAIL_COLLAPSED_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

export function useRailCollapsed(): [boolean, () => void] {
  const [collapsed, setCollapsed] = useState(loadCollapsed);
  const narrow = useMediaQuery("(max-width: 831px)");
  const [drawer, setDrawer] = useState(false);
  const route = useTaskStore((state) => state.route);
  useEffect(() => {
    if (!drawer) return;
    const dismiss = (event: Event) => {
      if (!(event.target instanceof Element && event.target.closest("[data-rail]"))) setDrawer(false);
    };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [drawer]);
  useEffect(() => setDrawer(false), [route, narrow]);
  useEscapeKey(() => setDrawer(false), narrow && drawer);
  if (narrow) return [!drawer, () => setDrawer((open) => !open)];

  const toggle = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      window.localStorage.setItem(RAIL_COLLAPSED_STORAGE_KEY, String(next));
    } catch {
      // Manual sidebar state is optional.
    }
  };
  return [collapsed, toggle];
}

interface RailProps {
  collapsed: boolean;
  onToggleCollapsed: () => void;
}

export function Rail({ collapsed, onToggleCollapsed }: RailProps) {
  const messages = useMessages();
  const route = useTaskStore((state) => state.route);
  const navigate = useTaskStore((state) => state.navigate);
  const tree = buildTree(messages);

  const [expanded, setExpanded] = useState<ReadonlySet<ModuleId>>(
    loadExpandedModules,
  );

  const toggle = (id: ModuleId) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      saveExpandedModules(next);
      return next;
    });
  };

  const activeModuleHasChildren = Boolean(
    [...tree.modules, ...tree.workspace].find((mod) => mod.id === route.module)
      ?.children,
  );

  useEffect(() => {
    if (!activeModuleHasChildren) return;
    setExpanded((prev) => {
      if (prev.has(route.module)) return prev;
      const next = new Set(prev);
      next.add(route.module);
      saveExpandedModules(next);
      return next;
    });
  }, [route.module, activeModuleHasChildren]);

  const railRef = useRef<HTMLElement>(null);
  const activeModuleOpen = expanded.has(route.module);
  useEffect(() => {
    const rail = railRef.current;
    if (!rail) return;
    const revealActive = () => {
      const item = rail.querySelector('[aria-current="page"]');
      if (!item) return;
      const railBox = rail.getBoundingClientRect();
      const itemBox = item.getBoundingClientRect();
      if (itemBox.top < railBox.top) {
        rail.scrollTop += itemBox.top - railBox.top;
      } else if (itemBox.bottom > railBox.bottom) {
        rail.scrollTop += itemBox.bottom - railBox.bottom;
      }
    };
    revealActive();
    // The rail shrinks once the top bar finishes hydrating.
    const observer = new ResizeObserver(revealActive);
    observer.observe(rail);
    return () => observer.disconnect();
  }, [route.module, route.page, activeModuleOpen, collapsed]);

  const isOpen = (id: ModuleId) => expanded.has(id);

  if (collapsed) {
    return (
      <CollapsedRail
        modules={[...tree.modules, ...tree.workspace]}
        route={route}
        onNavigate={navigate}
        onExpand={onToggleCollapsed}
      />
    );
  }

  return (
    <nav
      ref={railRef}
      data-rail
      className={styles.rail}
      aria-label={messages.rail.modulesAria}
    >
      <div className={`${styles.label} ${styles.labelTop}`}>
        {messages.rail.modules}
        <IconButton size="sm" label={messages.rail.collapse} onClick={onToggleCollapsed}>
          <PanelLeft size={16} />
        </IconButton>
      </div>
      {tree.modules.map((mod) => (
        <ModuleNode
          key={mod.id}
          spec={mod}
          route={route}
          open={isOpen(mod.id)}
          onToggle={() => toggle(mod.id)}
          onNavigate={navigate}
        />
      ))}

      <div className={styles.label}>{messages.rail.workspace}</div>
      {tree.workspace.map((mod) => (
        <ModuleNode
          key={mod.id}
          spec={mod}
          route={route}
          open={isOpen(mod.id)}
          onToggle={() => toggle(mod.id)}
          onNavigate={navigate}
        />
      ))}

      <div className={styles.footer}>
        <a
          className={styles.githubLink}
          href={GITHUB_URL}
          target="_blank"
          rel="noreferrer"
          aria-label={messages.rail.githubAria}
        >
          <span>{messages.rail.githubLink}</span>
          <span className={styles.githubStar}>★</span>
          <span className={styles.githubFace}>{messages.rail.githubFace}</span>
        </a>
        <div className={styles.watermark} aria-hidden>
          <span className={styles.watermarkApp}>Transoria</span>
          <span className={styles.watermarkSep}>·</span>
          <span className={styles.watermarkAuthor}>Dadoudouoo</span>
        </div>
      </div>
    </nav>
  );
}

interface CollapsedRailProps {
  modules: ReadonlyArray<ModuleSpec>;
  route: Route;
  onNavigate: (route: Route) => void;
  onExpand: () => void;
}

function CollapsedRail({ modules, route, onNavigate, onExpand }: CollapsedRailProps) {
  const messages = useMessages();
  const [flyout, setFlyout] = useState<{ id: ModuleId; top: number; left: number } | null>(null);
  const railRef = useRef<HTMLElement>(null);
  useEscapeKey(() => setFlyout(null), flyout !== null);

  useEffect(() => {
    if (!flyout) return;
    const close = (event: PointerEvent) => {
      if (!railRef.current?.contains(event.target as Node)) setFlyout(null);
    };
    document.addEventListener("pointerdown", close);
    return () => document.removeEventListener("pointerdown", close);
  }, [flyout]);

  const open = (id: ModuleId, button: HTMLElement) => {
    const box = button.getBoundingClientRect();
    setFlyout({ id, top: box.top, left: box.right });
  };
  const go = (target: Route) => {
    setFlyout(null);
    onNavigate(target);
  };

  return (
    <nav ref={railRef} className={`${styles.rail} ${styles.mini}`} aria-label={messages.rail.modulesAria}>
      <IconButton label={messages.rail.expand} onClick={onExpand}>
        <PanelLeft size={16} />
      </IconButton>
      {modules.map((mod) => {
        const Icon = MODULE_ICONS[mod.id];
        const active = route.module === mod.id;
        const children = mod.children;
        return (
          <div
            key={mod.id}
            className={styles.miniItem}
            onMouseLeave={() => setFlyout(null)}
            onBlur={(event) => {
              if (!event.currentTarget.contains(event.relatedTarget)) setFlyout(null);
            }}
          >
            <button
              type="button"
              className={`${styles.miniButton} ${active ? styles.active : ""}`.trim()}
              aria-label={mod.label}
              aria-current={active ? "page" : undefined}
              aria-haspopup={children ? "menu" : undefined}
              aria-expanded={children ? flyout?.id === mod.id : undefined}
              title={children ? undefined : mod.label}
              onMouseEnter={(event) => children && open(mod.id, event.currentTarget)}
              onClick={(event) => (children ? open(mod.id, event.currentTarget) : go(defaultPageFor(mod.id)))}
            >
              <Icon size={18} aria-hidden />
            </button>
            {children && flyout?.id === mod.id ? (
              <div className={styles.flyout} style={{ top: flyout.top, left: flyout.left }}>
                <div className={styles.flyoutPanel} style={{ maxHeight: `calc(100vh - ${flyout.top + 8}px)` }}>
                  <div className={styles.flyoutTitle}>{mod.label}</div>
                  {children.map((child) =>
                    isChildGroup(child) ? (
                      <div key={child.id} className={styles.flyoutGroup}>
                        {child.children.map((page) => (
                          <ChildButton key={page.page} child={page} moduleId={mod.id} route={route} onNavigate={go} />
                        ))}
                      </div>
                    ) : (
                      <ChildButton key={child.page} child={child} moduleId={mod.id} route={route} onNavigate={go} />
                    ),
                  )}
                </div>
              </div>
            ) : null}
          </div>
        );
      })}
      <a
        className={styles.miniStar}
        href={GITHUB_URL}
        target="_blank"
        rel="noreferrer"
        aria-label={messages.rail.githubAria}
        title={messages.rail.githubAria}
      >
        <Star size={18} fill="currentColor" aria-hidden />
      </a>
    </nav>
  );
}

interface ModuleNodeProps {
  spec: ModuleSpec;
  route: Route;
  open: boolean;
  onToggle: () => void;
  onNavigate: (route: Route) => void;
}

function ModuleNode({
  spec,
  route,
  open,
  onToggle,
  onNavigate,
}: ModuleNodeProps) {
  if (spec.children === null) {
    // Leaf — navigate directly. No expand affordance.
    const active = route.module === spec.id;
    return (
      <button
        type="button"
        className={`${styles.row} ${styles.leaf} ${active ? styles.active : ""}`.trim()}
        aria-current={active ? "page" : undefined}
        onClick={() => onNavigate(defaultPageFor(spec.id))}
      >
        <span className={styles.label2}>{spec.label}</span>
      </button>
    );
  }

  return (
    <div className={styles.group}>
      <button
        type="button"
        className={`${styles.row} ${styles.parent} ${!open && route.module === spec.id ? styles.parentCurrent : ""}`.trim()}
        onClick={onToggle}
        aria-expanded={open}
      >
        <Chevron open={open} />
        <span className={styles.label2}>{spec.label}</span>
      </button>
      {open ? (
        <div className={styles.children}>
          {spec.children.map((child) => {
            if (isChildGroup(child)) {
              return (
                <ChildGroup
                  key={child.id}
                  group={child}
                  moduleId={spec.id}
                  route={route}
                  onNavigate={onNavigate}
                />
              );
            }
            return (
              <ChildButton
                key={child.page}
                child={child}
                moduleId={spec.id}
                route={route}
                onNavigate={onNavigate}
              />
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

interface ChildButtonProps {
  child: PageChildSpec;
  moduleId: ModuleId;
  route: Route;
  onNavigate: (route: Route) => void;
  nested?: boolean;
}

function ChildButton({
  child,
  moduleId,
  route,
  onNavigate,
  nested = false,
}: ChildButtonProps) {
  const active =
    route.module === moduleId &&
    (route.page === child.page ||
      (moduleId === "general-tools" && child.page === "epubTools"));
  return (
    <button
      type="button"
      className={`${styles.row} ${styles.child} ${nested ? styles.nestedChild : ""} ${active ? styles.active : ""}`.trim()}
      aria-current={active ? "page" : undefined}
      onClick={() =>
        onNavigate({
          module: moduleId,
          page: child.page,
        } as Route)
      }
    >
      <span className={styles.label2}>{child.label}</span>
    </button>
  );
}

interface ChildGroupProps {
  group: ChildGroupSpec;
  moduleId: ModuleId;
  route: Route;
  onNavigate: (route: Route) => void;
}

function ChildGroup({ group, moduleId, route, onNavigate }: ChildGroupProps) {
  const active = route.module === moduleId && group.children.some(
    (child) => child.page === route.page,
  );
  const [open, setOpen] = useState(active);

  useEffect(() => {
    if (active) {
      setOpen(true);
    }
  }, [active, route.page]);

  return (
    <div className={styles.subgroup}>
      <button
        type="button"
        className={`${styles.row} ${styles.child} ${styles.subgroupToggle}`}
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <Chevron open={open} />
        <span className={styles.label2}>{group.label}</span>
      </button>
      {open ? (
        <div className={styles.subgroupChildren}>
          {group.children.map((child) => (
            <ChildButton
              key={child.page}
              child={child}
              moduleId={moduleId}
              route={route}
              onNavigate={onNavigate}
              nested
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}

function Chevron({ open }: { open: boolean }) {
  return (
    <svg
      width="10"
      height="10"
      viewBox="0 0 10 10"
      className={`${styles.chevron} ${open ? styles.chevronOpen : ""}`.trim()}
      aria-hidden
    >
      <path
        d="M3 2l4 3-4 3"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
