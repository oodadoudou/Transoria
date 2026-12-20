import type { AssistantPoll } from "@/bridge";
import { castStatus } from "./LiveActivity";
import { Book, FolderOpen, Plus, Users, X } from "lucide-react";
import { askConfirm } from "@/components/confirm";
import { useMemo, useState } from "react";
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
import { IconButton } from "@/components/IconButton";
import { Select } from "@/components/Select";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { useMessages } from "@/locales";
import { OptionRow } from "@/components/Options";
import { ReferenceSelect, RelationsDialog } from "./RelationsDialog";
import { TextModal } from "./TextModal";
import { errorText } from "./useAssistantSession";
import styles from "./AssistantPage.module.css";

interface SourcesProps {
  survey?: AssistantPoll["doing"];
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

export function Sources({ sources, survey, ambiguousWorks, disabled, onChange, onRelations, onRelocate, onError }: SourcesProps) {
  const m = useMessages().assistant;
  const [relationKey, setRelationKey] = useState<string>();
  const [menu, setMenu] = useState(false);
  const [openWork, setOpenWork] = useState<string | null>(null);
  const [tasks, setTasks] = useState<TaskHeader[] | null>(null);
  const [pathModal, setPathModal] = useState(false);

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
      if (first?.needs_confirm && (await askConfirm(m.relocateVersionConfirm))) {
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
    <>
      {groups.map((group) => {
        const expanded = openWork === group.key;
        return (
          <div key={group.key}>
            <OptionRow
              icon={<Book size={16} />}
              label={group.ambiguous ? <span className={styles.workAmbiguous}>{group.work}</span> : group.work}
              value={group.items.length > 1 ? group.items.length : undefined}
              title={group.items.map((item) => `${m.roles[item.role ?? "reference"]}: ${item.path ?? item.label}`).join("\n")}
              expanded={expanded}
              onClick={() => setOpenWork(expanded ? null : group.key)}
            />
            {expanded ? (
              <ul className={styles.files}>
                {group.items.map((item) => {
                  const isBook = item.kind === "epub" || item.kind === "txt" || item.kind === "task";
                  const role = item.role ?? (isBook ? "target" : "glossary");
                  return (
                    <li key={item.id ?? `${item.kind}:${item.path ?? item.task_id ?? item.label}`}>
                      <div className={styles.file}>
                        <span className={styles.fileName} title={item.path ?? item.label}>
                          {item.label}
                          {item.volume ? <small>{item.volume}</small> : null}
                        </span>
                        {item.path && item.id && onRelocate ? (
                          <IconButton size="sm" label={m.relocate} disabled={disabled} onClick={() => void relocate(item)}>
                            <FolderOpen size={14} />
                          </IconButton>
                        ) : null}
                        <IconButton size="sm" label={`${m.removeSource}: ${item.label}`} disabled={disabled}
                          onClick={() => onChange(sources.filter((other) => other !== item))}>
                          <X size={14} />
                        </IconButton>
                      </div>
                      {isBook ? (
                        <Select
                          className={styles.role}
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
                        </Select>
                      ) : (
                        <span className={styles.fileRole}>{m.roles[role]}</span>
                      )}
                      {role === "target" && <ReferenceSelect target={item} sources={sources}
                        path={item.reference_path ?? undefined} busy={disabled} onChange={path =>
                          onChange(sources.map(other => other === item ? { ...other, reference_path: path ?? null } : other))
                        } />}
                    </li>
                  );
                })}
                {group.items.length > 1 ? (
                  <li>
                    <button
                      type="button"
                      className={styles.removeWork}
                      disabled={disabled}
                      onClick={() => {
                        onChange(sources.filter((other) => !group.items.includes(other)));
                        setOpenWork(null);
                      }}
                    >
                      {m.removeWork}
                    </button>
                  </li>
                ) : null}
              </ul>
            ) : null}
          </div>
        );
      })}
      {targets.map(target => (
        <OptionRow
          key={target.id ?? target.path ?? target.task_id}
          icon={<Users size={16} />}
          label={m.core.relations + (targets.length > 1 ? " · " + target.label : "")}
          title={target.label}
          value={[
            target.core_relations?.length || "",
            target.relation_drafts?.length ? m.core.draft + " " + target.relation_drafts.length : "",
          ].filter(Boolean).join(" · ")}
          opens
          onClick={() => setRelationKey(sourceKey(target))}
        />
      ))}
      {relationTarget && (
        <RelationsDialog key={relationKey} running={disabled}
          progress={survey && survey.book === relationTarget.id ? castStatus(survey, m) : undefined} target={relationTarget} sources={sources} onClose={() => setRelationKey(undefined)}
          onConfirm={async (original, next) => {
            if (onRelations && original.id && (original.reference_path ?? null) === next.reference_path) {
              await onRelations(original, next);
            } else {
              onChange(sources.map(item => item === relationTarget ? next : item));
            }
            setRelationKey(undefined);
          }} />
      )}
      <OptionRow icon={<Plus size={16} />} label={m.addSource} disabled={disabled} expanded={menu} onClick={() => setMenu(!menu)} />
      {menu ? (
        <>
          <OptionRow label={m.addFile} disabled={disabled} onClick={() => void pickFiles()} />
          <OptionRow label={m.addFolder} disabled={disabled} onClick={() => void pickFolders()} />
          <OptionRow label={m.addPaths} disabled={disabled} onClick={() => {
            setMenu(false);
            setPathModal(true);
          }} />
          <OptionRow label={m.addTask} disabled={disabled} onClick={() => void openTasks()} />
          <OptionRow label={m.translationGlossary} disabled={disabled || hasGlossary} onClick={() => {
            setMenu(false);
            void add({ glossary: true, glossary_label: m.translationGlossary });
          }} />
        </>
      ) : null}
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
    </>
  );
}
