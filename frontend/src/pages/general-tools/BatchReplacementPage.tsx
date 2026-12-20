import {
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Download, Files, TriangleAlert } from "lucide-react";
import { format, useMessages } from "@/locales";
import {
  BridgeError,
  dialogsBridge,
  replacementBridge,
  type ReplacementArtifacts,
  type ReplacementReport,
  type ReplacementRule,
  type ReplacementValidationIssue,
} from "@/bridge";
import { BatchReplacementReportModal } from "@/components/BatchReplacementReportModal";
import { useModuleSettings, useSettingsStore } from "@/store/useSettingsStore";
import {
  hasShownCleanCompletionToast,
  markCleanCompletionToastShown,
  useRunSnapshot,
  usePollRunSnapshot,
  useRuntimeStore,
} from "@/store/useRuntimeStore";
import { useToastStore } from "@/store/useToastStore";
import { OptionGroup, OptionRow } from "@/components/Options";
import { Button } from "@/components/Button";
import { CompactPath } from "@/components/CompactPath";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { FailedSubtasksModal } from "@/components/FailedSubtasksModal";
import {
  EMPTY_SELECTION,
  RuleTable,
  type RuleTableColumn,
  type RuleTableSelection,
} from "@/components/RuleTable";
import { RuleToolbar } from "@/components/RuleToolbar";
import { tableRowKey, uniqueRows } from "@/utils/tableDedupe";
import { useLocalState } from "@/utils/localState";
import { useSessionState } from "@/utils/sessionState";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, ToolEmpty, ToolLayout, ToolProgress, toolStyles } from "./ToolLayout";
import { ToolResults } from "./ToolResults";
import styles from "./BatchReplacementPage.module.css";

const NUM = new Intl.NumberFormat("en");
const INPUT_LOCAL_KEY = "transoria.generalTools.batchReplacement.inputFolder";
const OUTPUT_LOCAL_KEY = "transoria.generalTools.batchReplacement.outputFolder";
const REPLACE_ORIGINALS_LOCAL_KEY = "transoria.generalTools.batchReplacement.replaceOriginals";
const RULE_FILE_LOCAL_KEY = "transoria.generalTools.batchReplacement.ruleFile";
const RULES_LOCAL_KEY = "transoria.generalTools.batchReplacement.rules";
const RULE_RENDER_BATCH = 300;
// Faster than the default poll so the per-rule bar moves smoothly on multi-second runs.
const REPLACEMENT_POLL_MS = 500;
const RULE_FILE_DETECT_DELAY_MS = 400;
const MESSAGE_LIST_LIMIT = 200;
const alwaysEnabled = () => true;

const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "stopped",
]);

function replacementRuleKey(rule: ReplacementRule): string {
  return tableRowKey([
    rule.src,
    rule.dst,
    rule.regex,
    rule.case_sensitive,
    rule.enabled,
  ]);
}

function normalizeRuleFilePath(path: string): string {
  const cleaned = path.trim().replace(/^["']|["']$/g, "").replace(/^file:\/\//, "");
  try {
    return decodeURI(cleaned);
  } catch {
    return cleaned;
  }
}

export function BatchReplacementPage() {
  const messages = useMessages();
  const text = messages.batchReplacement;
  const moduleSettings = useModuleSettings("replacement");
  const draft = moduleSettings.draft;
  const [inputFolder, setInputFolder] = useSessionState(INPUT_LOCAL_KEY, "");
  const [outputFolder, setOutputFolder] = useSessionState(OUTPUT_LOCAL_KEY, "");
  const [replaceOriginals, setReplaceOriginals] = useSessionState(
    REPLACE_ORIGINALS_LOCAL_KEY,
    false,
  );
  const [ruleFilePath, setRuleFilePath] = useSessionState(RULE_FILE_LOCAL_KEY, "");
  const [pathsHydrated, setPathsHydrated] = useState(false);
  const [rules, setRules] = useLocalState<ReplacementRule[]>(
    RULES_LOCAL_KEY,
    [],
  );
  const [ruleSelection, setRuleSelection] =
    useState<RuleTableSelection>(EMPTY_SELECTION);
  const [searchQuery, setSearchQuery] = useState("");
  const deferredQuery = useDeferredValue(searchQuery);
  const visibleRules = useMemo(() => {
    const q = deferredQuery.trim().toLowerCase();
    if (!q) return rules;
    return rules.filter((r) =>
      [r.src, r.dst].some((field) => field.toLowerCase().includes(q)),
    );
  }, [rules, deferredQuery]);
  // Stable callbacks keep the large rule table from re-rendering on every status poll.
  const visibleRulesRef = useRef(visibleRules);
  visibleRulesRef.current = visibleRules;
  const updateRule = useCallback(
    (filteredIndex: number, patch: Partial<ReplacementRule>) =>
      setRules((prev) => {
        const item = visibleRulesRef.current[filteredIndex];
        if (!item) return prev;
        return prev.map((rule) => (rule === item ? { ...rule, ...patch } : rule));
      }),
    [setRules],
  );
  const deleteRules = useCallback(
    (filteredIndices: number[]) => {
      const current = visibleRulesRef.current;
      const targets = new Set(filteredIndices.map((i) => current[i]).filter(Boolean));
      if (targets.size === 0) return;
      setRules((prev) => prev.filter((rule) => !targets.has(rule)));
      setRuleSelection(EMPTY_SELECTION);
    },
    [setRules],
  );
  const ruleColumns = useMemo(
    () => replacementColumns(messages, updateRule),
    [messages, updateRule],
  );
  const ruleTable = useMemo(
    () => (
      <RuleTable
        rules={visibleRules}
        renderBatchSize={RULE_RENDER_BATCH}
        selection={ruleSelection}
        onSelectionChange={setRuleSelection}
        isEnabled={alwaysEnabled}
        columns={ruleColumns}
        emptyMessage={messages.batchReplacement.noRules}
        onBulkDelete={deleteRules}
        contextMenuLabels={{
          deleteSelected: (n) => format(messages.ruleTable.deleteSelected, { n }),
        }}
      />
    ),
    [visibleRules, ruleSelection, ruleColumns, messages, deleteRules],
  );
  const [warnings, setWarnings] = useState<
    Array<{ line_number: number; message: string }>
  >([]);
  const [issues, setIssues] = useState<ReplacementValidationIssue[]>([]);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [artifacts, setArtifacts] = useState<ReplacementArtifacts | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [filesOpen, setFilesOpen] = useState(false);
  // Loaded once after a task settles into a terminal state and held in
  // memory so the user can re-open the modal without another fetch.
  // Cleared on Execute (next run) and on app restart (component unmount).
  const [report, setReport] = useState<ReplacementReport | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const [reportError, setReportError] = useState<BridgeError | null>(null);

  const snapshot = useRunSnapshot("replacement");
  usePollRunSnapshot("replacement", REPLACEMENT_POLL_MS);
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const activeTaskId = useRuntimeStore(
    (state) => state.replacement.activeTaskId,
  );
  const [failedModalOpen, setFailedModalOpen] = useState(false);
  const failedModalMessages = messages.failedSubtasksModal;

  useEffect(() => {
    if (!draft || pathsHydrated) return;
    setInputFolder((current) => current || draft.input_folder);
    setOutputFolder((current) => current || draft.output_folder);
    setPathsHydrated(true);
  }, [draft, pathsHydrated, setInputFolder, setOutputFolder]);

  // Filled in below the hydration guard; the detection effect only runs once hydrated.
  const importRulesRef = useRef<(path: string) => Promise<void>>(async () => {});
  const ruleStateRef = useRef({ ruleFilePath, hasRules: rules.length > 0 });
  ruleStateRef.current = { ruleFilePath, hasRules: rules.length > 0 };
  const detectionStartedRef = useRef(false);
  useEffect(() => {
    if (!pathsHydrated) return;
    const folder = inputFolder.trim();
    const isLaunch = !detectionStartedRef.current;
    detectionStartedRef.current = true;
    // On launch keep the restored table; detection only replaces rules when the folder changes.
    if (!folder || (isLaunch && ruleStateRef.current.hasRules)) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void replacementBridge
        .findRuleFiles(folder)
        .then(async ({ paths }) => {
          if (cancelled || paths.length !== 1) return;
          const { ruleFilePath: currentPath, hasRules } = ruleStateRef.current;
          if (hasRules && normalizeRuleFilePath(currentPath) === paths[0]) return;
          await importRulesRef.current(paths[0]);
        })
        .catch(() => {
          // Detection is a convenience; manual import still works if the folder can't be scanned.
        });
    }, RULE_FILE_DETECT_DELAY_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [inputFolder, pathsHydrated]);

  // Celebratory toast on truly clean completion. Replacement is
  // single-pass (no continue/rerun), so the failure dialog isn't
  // applicable here — only the modal-based failure surface and this
  // success toast.
  useEffect(() => {
    if (!activeTaskId) return;
    if (snapshot.status !== "completed") return;
    if (snapshot.progress.failed > 0) return;
    if (snapshot.progress.completed <= 0) return;
    if (hasShownCleanCompletionToast(activeTaskId)) return;
    markCleanCompletionToastShown(activeTaskId);
    useToastStore.getState().push({
      variant: "success",
      title: messages.runCompleted.title,
    });
  }, [
    activeTaskId,
    snapshot.status,
    snapshot.progress.failed,
    snapshot.progress.completed,
    messages.runCompleted.title,
  ]);

  // Pull artifacts as soon as the task settles into a terminal state.
  useEffect(() => {
    if (!activeTaskId) {
      setArtifacts(null);
      return;
    }
    if (!TERMINAL.has(snapshot.status)) return;
    let cancelled = false;
    void (async () => {
      try {
        const result = await replacementBridge.readArtifacts(activeTaskId);
        if (!cancelled) setArtifacts(result);
      } catch (error) {
        if (
          BridgeError.isBridgeError(error) &&
          error.code !== "bridge.not_found"
        ) {
          if (!cancelled) setActionError(error);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTaskId, snapshot.status]);

  // Pull the per-rule report once the task is terminal so the user can
  // open the modal without an extra round-trip. The fetched payload
  // stays in component state — closing the modal does NOT discard it,
  // matching the spec ("user can reopen freely until next replacement
  // or app restart").
  useEffect(() => {
    if (!activeTaskId) {
      setReport(null);
      setReportError(null);
      return;
    }
    if (!TERMINAL.has(snapshot.status)) return;
    let cancelled = false;
    void (async () => {
      try {
        const fetched =
          await replacementBridge.readReplacementReport(activeTaskId);
        if (!cancelled) {
          setReport(fetched);
          setReportError(null);
        }
      } catch (error) {
        if (
          BridgeError.isBridgeError(error) &&
          error.code !== "bridge.not_found"
        ) {
          if (!cancelled) setReportError(error);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTaskId, snapshot.status]);

  if (!draft) return null;

  const importRulesFromPath = async (rawPath: string) => {
    const path = normalizeRuleFilePath(rawPath);
    if (!path) return;
    setActionError(null);
    try {
      setRuleFilePath(path);
      const parsed = await replacementBridge.importRules(path);
      const unique = uniqueRows(parsed.rules, replacementRuleKey);
      setRules(unique);
      setWarnings(parsed.parse_warnings);
      const validation = await replacementBridge.validateRules(unique);
      setIssues(validation.issues);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };
  importRulesRef.current = importRulesFromPath;

  const handleChooseRuleFile = async () => {
    setActionError(null);
    try {
      const dialogResult = await dialogsBridge.chooseReplacementRulesFile(
        ruleFilePath || undefined,
      );
      if (!dialogResult.path) return;
      await importRulesFromPath(dialogResult.path);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const handleExecute = async () => {
    setActionError(null);
    setArtifacts(null);
    setNotice(null);
    // Drop the previous report so the modal trigger disappears until
    // the new run completes — matches the spec ("cleared on next
    // replacement").
    setReport(null);
    setReportError(null);
    setReportOpen(false);
    try {
      const requestId = `replace-${Date.now().toString(36)}`;
      const { task_id } = await replacementBridge.startTask(
        requestId,
        rules,
        inputFolder,
        outputFolder,
        replaceOriginals,
        normalizeRuleFilePath(ruleFilePath) || undefined,
      );
      setActiveTaskId("replacement", task_id);
      // The next launch pre-fills from settings, so they must hold the folders of the latest run.
      const settingsStore = useSettingsStore.getState();
      settingsStore.updateField("replacement", "input_folder", inputFolder);
      settingsStore.updateField("replacement", "output_folder", outputFolder);
      void settingsStore.saveNow("replacement");
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const handleStop = async () => {
    if (!activeTaskId) return;
    setActionError(null);
    try {
      await replacementBridge.stopTask(activeTaskId);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const copyArtifactPath = (path: string): void => {
    void navigator.clipboard
      .writeText(path)
      .then(() => setNotice(messages.common.copyPathDone))
      .catch((error) => setNotice(String(error)));
  };

  // ``snapshot.status`` falls back to ``"pending"`` when no task has
  // ever run for this kind (the snapshot store has no record yet).
  // Treating that as in-flight would lock the Execute button on cold
  // start. Anchor the predicate on ``activeTaskId`` first: no active
  // id means nothing is in flight regardless of the placeholder
  // status, and only an active id with a non-terminal status counts
  // as actually running.
  const isRunning =
    activeTaskId !== null &&
    (snapshot.status === "running" || snapshot.status === "pending");
  const total = snapshot.progress.total;
  const completed = snapshot.progress.completed;
  const failed = snapshot.progress.failed;
  // Floor (not round) so near-finished runs like 400/402 stay at 99%
  // instead of misleadingly showing 100% before all subtasks settle.
  const settled = completed;
  const percent = total > 0 ? Math.floor((settled / total) * 100) : 0;
  const ruleProgress = isRunning ? snapshot.ruleProgress : null;
  const overallPercent =
    snapshot.status === "completed"
      ? 100
      : ruleProgress && ruleProgress.file_total > 0 && ruleProgress.rule_total > 0
        ? Math.floor(
            ((ruleProgress.file_index - 1 + ruleProgress.rule_position / ruleProgress.rule_total) /
              ruleProgress.file_total) *
              100,
          )
        : percent;

  return (
    <>
      <ToolLayout
        title={text.title}
        help={text.sub}
        error={actionError ?? reportError}
        status={
          notice ??
          (activeTaskId && !isRunning ? messages.status[snapshot.status] : null)
        }
        options={
          <>
            <OptionGroup title={messages.generalTools.sections.files} fields>
              <FolderPickerRow
                label={text.inputFolder}
                value={inputFolder}
                variant="input"
                onChange={setInputFolder}
                historyKey="general_tools:batch_replacement:input_folder"
              />
              {replaceOriginals ? null : (
                <FolderPickerRow
                  label={text.outputFolder}
                  value={outputFolder}
                  variant="output"
                  onChange={setOutputFolder}
                  historyKey="general_tools:batch_replacement:output_folder"
                  help={text.outputFolderHelp}
                />
              )}
              <ToggleSwitch
                label={text.replaceOriginals}
                checked={replaceOriginals}
                onChange={setReplaceOriginals}
                help={text.replaceOriginalsHelp}
              />
            </OptionGroup>
            <OptionGroup title={text.rulesLabel} help={text.ruleFormats} fields>
              <FileField
                label={text.ruleFile}
                value={ruleFilePath}
                onChange={setRuleFilePath}
                chooseLabel={text.chooseRuleFile}
                onChoose={() => void handleChooseRuleFile()}
              />
              <OptionRow
                icon={<Download size={16} />}
                label={text.importRules}
                disabled={!normalizeRuleFilePath(ruleFilePath)}
                onClick={() => void importRulesFromPath(ruleFilePath)}
              />
            </OptionGroup>
            {activeTaskId ? (
              <ToolResults
                text={text}
                folder={artifacts?.output_folder ?? ""}
                files={artifacts?.output_files ?? []}
                report={report ? { label: text.viewReport, onClick: () => setReportOpen(true) } : undefined}
              >
                <div className={toolStyles.fact}>
                  <span>{text.processedFiles}</span>
                  <span>{NUM.format(completed)} / {NUM.format(total)}</span>
                </div>
                {failed > 0 || snapshot.failures.length > 0 ? (
                  <div className={toolStyles.fact}>
                    <span>{text.failedFiles}</span>
                    <span className={toolStyles.bad}>{NUM.format(failed)}</span>
                  </div>
                ) : null}
                {snapshot.failures.length > 0 ? (
                  <OptionRow
                    icon={<TriangleAlert size={16} />}
                    label={`${failedModalMessages.triggerPrefix}${snapshot.failures.length}${failedModalMessages.triggerSuffix}`}
                    opens
                    onClick={() => setFailedModalOpen(true)}
                  />
                ) : null}
                {artifacts ? (
                  <>
                    <div className={toolStyles.fact}>
                      <span>{text.totalReplacements}</span>
                      <span>{NUM.format(artifacts.total_replacements)}</span>
                    </div>
                    <OptionRow
                      icon={<Files size={16} />}
                      label={text.outputFiles}
                      value={NUM.format(artifacts.output_files.length)}
                      expanded={filesOpen}
                      onClick={() => setFilesOpen((open) => !open)}
                    />
                    {filesOpen ? (
                      <ul className={styles.fileList}>
                        {artifacts.output_files.map((path) => (
                          <li key={path}>
                            <CompactPath
                              value={path}
                              displayMode="filename"
                              copyLabel={messages.common.copyPath}
                              onCopy={copyArtifactPath}
                            />
                          </li>
                        ))}
                        {artifacts.statistics_json_path ? (
                          <li>
                            {text.statisticsFile}{" "}
                            <CompactPath
                              value={artifacts.statistics_json_path}
                              displayMode="filename"
                              copyLabel={messages.common.copyPath}
                              onCopy={copyArtifactPath}
                            />
                          </li>
                        ) : null}
                      </ul>
                    ) : null}
                  </>
                ) : null}
              </ToolResults>
            ) : null}
          </>
        }
        actions={
          <>
            <Button variant="quiet" onClick={handleStop} disabled={!isRunning || !activeTaskId}>
              {text.stop}
            </Button>
            <Button onClick={handleExecute} disabled={isRunning || rules.length === 0 || !inputFolder}>
              {text.execute}
            </Button>
          </>
        }
      >
        {isRunning ? (
          <div className={styles.running}>
            <ToolProgress percent={overallPercent} />
            {ruleProgress ? (
              <div className={styles.currentRule}>
                <span>
                  {format(text.currentRule, {
                    file: NUM.format(ruleProgress.file_index),
                    files: NUM.format(ruleProgress.file_total),
                  })}
                </span>
                <span className={styles.currentRuleText}>{ruleProgress.src} → {ruleProgress.dst}</span>
                <span>{NUM.format(ruleProgress.rule_position)} / {NUM.format(ruleProgress.rule_total)}</span>
              </div>
            ) : null}
          </div>
        ) : null}
        {rules.length === 0 ? (
          <ToolEmpty>{text.noRules}</ToolEmpty>
        ) : (
          <>
            <RuleToolbar
              query={searchQuery}
              onQueryChange={setSearchQuery}
              summary={format(text.ruleCount, { n: NUM.format(rules.length) })}
            />
            {warnings.length > 0 || issues.length > 0 ? (
              <div className={styles.problems}>
                {warnings.slice(0, MESSAGE_LIST_LIMIT).map((w, i) => (
                  <div key={i}>line {w.line_number}: {w.message}</div>
                ))}
                {issues.slice(0, MESSAGE_LIST_LIMIT).map((issue, i) => (
                  <div key={`issue-${i}`} className={toolStyles.warning}>
                    <code>{issue.code}</code> · rule #{issue.rule_index}: {issue.message}
                  </div>
                ))}
              </div>
            ) : null}
            <div className={styles.rules}>{ruleTable}</div>
          </>
        )}
      </ToolLayout>

      {failedModalOpen ? (
        <FailedSubtasksModal
          failures={snapshot.failures}
          onClose={() => setFailedModalOpen(false)}
        />
      ) : null}

      {reportOpen && report ? (
        <BatchReplacementReportModal
          report={report}
          onClose={() => setReportOpen(false)}
        />
      ) : null}
    </>
  );
}

function replacementColumns(
  messages: ReturnType<typeof useMessages>,
  updateRule: (index: number, patch: Partial<ReplacementRule>) => void,
): RuleTableColumn<ReplacementRule>[] {
  const labels = messages.batchReplacementHeaders;
  return [
    {
      key: "src",
      label: labels.src,
      width: "1.5fr",
      render: (rule) => <span>{rule.src}</span>,
      edit: {
        getValue: (rule) => rule.src,
        onCommit: (idx, value) => updateRule(idx, { src: value }),
      },
    },
    {
      key: "dst",
      label: labels.dst,
      width: "1.5fr",
      render: (rule) => <span>{rule.dst}</span>,
      edit: {
        getValue: (rule) => rule.dst,
        onCommit: (idx, value) => updateRule(idx, { dst: value }),
      },
    },
    {
      key: "regex",
      label: labels.regex,
      width: "56px",
      align: "center",
      render: (rule, index) => (
        <RuleFlag
          label={labels.regex}
          on={rule.regex}
          onToggle={() => updateRule(index, { regex: !rule.regex })}
        >
          .*
        </RuleFlag>
      ),
    },
    {
      key: "case_sensitive",
      label: labels.caseSensitive,
      width: "88px",
      align: "center",
      render: (rule, index) => (
        <RuleFlag
          label={labels.caseSensitive}
          on={rule.case_sensitive}
          onToggle={() => updateRule(index, { case_sensitive: !rule.case_sensitive })}
        >
          Aa
        </RuleFlag>
      ),
    },
  ];
}

function RuleFlag({ label, on, onToggle, children }: {
  label: string;
  on: boolean;
  onToggle: () => void;
  children: string;
}) {
  return (
    <button
      type="button"
      className={`${styles.flag} ${on ? styles.flagOn : ""}`.trim()}
      title={label}
      aria-label={label}
      aria-pressed={on}
      onClick={(event) => {
        event.stopPropagation();
        onToggle();
      }}
    >
      {children}
    </button>
  );
}
