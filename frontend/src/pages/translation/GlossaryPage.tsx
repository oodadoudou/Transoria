import { useEffect, useMemo, useRef, useState } from "react";
import { ChartNoAxesColumn, Download, Upload, SlidersHorizontal, Trash2, TriangleAlert } from "lucide-react";
import { format, useMessages } from "@/locales";
import {
  BridgeError,
  dialogsBridge,
  glossaryBridge,
  glossaryReviewBridge,
} from "@/bridge";
import { useTaskStore, type GlossaryEntry } from "@/store/useTaskStore";
import { useModuleSettings } from "@/store/useSettingsStore";
import { Panel } from "@/components/Panel";
import { Button } from "@/components/Button";
import { TextField } from "@/components/TextField";
import { RuleToolbar } from "@/components/RuleToolbar";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import {
  EMPTY_SELECTION,
  RuleTable,
  type RuleTableColumn,
  type RuleTableSelection,
  type SortState,
  ruleTableStyles,
} from "@/components/RuleTable";
import { GlossaryStatsModal } from "@/components/GlossaryStatsModal";
import { GlossaryPresetModal } from "@/components/GlossaryPresetModal";
import { appendUniqueRows, tableRowKey } from "@/utils/tableDedupe";
import {
  GlossaryExportModal,
  type GlossaryExportFormat,
} from "@/components/GlossaryExportModal";
import { GlossaryScrollNav } from "@/components/GlossaryScrollNav";
import {
  buildGlossaryConflictSummary,
  type GlossaryConflictKind,
} from "./glossaryConflicts";

const SORT_STORAGE_KEY = "transoria.glossary.sortState";

function glossaryEntryKey(entry: GlossaryEntry): string {
  return tableRowKey([
    entry.source,
    entry.translation,
    entry.description,
    entry.regex,
    entry.caseSensitive,
    entry.enabled,
    entry.frequency,
  ]);
}

interface PersistedEntry {
  src: string;
  dst: string;
  info: string;
  regex: boolean;
  case_sensitive: boolean;
  enabled: boolean;
  frequency: number;
}

function entryToPersisted(entry: GlossaryEntry): PersistedEntry {
  return {
    src: entry.source,
    dst: entry.translation,
    info: entry.description,
    regex: entry.regex,
    case_sensitive: entry.caseSensitive,
    enabled: entry.enabled,
    frequency: entry.frequency,
  };
}

function persistedToEntry(raw: unknown, index: number): GlossaryEntry | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const src = typeof obj.src === "string" ? obj.src : "";
  const dst = typeof obj.dst === "string" ? obj.dst : "";
  const freq = typeof obj.frequency === "number" ? obj.frequency : 0;
  return {
    id: `g-${index}`,
    source: src,
    translation: dst,
    description: typeof obj.info === "string" ? obj.info : "",
    regex: obj.regex === true,
    caseSensitive: obj.case_sensitive === true,
    enabled: obj.enabled !== false,
    frequency: freq,
  };
}

export function GlossaryPage() {
  const messages = useMessages();
  const { glossaryPage: g } = messages.translation;
  const state = useTaskStore((s) => s.translationGlossary);
  const addEntry = useTaskStore((s) => s.addTranslationGlossaryEntry);
  const updateEntry = useTaskStore((s) => s.updateTranslationGlossaryEntry);
  const deleteEntry = useTaskStore((s) => s.deleteTranslationGlossaryEntry);
  const importEntries = useTaskStore((s) => s.importTranslationGlossaryEntries);
  const [selection, setSelection] =
    useState<RuleTableSelection>(EMPTY_SELECTION);
  const moduleSettings = useModuleSettings("translation");
  const draft = moduleSettings.draft;
  const isHydrated = moduleSettings.isHydrated;
  const [importError, setImportError] = useState<string | null>(null);

  const hydratedRef = useRef(false);
  useEffect(() => {
    if (hydratedRef.current) return;
    if (!isHydrated || !draft) return;
    hydratedRef.current = true;
    const persisted = (draft.translation_glossary ?? []) as unknown[];
    if (persisted.length === 0) return;
    const entries = persisted
      .map((raw, idx) => persistedToEntry(raw, idx))
      .filter((entry): entry is GlossaryEntry => entry !== null);
    if (entries.length > 0) {
      importEntries(entries);
    }
  }, [draft, isHydrated, importEntries]);

  useEffect(() => {
    if (!hydratedRef.current) return;
    moduleSettings.update(
      "translation_glossary",
      state.entries.map(entryToPersisted),
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.entries]);

  const [searchQuery, setSearchQuery] = useState("");
  const [statsOpen, setStatsOpen] = useState(false);
  const [presetOpen, setPresetOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  // Persist sort across navigation so users who switch to another
  // config tab and come back find their column ordering intact.
  // localStorage is sufficient — a sort preference doesn't need to
  // round-trip through backend settings.
  const [sortState, setSortState] = useState<SortState | null>(() => {
    try {
      const raw = window.localStorage.getItem(SORT_STORAGE_KEY);
      return raw ? (JSON.parse(raw) as SortState) : null;
    } catch {
      return null;
    }
  });
  useEffect(() => {
    try {
      if (sortState) {
        window.localStorage.setItem(
          SORT_STORAGE_KEY,
          JSON.stringify(sortState),
        );
      } else {
        window.localStorage.removeItem(SORT_STORAGE_KEY);
      }
    } catch {
      // localStorage may be denied (private mode, etc.); ignore.
    }
  }, [sortState]);

  const filteredEntries = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const base =
      !query
        ? state.entries
        : state.entries.filter((e) =>
            [e.source, e.translation, e.description].some((field) =>
              field.toLowerCase().includes(query),
            ),
          );
    if (!sortState) return base;
    const direction = sortState.direction === "asc" ? 1 : -1;
    const extract = (entry: GlossaryEntry): string | number => {
      switch (sortState.key) {
        case "source":
          return entry.source.toLowerCase();
        case "translation":
          return entry.translation.toLowerCase();
        case "description":
          return entry.description.toLowerCase();
        case "frequency":
          return entry.frequency;
        default:
          return 0;
      }
    };
    // Sort a copy so the underlying ``state.entries`` order (and thus
    // settings persistence) is not perturbed by sort-only views.
    return [...base].sort((a, b) => {
      const av = extract(a);
      const bv = extract(b);
      if (av < bv) return -direction;
      if (av > bv) return direction;
      return 0;
    });
  }, [searchQuery, sortState, state.entries]);

  const selectedIndex = selection.last;
  const selected =
    selectedIndex !== null &&
    selectedIndex >= 0 &&
    selectedIndex < filteredEntries.length
      ? filteredEntries[selectedIndex]
      : null;
  const enabledCount = useMemo(
    () => state.entries.filter((entry) => entry.enabled).length,
    [state.entries],
  );

  const handleImport = async () => {
    setImportError(null);
    try {
      const initialPath = await findLatestGlossaryReviewOutputFolder();
      const choice = await dialogsBridge.chooseGlossaryFile({
        initialPath,
        allowJson: true,
        allowXlsx: true,
      });
      if (!choice.path) return;
      await importGlossaryFiles([choice.path]);
    } catch (error) {
      setImportError(
        BridgeError.isBridgeError(error)
          ? `${error.code}: ${error.message}`
          : String(error),
      );
    }
  };

  const importGlossaryFiles = async (paths: string[]) => {
    const incoming: GlossaryEntry[] = [];
    for (const path of paths) {
      const result = await glossaryBridge.importRules(path);
      for (const entry of result.entries) {
        incoming.push({
          id: `g-imp-${Date.now()}-${incoming.length}`,
          source: entry.src,
          translation: entry.dst,
          description: entry.info,
          regex: entry.regex,
          caseSensitive: entry.case_sensitive,
          enabled: entry.enabled,
          frequency: entry.frequency ?? 0,
        });
      }
    }
    if (incoming.length === 0) {
      setImportError(g.importEmpty);
      return;
    }
    importEntries(
      appendUniqueRows(state.entries, incoming, glossaryEntryKey).rows,
    );
  };

  const handleDroppedFiles = async (paths: string[]) => {
    setImportError(null);
    const glossaryPaths = paths.filter((path) => /\.(xlsx|json)$/i.test(path));
    if (glossaryPaths.length === 0) {
      setImportError(g.importDropUnsupported);
      return;
    }
    try {
      await importGlossaryFiles(glossaryPaths);
    } catch (error) {
      setImportError(
        BridgeError.isBridgeError(error)
          ? `${error.code}: ${error.message}`
          : String(error),
      );
    }
  };
  const handleDroppedFilesRef = useRef(handleDroppedFiles);
  handleDroppedFilesRef.current = handleDroppedFiles;

  useEffect(() => {
    const onFilesDropped = (event: Event) => {
      const paths = (event as CustomEvent<unknown>).detail;
      if (!Array.isArray(paths)) return;
      void handleDroppedFilesRef.current(
        paths.filter((path): path is string => typeof path === "string"),
      );
    };
    window.addEventListener("transoria-files-dropped", onFilesDropped);
    return () =>
      window.removeEventListener("transoria-files-dropped", onFilesDropped);
  }, []);

  const findLatestGlossaryReviewOutputFolder = async () => {
    try {
      const listing = await glossaryReviewBridge.listRecentTasks(8);
      for (const task of listing.tasks) {
        if (task.status !== "completed") continue;
        const artifacts = await glossaryReviewBridge.readArtifacts(task.id);
        if (artifacts.output_folder) return artifacts.output_folder;
      }
    } catch {
      // If recent review lookup fails, keep the normal file picker behavior.
    }
    return undefined;
  };

  const handleExport = async (fmt: "json" | "xlsx") => {
    setImportError(null);
    try {
      const choice = await dialogsBridge.chooseSavePath(`glossary.${fmt}`, [
        fmt,
      ]);
      if (!choice.path) return;
      await glossaryBridge.exportRules(
        choice.path,
        state.entries.map((entry) => ({
          src: entry.source,
          dst: entry.translation,
          info: entry.description,
          regex: entry.regex,
          case_sensitive: entry.caseSensitive,
          enabled: entry.enabled,
          frequency: entry.frequency,
        })),
      );
    } catch (error) {
      setImportError(
        BridgeError.isBridgeError(error)
          ? `${error.code}: ${error.message}`
          : String(error),
      );
    }
  };

  const commitFromIndex = (idx: number, patch: Partial<GlossaryEntry>) => {
    const target = filteredEntries[idx];
    if (target) updateEntry(target.id, patch);
  };

  const conflictSummary = useMemo(
    () => buildGlossaryConflictSummary(state.entries),
    [state.entries],
  );
  const conflictLabel = (kind: GlossaryConflictKind): string => {
    switch (kind) {
      case "duplicateSource":
        return g.conflicts.duplicateSource;
      case "overlap":
        return g.conflicts.overlap;
      case "invalidRegex":
        return g.conflicts.invalidRegex;
      default:
        return "";
    }
  };
  const conflictTitleFor = (entry: GlossaryEntry): string => {
    const kinds = conflictSummary.byEntryId.get(entry.id);
    return kinds?.map(conflictLabel).join("\n") ?? "";
  };
  const handleLocateConflict = () => {
    const targetId = conflictSummary.firstEntryId;
    if (!targetId) return;
    const visibleIndex = filteredEntries.findIndex(
      (entry) => entry.id === targetId,
    );
    if (visibleIndex >= 0) {
      setSelection({ indices: [visibleIndex], last: visibleIndex });
      return;
    }
    setSearchQuery("");
    setSortState(null);
    const rawIndex = state.entries.findIndex((entry) => entry.id === targetId);
    if (rawIndex >= 0) setSelection({ indices: [rawIndex], last: rawIndex });
  };

  const columns: RuleTableColumn<GlossaryEntry>[] = [
    {
      key: "source",
      label: g.columns.source,
      width: "1.4fr",
      sortable: true,
      render: (entry) => entry.source,
      edit: {
        getValue: (entry) => entry.source,
        onCommit: (idx, value) => commitFromIndex(idx, { source: value }),
      },
    },
    {
      key: "translation",
      label: g.columns.translation,
      width: "1.4fr",
      sortable: true,
      render: (entry) => entry.translation,
      edit: {
        getValue: (entry) => entry.translation,
        onCommit: (idx, value) => commitFromIndex(idx, { translation: value }),
      },
    },
    {
      key: "description",
      label: g.columns.description,
      width: "1.6fr",
      sortable: true,
      render: (entry) => (
        <span className={ruleTableStyles.cellMuted}>{entry.description}</span>
      ),
      edit: {
        getValue: (entry) => entry.description,
        onCommit: (idx, value) => commitFromIndex(idx, { description: value }),
      },
    },
    {
      key: "status",
      label: g.columns.status,
      width: "48px",
      align: "center",
      render: (entry) => {
        const title = conflictTitleFor(entry);
        return title ? (
          <span
            className={ruleTableStyles.conflict}
            title={title}
            role="img"
            aria-label={g.conflicts.statusLabel}
          >
            <TriangleAlert size={15} aria-hidden />
          </span>
        ) : null;
      },
    },
    {
      key: "frequency",
      label: g.columns.frequency,
      width: "64px",
      align: "right",
      sortable: true,
      render: (entry) => (
        <span className={`${ruleTableStyles.cellMuted} tnum`}>
          {entry.frequency || ""}
        </span>
      ),
    },
    {
      key: "rule",
      label: g.columns.rule,
      width: "60px",
      align: "right",
      render: (entry) => (
        <span className={ruleTableStyles.flags}>
          {entry.regex ? (
            <span className={ruleTableStyles.flagOn} title={g.editor.regex}>
              .*
            </span>
          ) : null}
          <span
            className={`${ruleTableStyles.flag} ${entry.caseSensitive ? ruleTableStyles.flagOn : ""}`.trim()}
            title={g.editor.caseSensitive}
          >
            Aa
          </span>
        </span>
      ),
    },
  ];

  const handleAdd = () => {
    setSearchQuery("");
    addEntry();
    // The new entry is appended at the end of state.entries; once the
    // search filter is cleared this will also be the last filtered
    // index. We optimistically point selection at the new tail.
    const newIndex = state.entries.length;
    setSelection({ indices: [newIndex], last: newIndex });
  };

  const allSelected =
    filteredEntries.length > 0 &&
    selection.indices.length === filteredEntries.length;

  const handleBulkDelete = (indices: number[]) => {
    // Translate indices in the filtered view to entry ids before
    // mutating, so the array shifts during deletion don't bite us.
    const ids = indices
      .map((i) => filteredEntries[i]?.id)
      .filter((id): id is string => Boolean(id));
    ids.forEach(deleteEntry);
    setSelection(EMPTY_SELECTION);
  };

  const handleBulkDuplicate = (indices: number[]) => {
    // Snapshot the targets first since the array of entries is about
    // to grow. Append fresh copies (new ids) at the end so the user
    // sees a clear "originals stay, copies appended" result and can
    // edit just the copies without disturbing the source rows.
    const sources = indices
      .map((i) => filteredEntries[i])
      .filter((e): e is GlossaryEntry => Boolean(e));
    if (sources.length === 0) return;
    const stamp = Date.now().toString(36);
    const copies: GlossaryEntry[] = sources.map((entry, idx) => ({
      ...entry,
      id: `g-dup-${stamp}-${idx}`,
    }));
    importEntries([...state.entries, ...copies]);
    // Move the selection to the just-appended copies so the user can
    // tab straight into editing them.
    const startIndex = state.entries.length;
    const newIndices = copies.map((_, i) => startIndex + i);
    setSelection({
      indices: newIndices,
      last: newIndices[newIndices.length - 1] ?? null,
    });
  };

  return (
    <>
      <Panel
        title={g.title}
        subtitle={g.sub}
      />

      <RuleToolbar
        query={searchQuery}
        onQueryChange={setSearchQuery}
        summary={
          <>
            <span>
              {format(g.stats.total, { n: state.entries.length })} ·{" "}
              {format(g.stats.enabled, { n: enabledCount })}
            </span>
            {conflictSummary.conflicts.length > 0 ? (
              <Button
                variant="quiet"
                className={ruleTableStyles.conflict}
                icon={<TriangleAlert size={15} />}
                title={g.conflicts.locate}
                onClick={handleLocateConflict}
              >
                {format(g.conflicts.banner, {
                  n: conflictSummary.conflicts.length,
                })}
              </Button>
            ) : null}
          </>
        }
        addLabel={g.actions.add}
        onAdd={handleAdd}
      >
        {allSelected ? (
          <Button
            variant="danger"
            onClick={() => handleBulkDelete(filteredEntries.map((_, i) => i))}
          >
            {g.actions.deleteAll}
          </Button>
        ) : null}
        <Button variant="ghost" icon={<ChartNoAxesColumn size={16} />} onClick={() => setStatsOpen(true)}>
          {g.actions.statistics}
        </Button>
        <Button variant="ghost" icon={<SlidersHorizontal size={16} />} onClick={() => setPresetOpen(true)}>
          {g.actions.preset}
        </Button>
        <Button
          variant="ghost"
          icon={<Download size={16} />}
          title={g.dropHint}
          onClick={() => void handleImport()}
        >
          {g.actions.import}
        </Button>
        <Button variant="ghost" icon={<Upload size={16} />} onClick={() => setExportOpen(true)}>
          {g.actions.export}
        </Button>
      </RuleToolbar>

      <Panel>
        <RuleTable
          rules={filteredEntries}
          renderBatchSize={300}
          selection={selection}
          onSelectionChange={setSelection}
          onBulkDelete={handleBulkDelete}
          onBulkDuplicate={handleBulkDuplicate}
          contextMenuLabels={{
            deleteSelected: (n) =>
              format(messages.ruleTable.deleteSelected, { n }),
            duplicateSelected: (n) =>
              format(messages.ruleTable.duplicateSelected, { n }),
          }}
          sortState={sortState}
          onSortChange={setSortState}
          isEnabled={(entry) => entry.enabled}
          columns={columns}
          emptyMessage={
            state.entries.length ? messages.ruleTable.noMatch : g.empty
          }
          editor={
            state.entries.length === 0 ? null : selected ? (
              <EntryEditor
                entry={selected}
                onChange={(updates) => updateEntry(selected.id, updates)}
                onDelete={() => deleteEntry(selected.id)}
              />
            ) : (
              <div className={ruleTableStyles.editorEmpty}>
                {messages.ruleTable.noSelection}
              </div>
            )
          }
        />

        {importError ? (
          <div className={ruleTableStyles.error} role="alert">
            {importError}
          </div>
        ) : null}
      </Panel>

      {statsOpen ? (
        <GlossaryStatsModal
          entries={state.entries}
          onClose={() => setStatsOpen(false)}
        />
      ) : null}
      {presetOpen ? (
        <GlossaryPresetModal
          onPick={(rawEntries) => {
            const incoming: GlossaryEntry[] = rawEntries.map((entry, idx) => ({
              id: `g-pre-${Date.now()}-${idx}`,
              source: entry.src,
              translation: entry.dst,
              description: entry.info,
              regex: entry.regex,
              caseSensitive: entry.case_sensitive,
              enabled: entry.enabled,
              frequency: 0,
            }));
            importEntries(
              appendUniqueRows(state.entries, incoming, glossaryEntryKey).rows,
            );
          }}
          onClose={() => setPresetOpen(false)}
        />
      ) : null}
      {exportOpen ? (
        <GlossaryExportModal
          onPick={(fmt: GlossaryExportFormat) => {
            setExportOpen(false);
            void handleExport(fmt);
          }}
          onClose={() => setExportOpen(false)}
        />
      ) : null}
      {state.entries.length > 30 ? (
        <GlossaryScrollNav />
      ) : null}
    </>
  );
}

function EntryEditor({
  entry,
  onChange,
  onDelete,
}: {
  entry: GlossaryEntry;
  onChange: (updates: Partial<GlossaryEntry>) => void;
  onDelete: () => void;
}) {
  const messages = useMessages();
  const { glossaryPage: g } = messages.translation;
  return (
    <div className={ruleTableStyles.editor}>
      <TextField
        stacked
        label={g.editor.source}
        value={entry.source}
        onChange={(v) => onChange({ source: v })}
      />
      <TextField
        stacked
        label={g.editor.translation}
        value={entry.translation}
        onChange={(v) => onChange({ translation: v })}
      />
      <TextField
        stacked
        label={g.editor.description}
        value={entry.description}
        onChange={(v) => onChange({ description: v })}
      />
      <ToggleSwitch
        label={g.editor.regex}
        checked={entry.regex}
        onChange={(next) => onChange({ regex: next })}
        help={g.editor.regexHelp}
      />
      <ToggleSwitch
        label={g.editor.caseSensitive}
        checked={entry.caseSensitive}
        onChange={(next) => onChange({ caseSensitive: next })}
        help={g.editor.caseSensitiveHelp}
      />
      <ToggleSwitch
        label={g.editor.active}
        checked={entry.enabled}
        onChange={(next) => onChange({ enabled: next })}
      />
      <div className={ruleTableStyles.editorActions}>
        <Button
          variant="danger"
          icon={<Trash2 size={16} />}
          onClick={onDelete}
        >
          {g.actions.delete}
        </Button>
      </div>
    </div>
  );
}
