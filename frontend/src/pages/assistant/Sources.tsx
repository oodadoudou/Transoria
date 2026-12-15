import { useEffect, useMemo, useRef, useState } from "react";
import {
  BridgeError,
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
import { ReferenceSelect, RelationsDialog } from "./RelationsDialog";
import { TextModal } from "./TextModal";
import { errorText } from "./useAssistantSession";
import styles from "./AssistantPage.module.css";

interface SourcesProps {
  sources: AssistantSource[];
  ambiguousWorks: AmbiguousWork[];
  disabled: boolean;
  onChange: (sources: AssistantSource[], ambiguous?: AmbiguousWork[]) => void;
  onRelations?: (original: AssistantSource, next: AssistantSource) => Promise<void>;
  onRelocate?: (sourceId: string, path: string, confirmVersionChange?: boolean) => Promise<{ needs_confirm?: boolean; relocated?: boolean } | null>;
  onError: (message: string) => void;
}

const BOOK_ROLES: AssistantSourceRole[] = ["target", "bilingual_ref", "source_ref", "reference"];

export function parsePathsInput(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0 && !line.startsWith("#"))
    .map((line) => {
      let cleaned = line;
      if ((cleaned.startsWith('"') && cleaned.endsWith('"')) || (cleaned.startsWith("'") && cleaned.endsWith("'"))) {
        cleaned = cleaned.slice(1, -1);
      }
      if (cleaned.startsWith("file://")) {
        try {
          cleaned = decodeURIComponent(cleaned.replace(/^file:\/\//, ""));
        } catch {
          cleaned = cleaned.replace(/^file:\/\//, "");
        }
      }
      return cleaned.trim();
    })
    .filter(Boolean);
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

export function Sources({ sources, ambiguousWorks, disabled, onChange, onRelations, onRelocate, onError }: SourcesProps) {
  const m = useMessages().assistant;
  const [relationKey, setRelationKey] = useState<string>();
  const [menu, setMenu] = useState(false);
  const [openWork, setOpenWork] = useState<string | null>(null);
  const [tasks, setTasks] = useState<TaskHeader[] | null>(null);
  const [pathModal, setPathModal] = useState(false);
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
      const result = await assistantBridge.resolveSources({ ...request, existing: sources });
      if (result.errors.length > 0) onError(result.errors.join("\n"));
      if (result.sources.length > 0) onChange(result.sources, result.ambiguous_works);
    } catch (err) {
      onError(errorText(err));
    }
  };

  const isNativeUnavailable = (err: unknown) =>
    BridgeError.isBridgeError(err) && err.code === "bridge.io_error" && err.message.includes("Native desktop API");

  const pickFiles = async () => {
    setMenu(false);
    try {
      const result = await dialogsBridge.chooseAssistantFiles();
      if (result.paths.length > 0) await add({ paths: result.paths });
    } catch (err) {
      if (isNativeUnavailable(err)) setPathModal(true);
      else onError(errorText(err));
    }
  };

  const pickFolders = async () => {
    setMenu(false);
    try {
      const result = await dialogsBridge.chooseAssistantFolders();
      if (result.paths.length > 0) await add({ paths: result.paths });
    } catch (err) {
      if (isNativeUnavailable(err)) setPathModal(true);
      else onError(errorText(err));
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
      if (!result.path) return;
      const first = await onRelocate(item.id, result.path, false);
      if (first?.needs_confirm && window.confirm(m.relocateVersionConfirm)) {
        await onRelocate(item.id, result.path, true);
      }
    } catch (err) {
      onError(errorText(err));
    }
  };

  const targets = sources.filter(item => item.role === "target");
  const sourceKey = (item: AssistantSource) => item.path ?? item.task_id ?? item.id;
  const relationTarget = targets.find(item => relationKey && sourceKey(item) === relationKey);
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
                          {role === "target" && <ReferenceSelect target={item} sources={sources}
                            path={item.reference_path ?? undefined} busy={disabled} onChange={path =>
                              onChange(sources.map(other => other === item ? { ...other, reference_path: path ?? null } : other))
                            } />}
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
      {targets.map(target => (
        <button key={target.id ?? target.path ?? target.task_id} type="button" className={styles.workTextAction}
          title={target.label} onClick={() => setRelationKey(sourceKey(target))}>
          {m.core.relations}{targets.length > 1 ? " · " + target.label : ""}
          {target.core_relations?.length ? " " + target.core_relations.length : ""}
          {target.relation_drafts?.length ? " · " + m.core.draft + " " + target.relation_drafts.length : ""}
        </button>
      ))}
      {relationTarget && (
        <RelationsDialog key={relationKey} running={disabled} target={relationTarget} sources={sources} onClose={() => setRelationKey(undefined)}
          onConfirm={async (original, next) => {
            if (onRelations && original.id && (original.reference_path ?? null) === next.reference_path) {
              await onRelations(original, next);
            } else {
              onChange(sources.map(item => item === relationTarget ? next : item));
            }
            setRelationKey(undefined);
          }} />
      )}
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
            <button
              type="button"
              role="menuitem"
              className={styles.menuItem}
              onClick={() => {
                setMenu(false);
                setPathModal(true);
              }}
            >
              <span className={styles.menuLabel}>{m.addPaths}</span>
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
      {pathModal ? (
        <TextModal
          title={m.addPaths}
          initial=""
          onCancel={() => setPathModal(false)}
          onSave={(value) => {
            setPathModal(false);
            const parsed = parsePathsInput(value);
            if (parsed.length > 0) void add({ paths: parsed });
          }}
        />
      ) : null}
    </div>
  );
}
