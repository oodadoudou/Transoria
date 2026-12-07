import { useEffect, useRef, useState } from "react";
import { assistantBridge, dialogsBridge, proofreadingBridge, type AssistantSource, type TaskHeader } from "@/bridge";
import { CloseIcon, PlusIcon } from "@/components/Icon";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { useMessages } from "@/locales";
import { errorText } from "./useAssistantSession";
import styles from "./AssistantPage.module.css";

interface SourcesProps {
  sources: AssistantSource[];
  disabled: boolean;
  onChange: (sources: AssistantSource[]) => void;
  onError: (message: string) => void;
}

function sameSource(a: AssistantSource, b: AssistantSource): boolean {
  return a.kind === b.kind && a.path === b.path && a.task_id === b.task_id;
}

interface Chip {
  key: string;
  label: string;
  title: string;
  folder: boolean;
  items: AssistantSource[];
}

function chips(sources: AssistantSource[]): Chip[] {
  const list: Chip[] = [];
  const folders = new Map<string, Chip>();
  for (const item of sources) {
    if (!item.folder) {
      list.push({ key: item.id ?? `${item.kind}:${item.path ?? item.task_id ?? ""}`, label: item.label, title: item.path ?? item.label, folder: false, items: [item] });
      continue;
    }
    const known = folders.get(item.folder);
    if (known) {
      known.items.push(item);
      continue;
    }
    const chip = { key: `folder:${item.folder}`, label: item.folder.split(/[\\/]/).filter(Boolean).at(-1) ?? item.folder, title: item.folder, folder: true, items: [item] };
    folders.set(item.folder, chip);
    list.push(chip);
  }
  return list;
}

export function Sources({ sources, disabled, onChange, onError }: SourcesProps) {
  const m = useMessages().assistant;
  const [menu, setMenu] = useState(false);
  const [tasks, setTasks] = useState<TaskHeader[] | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menu) return;
    const close = (event: MouseEvent) => {
      if (!menuRef.current?.contains(event.target as Node)) setMenu(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [menu]);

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

  const pickPath = async (folder: boolean) => {
    setMenu(false);
    const result = folder ? await dialogsBridge.chooseInputDirectory() : await dialogsBridge.chooseAssistantFile();
    if (result.path) await add({ paths: [result.path] });
  };

  const openTasks = async () => {
    setMenu(false);
    try {
      setTasks((await proofreadingBridge.listTasks()).tasks);
    } catch (err) {
      onError(errorText(err));
    }
  };

  const hasGlossary = sources.some((item) => item.kind === "glossary");
  const taskIds = sources.filter((item) => item.kind === "task").map((item) => item.task_id ?? "");

  return (
    <div className={styles.sources}>
      {chips(sources).map((chip) => (
        <span key={chip.key} className={styles.sourceChip} title={chip.title}>
          {chip.items[0].kind === "glossary" && !chip.folder ? null : (
            <span className={styles.sourceKind}>{chip.folder ? m.folder : m.sourceKinds[chip.items[0].kind]}</span>
          )}
          <span className={styles.sourceLabel}>{chip.label}</span>
          {chip.folder ? <span className={styles.count}>{chip.items.length}</span> : null}
          <button
            type="button"
            className={styles.sourceRemove}
            aria-label={`${m.removeSource}: ${chip.label}`}
            title={m.removeSource}
            disabled={disabled}
            onClick={() => onChange(sources.filter((other) => !chip.items.includes(other)))}
          >
            <CloseIcon size={11} />
          </button>
        </span>
      ))}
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
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void openTasks()}>
              <span className={styles.menuLabel}>{m.addTask}</span>
            </button>
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void pickPath(false)}>
              <span className={styles.menuLabel}>{m.addFile}</span>
            </button>
            <button type="button" role="menuitem" className={styles.menuItem} onClick={() => void pickPath(true)}>
              <span className={styles.menuLabel}>{m.addFolder}</span>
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
