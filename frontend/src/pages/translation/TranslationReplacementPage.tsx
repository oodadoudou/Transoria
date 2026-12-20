import { useCallback, useState } from "react";
import { ChartNoAxesColumn, Download, Upload, Trash2 } from "lucide-react";
import { format, useMessages } from "@/locales";
import { useModuleSettings } from "@/store/useSettingsStore";
import {
  BridgeError,
  dialogsBridge,
  rulesBridge,
  type PersistedTranslationReplacementRule,
  type ReplacementRulePayload,
  type TranslationRuleKind,
} from "@/bridge";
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
  ruleTableStyles,
} from "@/components/RuleTable";
import {
  RuleExportModal,
  type RuleExportFormat,
} from "@/components/RuleExportModal";
import { RuleStatsModal } from "@/components/RuleStatsModal";
import { appendUniqueRows, tableRowKey } from "@/utils/tableDedupe";

type Group = "pre" | "post";

const EMPTY_RULES: PersistedTranslationReplacementRule[] = [];

function emptyRule(): PersistedTranslationReplacementRule {
  return {
    src: "",
    dst: "",
    regex: false,
    case_sensitive: false,
    note: "",
    enabled: true,
  };
}

function translationReplacementRuleKey(
  rule: PersistedTranslationReplacementRule,
): string {
  return tableRowKey([
    rule.src,
    rule.dst,
    rule.regex,
    rule.case_sensitive,
    rule.note,
    rule.enabled,
  ]);
}

interface TranslationReplacementPageProps {
  /** Which side of the translation pipeline this page edits.
   * Each side renders as its own rail nav entry; the component is
   * shared so the editing logic stays in one place. */
  group: Group;
}

export function TranslationReplacementPage({
  group,
}: TranslationReplacementPageProps) {
  const messages = useMessages();
  const m = messages.translation.replacementPage;
  const moduleSettings = useModuleSettings("translation");
  const draft = moduleSettings.draft;
  const [selection, setSelection] =
    useState<RuleTableSelection>(EMPTY_SELECTION);
  const selectedIndex = selection.last;
  const [searchQuery, setSearchQuery] = useState("");
  const [exportOpen, setExportOpen] = useState(false);
  const [statsOpen, setStatsOpen] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);

  const ruleKind: TranslationRuleKind =
    group === "pre" ? "pre_replacement" : "post_replacement";
  const fieldName: "pre_replacements" | "post_replacements" =
    group === "pre" ? "pre_replacements" : "post_replacements";
  const allRules = (draft?.[fieldName] ??
    EMPTY_RULES) as PersistedTranslationReplacementRule[];
  const rules = (() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return allRules;
    return allRules.filter((r) =>
      [r.src, r.dst, r.note].some((field) => field.toLowerCase().includes(q)),
    );
  })();

  const setRules = useCallback(
    (next: PersistedTranslationReplacementRule[]) => {
      moduleSettings.update(fieldName, next);
    },
    [moduleSettings, fieldName],
  );

  // Operations resolve the filtered index to the actual rule by
  // reference so search-active state doesn't misalign bulk actions.
  const addRule = () => {
    setSearchQuery("");
    const next = [...allRules, emptyRule()];
    setRules(next);
    const newIndex = next.length - 1;
    setSelection({ indices: [newIndex], last: newIndex });
  };
  const updateRule = (
    filteredIndex: number,
    patch: Partial<PersistedTranslationReplacementRule>,
  ) => {
    const item = rules[filteredIndex];
    if (!item) return;
    setRules(allRules.map((r) => (r === item ? { ...r, ...patch } : r)));
  };
  const deleteRule = (filteredIndex: number) => {
    const item = rules[filteredIndex];
    if (!item) return;
    setRules(allRules.filter((r) => r !== item));
    setSelection(EMPTY_SELECTION);
  };
  const handleBulkDelete = (filteredIndices: number[]) => {
    const dropRefs = new Set(
      filteredIndices.map((i) => rules[i]).filter(Boolean),
    );
    setRules(allRules.filter((r) => !dropRefs.has(r)));
    setSelection(EMPTY_SELECTION);
  };
  const handleBulkDuplicate = (filteredIndices: number[]) => {
    const sources = filteredIndices
      .map((i) => rules[i])
      .filter((r): r is PersistedTranslationReplacementRule => Boolean(r));
    if (sources.length === 0) return;
    const copies = sources.map((rule) => ({ ...rule }));
    setRules([...allRules, ...copies]);
    const startIndex = allRules.length;
    const newIndices = copies.map((_, i) => startIndex + i);
    setSelection({
      indices: newIndices,
      last: newIndices[newIndices.length - 1] ?? null,
    });
  };

  const enabledCount = allRules.filter((r) => r.enabled).length;

  const handleImport = async () => {
    setImportError(null);
    try {
      const choice = await dialogsBridge.chooseGlossaryFile({
        allowJson: true,
        allowXlsx: true,
      });
      if (!choice.path) return;
      const result = await rulesBridge.importRules(ruleKind, choice.path);
      const incoming = result.rules as ReplacementRulePayload[];
      if (incoming.length === 0) {
        setImportError(m.importEmpty);
        return;
      }
      setRules(
        appendUniqueRows(allRules, incoming, translationReplacementRuleKey).rows,
      );
    } catch (error) {
      setImportError(
        BridgeError.isBridgeError(error)
          ? `${error.code}: ${error.message}`
          : String(error),
      );
    }
  };

  const handleExport = async (fmt: RuleExportFormat) => {
    setImportError(null);
    try {
      const choice = await dialogsBridge.chooseSavePath(
        `${group === "pre" ? "pre" : "post"}-replacement.${fmt}`,
        [fmt],
      );
      if (!choice.path) return;
      await rulesBridge.exportRules(ruleKind, choice.path, allRules);
    } catch (error) {
      setImportError(
        BridgeError.isBridgeError(error)
          ? `${error.code}: ${error.message}`
          : String(error),
      );
    }
  };

  if (!draft) {
    return <Panel title={m.title} subtitle={m.sub} />;
  }

  const columns: RuleTableColumn<PersistedTranslationReplacementRule>[] = [
    {
      key: "src",
      label: m.columns.src,
      width: "1.4fr",
      render: (rule) => (
        <span className={ruleTableStyles.cellMono}>{rule.src}</span>
      ),
      edit: {
        getValue: (rule) => rule.src,
        onCommit: (idx, value) => updateRule(idx, { src: value }),
      },
    },
    {
      key: "dst",
      label: m.columns.dst,
      width: "1.4fr",
      render: (rule) => (
        <span className={ruleTableStyles.cellMono}>{rule.dst}</span>
      ),
      edit: {
        getValue: (rule) => rule.dst,
        onCommit: (idx, value) => updateRule(idx, { dst: value }),
      },
    },
    {
      key: "rule",
      label: m.columns.rule,
      width: "84px",
      align: "right",
      render: (rule) => (
        <span className={ruleTableStyles.flags}>
          <span
            className={`${ruleTableStyles.flag} ${rule.regex ? ruleTableStyles.flagOn : ""}`.trim()}
            title={m.regexLabel}
          >
            .*
          </span>
          <span
            className={`${ruleTableStyles.flag} ${rule.case_sensitive ? ruleTableStyles.flagOn : ""}`.trim()}
            title={m.caseSensitiveLabel}
          >
            Aa
          </span>
        </span>
      ),
    },
  ];

  const selected =
    selectedIndex !== null && selectedIndex >= 0 && selectedIndex < rules.length
      ? rules[selectedIndex]
      : null;

  const pageTitle = group === "pre" ? m.preLabel : m.postLabel;
  const pageHint = group === "pre" ? m.preHint : m.postHint;

  return (
    <>
      <Panel title={pageTitle} subtitle={pageHint} />

      <RuleToolbar
        query={searchQuery}
        onQueryChange={setSearchQuery}
        summary={`${format(m.stats.total, { n: allRules.length })} · ${format(m.stats.enabled, { n: enabledCount })}`}
        addLabel={m.actions.add}
        onAdd={addRule}
      >
        <Button variant="ghost" icon={<ChartNoAxesColumn size={16} />} onClick={() => setStatsOpen(true)}>
          {m.actions.statistics}
        </Button>
        <Button variant="ghost" icon={<Download size={16} />} onClick={() => void handleImport()}>
          {m.actions.import}
        </Button>
        <Button variant="ghost" icon={<Upload size={16} />} onClick={() => setExportOpen(true)}>
          {m.actions.export}
        </Button>
      </RuleToolbar>

      <Panel>
        <RuleTable
          rules={rules}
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
          isEnabled={(rule) => rule.enabled}
          columns={columns}
          emptyMessage={allRules.length ? messages.ruleTable.noMatch : m.empty}
          editor={
            allRules.length === 0 ? null : selected !== null &&
              selectedIndex !== null ? (
              <RuleEditor
                rule={selected}
                labels={m}
                onChange={(patch) => updateRule(selectedIndex, patch)}
                onDelete={() => deleteRule(selectedIndex)}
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
      {exportOpen ? (
        <RuleExportModal
          onPick={(fmt) => {
            setExportOpen(false);
            void handleExport(fmt);
          }}
          onClose={() => setExportOpen(false)}
        />
      ) : null}
      {statsOpen ? (
        <RuleStatsModal
          kind={ruleKind}
          rules={allRules}
          onClose={() => setStatsOpen(false)}
        />
      ) : null}
    </>
  );
}

function RuleEditor({
  rule,
  labels,
  onChange,
  onDelete,
}: {
  rule: PersistedTranslationReplacementRule;
  labels: ReturnType<typeof useMessages>["translation"]["replacementPage"];
  onChange: (patch: Partial<PersistedTranslationReplacementRule>) => void;
  onDelete: () => void;
}) {
  return (
    <div className={ruleTableStyles.editor}>
      <TextField
        stacked
        label={labels.srcLabel}
        value={rule.src}
        onChange={(v) => onChange({ src: v })}
        mono
      />
      <TextField
        stacked
        label={labels.dstLabel}
        value={rule.dst}
        onChange={(v) => onChange({ dst: v })}
        mono
      />
      <ToggleSwitch
        label={labels.regexLabel}
        checked={rule.regex}
        onChange={(next) => onChange({ regex: next })}
      />
      <ToggleSwitch
        label={labels.caseSensitiveLabel}
        checked={rule.case_sensitive}
        onChange={(next) => onChange({ case_sensitive: next })}
      />
      <TextField
        stacked
        label={labels.noteLabel}
        value={rule.note}
        onChange={(v) => onChange({ note: v })}
      />
      <ToggleSwitch
        label={labels.enabledLabel}
        checked={rule.enabled}
        onChange={(next) => onChange({ enabled: next })}
      />
      <div className={ruleTableStyles.editorActions}>
        <Button
          variant="danger"
          icon={<Trash2 size={16} />}
          onClick={onDelete}
        >
          {labels.deleteAction}
        </Button>
      </div>
    </div>
  );
}
