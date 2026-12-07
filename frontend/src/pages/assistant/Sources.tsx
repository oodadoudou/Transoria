import { useEffect, useMemo, useRef, useState } from "react";
import {
  assistantBridge,
  dialogsBridge,
  proofreadingBridge,
  type AmbiguousWork,
  type AssistantSource,
  type AssistantSourceRole,
  type TaskHeader,
} from "@/bridge";
import { ChevronDownIcon, CloseIcon, PlusIcon } from "@/components/Icon";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { useMessages } from "@/locales";
import { errorText } from "./useAssistantSession";
import styles from "./AssistantPage.module.css";

interface SourcesProps {
  sources: AssistantSource[];
  ambiguousWorks: AmbiguousWork[];
  disabled: boolean;
  onChange: (sources: AssistantSource[]) => void;
  onRelocate?: (sourceId: string, path: string) => void;
  onError: (message: string) => void;
}

const BOOK_ROLES: AssistantSourceRole[] = ["target", "bilingual_ref", "source_ref", "reference"];

function sameSource(a: AssistantSource, b: AssistantSource): boolean {
  if (a.content_hash && b.content_hash && a.kind === b.kind && a.content_hash === b.content_hash) return true;
  return a.kind === b.kind && a.path === b.path && a.task_id === b.task_id;
}

interface WorkGroup {
  key: string;
  work: string;
  targets: AssistantSource[];
  items: AssistantSource[];
  ambiguous: boolean;
}

function groupByWork(sources: AssistantSource[], ambiguousWorks: AmbiguousWork[]): WorkGroup[] {
  const ambiguousKeys = new Set(ambiguousWorks.map((item) => item.work.toLowerCase()));
  const map = new Map<string, WorkGroup>();
  for (const item of sources) {
    const work = item.work || item.label;
    const key = work.toLowerCase();
    let group = map.get(key);
    if (!group) {
      group = { key, work, targets: [], items: [], ambiguous: ambiguousKeys.has(key) };
      map.set(key, group);
    }
    group.items.push(item);
    if (item.role === "target") group.targets.push(item);
  }
  return [...map.values()];
}

export function Sources({ sources, ambiguousWorks, disabled, onChange, onRelocate, onError }: SourcesProps) {
  const m = useMessages().assistant;
  const [menu, setMenu] = useState(false);
  const [openWork, setOpenWork] = useState<string | null>(null);
  const [tasks, setTasks] = useState<TaskHeader[] | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const workBarRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menu && !openWork) return;
    const close = (event: MouseEvent) => {
      const target = event.target as Node;
      if (menu && !menuRef.current?.contains(target)) setMenu(false);
      if (openWork && !workBarRef.current?.contains(target)) setOpenWork(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setMenu(false);
        setOpenWork(null);
      }
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [menu, openWork]);

  const groups = useMemo(() => groupByWork(sources, ambiguousWorks), [sources, ambiguousWorks]);

  const add = async (request: Parameters<typeof assistantBridge.resolveSources>[0]) => {
    try {
      const result = await assistantBridge.resolveSources(request);
      if (result.errors.length > 0) onError(result.errors.join("\n"));
      const fresh = result.sources.filter((item) => !sources.some((known) => sameSource(known, item)));
      if (fresh.length > 0) onChange([...sources, ...fresh]);
    } catch (err) {
      onError(errorText(err));
    }
  };

  const pickFiles = async () => {
    setMenu(false);
    try {
      const result = await dialogsBridge.chooseAssistantFiles();
      if (result.paths.length > 0) await add({ paths: result.paths });
    } catch (err) {
      onError(errorText(err));
    }
  };

  const pickFolders = async () => {
    setMenu(false);
    try {
      const result = await dialogsBridge.chooseAssistantFolders();
      if (result.paths.length > 0) await add({ paths: result.paths });
    } catch (err) {
      onError(errorText(err));
    }
  };

  const openTasks = async () => {
    setMenu(false);
    try {
      setTasks((await proofreadingBridge.listTasks()).tasks);
    } catch (err) {
      onError(errorText(err));
    }
  };

  const changeRole = (item: AssistantSource, role: AssistantSourceRole) => {
    onChange(sources.map((other) => (other === item ? { ...other, role, role_confirmed: true } : other)));
  };

  const relocate = async (item: AssistantSource) => {
    if (!item.id || !onRelocate) return;
    try {
      const result = await dialogsBridge.chooseAssistantFile();
      if (result.path) onRelocate(item.id, result.path);
    } catch (err) {
      onError(errorText(err));
    }
  };

  const hasGlossary = sources.some((item) => item.kind === "glossary");
  const taskIds = sources.filter((item) => item.kind === "task").map((item) => item.task_id ?? "");

  return (
    <div className={styles.sources} ref={workBarRef}>
      {groups.map((group) => {
        const expanded = openWork === group.key;
        const primaryTarget = group.targets[0];
        const summaryTarget = primaryTarget ? primaryTarget.label : group.items[0]?.label ?? "";
        return (
          <div key={group.key} className={styles.workAnchor}>
            <button
              type="button"
              className={`${styles.workTrigger} ${group.ambiguous ? styles.workAmbiguous : ""}`.trim()}
              aria-expanded={expanded}
              title={group.items.map((item) => `${m.roles[item.role ?? "reference"]}: ${item.path ?? item.label}`).join("\n")}
              onClick={() => setOpenWork((current) => (current === group.key ? null : group.key))}
            >
              <span className={styles.workName}>{group.work}</span>
              {primaryTarget ? (
                <span className={styles.workTargetText}>
                  {m.workTarget} {summaryTarget}
                </span>
              ) : (
                <span className={styles.workMetaText}>{summaryTarget}</span>
              )}
              {group.items.length > 1 ? <span className={styles.count}>{group.items.length}</span> : null}
              <ChevronDownIcon size={12} className={expanded ? styles.chevronOpen : styles.chevron} />
            </button>
            {expanded ? (
              <div className={styles.workPopover} role="dialog" aria-label={group.work}>
                <div className={styles.workPopoverHead}>
                  <span className={styles.workName}>{group.work}</span>
                  <button
                    type="button"
                    className={styles.sourceRemove}
                    aria-label={`${m.removeSource}: ${group.work}`}
                    title={m.removeSource}
                    disabled={disabled}
                    onClick={() => {
                      onChange(sources.filter((other) => !group.items.includes(other)));
                      setOpenWork(null);
                    }}
                  >
                    <CloseIcon size={12} />
                  </button>
                </div>
                <ul className={styles.workFileList}>
                  {group.items.map((item) => {
                    const isBook = item.kind === "epub" || item.kind === "txt" || item.kind === "task";
                    const role = item.role ?? (isBook ? "target" : "glossary");
                    return (
                      <li key={item.id ?? `${item.kind}:${item.path ?? item.task_id ?? item.label}`} className={styles.workFileRow}>
                        <div className={styles.workFileMain}>
                          <div className={styles.workFileTop}>
                            {isBook ? (
                              <select
                                className={styles.roleSelect}
                                value={role}
                                disabled={disabled}
                                aria-label={item.label}
                                onChange={(event) => changeRole(item, event.target.value as AssistantSourceRole)}
                              >
                                {BOOK_ROLES.map((opt) => (
                                  <option key={opt} value={opt}>
                                    {m.roles[opt]}
                                  </option>
                                ))}
                              </select>
                            ) : (
                              <span className={styles.workRoleLabel}>{m.roles[role]}</span>
                            )}
                            <span className={styles.workFileName} title={item.label}>
                              {item.label}
                            </span>
                            {item.volume ? <span className={styles.workVolume}>{item.volume}</span> : null}
                          </div>
                          {item.path ? (
                            <span className={styles.workFilePath} title={item.path}>
                              {item.path}
                            </span>
                          ) : null}
                        </div>
                        <span className={styles.workFileActions}>
                          {item.path && item.id && onRelocate ? (
                            <button
                              type="button"
                              className={styles.workTextAction}
                              disabled={disabled}
                              onClick={() => void relocate(item)}
                            >
                              {m.relocate}
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className={styles.sourceRemove}
                            aria-label={`${m.removeSource}: ${item.label}`}
                            title={m.removeSource}
                            disabled={disabled}
                            onClick={() => onChange(sources.filter((other) => other !== item))}
                          >
                            <CloseIcon size={11} />
                          </button>
                        </span>
                      </li>
                    );
                  })}
                </ul>
              </div>
            ) : null}
          </div>
        );
      })}
      <div className={styles.menuAnchor} ref={menuRef}>
        <button
          type="button"
          className={styles.sourceAdd}
          aria-label={m.addSource}
          title={m.addSource}
          aria-expanded={menu}
          disabled={disabled}
          onClick={() => setMenu((value) => !value)}
        >
          <PlusIcon size={13} />
          {sources.length === 0 ? <span>{m.addSource}</span> : null}
        </button>
        {menu ? (
          <div className={`${styles.menu} ${styles.menuDown}`} role="menu">
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void pickFiles()}>
              <span className={styles.menuLabel}>{m.addFile}</span>
            </button>
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void pickFolders()}>
              <span className={styles.menuLabel}>{m.addFolder}</span>
            </button>
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void openTasks()}>
              <span className={styles.menuLabel}>{m.addTask}</span>
            </button>
            <button
              type="button"
              role="menuitem"
              className={styles.menuItem}
              disabled={hasGlossary}
              onClick={() => {
                setMenu(false);
                void add({ glossary: true, glossary_label: m.translationGlossary });
              }}
            >
              <span className={styles.menuLabel}>{m.translationGlossary}</span>
            </button>
          </div>
        ) : null}
      </div>
      {tasks ? (
        <QuickSwitchModal
          title={m.addTask}
          items={tasks.map((task) => ({ id: task.id, name: task.id, description: task.status }))}
          activeId={null}
          selectedIds={taskIds}
          emptyMessage={m.noTasks}
          onSelect={(id) => {
            const known = sources.find((item) => item.kind === "task" && item.task_id === id);
            if (known) onChange(sources.filter((item) => item !== known));
            else void add({ tasks: [{ task_id: id, label: id }] });
          }}
          onClose={() => setTasks(null)}
        />
      ) : null}
    </div>
  );
}
