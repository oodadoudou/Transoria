import { useEffect, useState } from "react";

import {
  BridgeError,
  epubMergeBridge,
  type EpubMergeAction,
  type EpubMergeArtifacts,
  type EpubMergeOptions,
  type EpubMergePlan,
  type EpubMergeReport,
} from "@/bridge";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { CompactPath } from "@/components/CompactPath";
import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/Button";
import { useMessages } from "@/locales";
import {
  hasShownCleanCompletionToast,
  markCleanCompletionToastShown,
  usePollRunSnapshot,
  useRunSnapshot,
  useRuntimeStore,
} from "@/store/useRuntimeStore";
import { useToastStore } from "@/store/useToastStore";
import { useLocalState } from "@/utils/localState";
import { useSessionState } from "@/utils/sessionState";
import { Field } from "@/components/Field";
import { OptionGroup } from "@/components/Options";
import { Segmented } from "@/components/Segmented";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { GripVertical } from "lucide-react";
import { Outcome, ToolEmpty, ToolLayout, ToolProgress, ToolStats, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";
import styles from "./EpubMergePage.module.css";

const NUM = new Intl.NumberFormat("en");
const INPUT_DIR_LOCAL_KEY = "transoria.generalTools.epubMerge.inputDir";
const OUTPUT_DIR_LOCAL_KEY = "transoria.generalTools.epubMerge.outputDir";
const OUTPUT_FILENAME_SESSION_KEY =
  "transoria.generalTools.epubMerge.outputFilename";
const OPTIONS_SESSION_KEY = "transoria.generalTools.epubMerge.options";
const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "stopped",
]);

function defaultOptions(): EpubMergeOptions {
  return {
    output_path: "",
    output_format: "epub",
    quality: 60,
    max_size: 1600,
    keep_original_images: false,
    smart_cover: true,
    recursive: true,
  };
}

export function EpubMergePage() {
  const messages = useMessages();
  const text = messages.epubMergeTool;
  const sections = messages.generalTools.sections;
  const [inputDir, setInputDir] = useLocalState(INPUT_DIR_LOCAL_KEY, "");
  const [outputDir, setOutputDir] = useLocalState(OUTPUT_DIR_LOCAL_KEY, "");
  const [outputFilename, setOutputFilename] = useSessionState(
    OUTPUT_FILENAME_SESSION_KEY,
    text.defaultOutputFilename,
  );
  const [options, setOptions] = useSessionState<EpubMergeOptions>(
    OPTIONS_SESSION_KEY,
    defaultOptions(),
  );
  const [plan, setPlan] = useState<EpubMergePlan | null>(null);
  const [actions, setActions] = useState<EpubMergeAction[]>([]);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [artifacts, setArtifacts] = useState<EpubMergeArtifacts | null>(null);
  const [report, setReport] = useState<EpubMergeReport | null>(null);
  const [showReport, setShowReport] = useState(false);
  const [draggingActionId, setDraggingActionId] = useState<string | null>(null);
  const snapshot = useRunSnapshot("epub_merge");
  usePollRunSnapshot("epub_merge");
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const activeTaskId = useRuntimeStore((state) => state.epub_merge.activeTaskId);
  const outputFormat: "epub" | "txt" =
    options.output_format === "txt" ? "txt" : "epub";

  useEffect(() => {
    setOutputFilename((prev) => prev || text.defaultOutputFilename);
  }, [text.defaultOutputFilename]);

  useEffect(() => {
    setOutputFilename((prev) =>
      withOutputExtension(
        prev || text.defaultOutputFilename,
        outputFormat,
        text.defaultOutputFilename,
      ),
    );
  }, [outputFormat, setOutputFilename, text.defaultOutputFilename]);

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

  useEffect(() => {
    if (!activeTaskId || !TERMINAL.has(snapshot.status)) return;
    let cancelled = false;
    void (async () => {
      try {
        const result = await epubMergeBridge.readArtifacts(activeTaskId);
        if (!cancelled) setArtifacts(result);
      } catch (error) {
        if (BridgeError.isBridgeError(error) && !cancelled) {
          setActionError(error);
        }
      }
      try {
        const result = await epubMergeBridge.readReport(activeTaskId);
        if (!cancelled) setReport(result);
      } catch (error) {
        if (
          BridgeError.isBridgeError(error) &&
          error.code !== "bridge.not_found" &&
          !cancelled
        ) {
          setActionError(error);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTaskId, snapshot.status]);

  const selectedCount = actions.filter((action) => action.selected).length;
  const structureIssueCount = actions.filter(
    (action) => action.structure_check && action.structure_check.status !== "ok",
  ).length;
  const isRunning =
    activeTaskId !== null &&
    (snapshot.status === "running" || snapshot.status === "pending");
  const settled = snapshot.progress.completed;
  const percent =
    snapshot.progress.total > 0
      ? Math.floor((settled / snapshot.progress.total) * 100)
      : 0;
  const stage = isRunning
    ? "progress"
    : artifacts
      ? "result"
      : plan
        ? "preview"
        : "idle";

  const handlePreview = async () => {
    setActionError(null);
    setArtifacts(null);
    setReport(null);
    setShowReport(false);
    try {
      const requestedOutput = composeOutputPath(
        outputDir,
        outputFilename,
        inputDir,
      );
      const previewOptions = {
        ...options,
        output_format: outputFormat,
        output_path: requestedOutput,
      };
      const next = await epubMergeBridge.preview(inputDir, previewOptions);
      const outputParts = splitOutputPath(next.output_path);
      setPlan(next);
      setActions(next.actions);
      setOutputDir((prev) => prev || outputParts.dir);
      setOutputFilename((prev) => prev || outputParts.name);
      setOptions((prev) => ({ ...prev, output_path: next.output_path }));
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
    setReport(null);
    setShowReport(false);
    try {
      const requestId = `epub-merge-${Date.now().toString(36)}`;
      const outputPath =
        composeOutputPath(outputDir, outputFilename, inputDir) ||
        plan?.output_path ||
        "";
      const executeOptions = {
        ...options,
        output_format: outputFormat,
        output_path: outputPath,
      };
      const { task_id } = await epubMergeBridge.startTask(
        requestId,
        inputDir,
        outputPath,
        executeOptions,
        actions,
      );
      setActiveTaskId("epub_merge", task_id);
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
      await epubMergeBridge.stopTask(activeTaskId);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const patchAction = (id: string, patch: Partial<EpubMergeAction>) => {
    setActions((prev) =>
      prev.map((action) =>
        action.id === id ? { ...action, ...patch } : action,
      ),
    );
  };

  const moveActionToOrder = (index: number, rawOrder: string) => {
    const order = Number.parseInt(rawOrder, 10);
    if (!Number.isFinite(order)) return;
    setActions((prev) => {
      const next = [...prev];
      const target = Math.min(Math.max(order - 1, 0), next.length - 1);
      if (target < 0 || target >= next.length) return prev;
      if (target === index) return prev;
      const [moved] = next.splice(index, 1);
      next.splice(target, 0, moved);
      return next.map((action, order) => ({ ...action, order }));
    });
  };

  const moveActionByDrag = (
    sourceId: string,
    targetId: string,
    insertAfter: boolean,
  ) => {
    if (sourceId === targetId) return;
    setActions((prev) => {
      const sourceIndex = prev.findIndex((action) => action.id === sourceId);
      const targetIndex = prev.findIndex((action) => action.id === targetId);
      if (sourceIndex < 0 || targetIndex < 0) return prev;
      const next = [...prev];
      const [moved] = next.splice(sourceIndex, 1);
      const adjustedTarget =
        sourceIndex < targetIndex ? targetIndex - 1 : targetIndex;
      const insertIndex = adjustedTarget + (insertAfter ? 1 : 0);
      next.splice(insertIndex, 0, moved);
      return next.map((action, order) => ({ ...action, order }));
    });
  };

  return (
    <ToolLayout
      title={text.title}
      help={text.sub}
      error={actionError}
      status={
        stage === "progress" ? (
          messages.status[snapshot.status]
        ) : stage === "result" && report ? (
          <Outcome status={report.outcome} text={text} />
        ) : plan ? (
          <CompactPath
            value={composeOutputPath(outputDir, outputFilename, inputDir) || plan.output_path}
            copyLabel={messages.common.copyPath}
          />
        ) : null
      }
      options={
        <>
          <OptionGroup title={sections.source} fields>
            <FolderPickerRow
              label={text.inputFolder}
              value={inputDir}
              variant="input"
              onChange={setInputDir}
              historyKey="general_tools:epub_merge:input_folder"
            />
            <ToggleSwitch
              label={text.recursive}
              checked={options.recursive}
              onChange={(recursive) => setOptions((prev) => ({ ...prev, recursive }))}
            />
          </OptionGroup>
          <OptionGroup title={sections.merge} fields>
            <div className={toolStyles.line}>
              <span>{text.outputFormat}</span>
              <Segmented<"epub" | "txt">
                options={[
                  { id: "epub", label: text.outputFormatEpub },
                  { id: "txt", label: text.outputFormatTxt },
                ]}
                value={outputFormat}
                onChange={(output_format) => setOptions((prev) => ({ ...prev, output_format }))}
              />
            </div>
            {outputFormat === "epub" ? (
              <>
                <ToggleSwitch
                  label={text.smartCover}
                  checked={options.smart_cover}
                  onChange={(smart_cover) => setOptions((prev) => ({ ...prev, smart_cover }))}
                />
                <ToggleSwitch
                  label={text.keepOriginalImages}
                  checked={options.keep_original_images}
                  onChange={(keep_original_images) => setOptions((prev) => ({ ...prev, keep_original_images }))}
                />
              </>
            ) : null}
          </OptionGroup>
          <OptionGroup title={sections.output} fields>
            <FolderPickerRow
              label={text.outputFolder}
              value={outputDir}
              variant="output"
              onChange={setOutputDir}
              historyKey="general_tools:epub_merge:output_folder"
              help={text.outputFolderHint}
            />
            <Field label={text.outputFilename} help={text.outputFilenameHint}>
              <input
                type="text"
                value={outputFilename}
                onChange={(event) => setOutputFilename(event.target.value)}
              />
            </Field>
          </OptionGroup>
          {stage === "result" && artifacts ? (
            <ToolResults
              text={text}
              folder={artifacts.output_folder}
              files={artifacts.output_files}
              reveal={text.revealOutput}
              report={report ? {
                label: showReport ? text.hideReport : text.viewReport,
                onClick: () => setShowReport((open) => !open),
              } : undefined}
            />
          ) : null}
        </>
      }
      actions={
        <>
          <Button variant="quiet" onClick={handleStop} disabled={!isRunning}>
            {text.stop}
          </Button>
          <Button variant="quiet" onClick={handlePreview} disabled={!inputDir || isRunning}>
            {text.scan}
          </Button>
          <Button onClick={handleExecute} disabled={!plan || selectedCount < 1 || isRunning}>
            {text.execute}
          </Button>
        </>
      }
    >
      {stage === "idle" ? <ToolEmpty>{text.noPlan}</ToolEmpty> : null}

      {stage === "preview" && plan ? (
        <>
          <ToolStats
            items={[
              { label: text.epubsFound, value: NUM.format(plan.totals.epub_files) },
              { label: text.txtFound, value: NUM.format(plan.totals.txt_files ?? 0) },
              { label: text.selectedCount, value: `${NUM.format(selectedCount)} / ${NUM.format(actions.length)}` },
              { label: text.structure, value: NUM.format(structureIssueCount) },
            ]}
          />
          {actions.length > 0 ? (
            <div className={toolStyles.tableWrap}>
              <table className={toolStyles.table}>
                <thead>
                  <tr>
                    <th className={toolStyles.check} aria-label={text.select} />
                    <th className={styles.orderCell}>
                      <span className={styles.orderHead}>{text.order}<HelpTip>{text.orderHint}</HelpTip></span>
                    </th>
                    <th>{text.source}</th>
                    <th>{text.size}</th>
                    <th>{text.structure}</th>
                  </tr>
                </thead>
                <tbody>
                  {actions.map((action, index) => (
                    <tr
                      key={action.id}
                      className={draggingActionId === action.id ? styles.dragging : undefined}
                      onDragOver={(event) => {
                        if (!draggingActionId || isRunning) return;
                        event.preventDefault();
                        event.dataTransfer.dropEffect = "move";
                      }}
                      onDrop={(event) => {
                        if (!draggingActionId || isRunning) return;
                        event.preventDefault();
                        const rect = event.currentTarget.getBoundingClientRect();
                        const insertAfter = event.clientY > rect.top + rect.height / 2;
                        moveActionByDrag(draggingActionId, action.id, insertAfter);
                        setDraggingActionId(null);
                      }}
                    >
                      <td className={toolStyles.check}>
                        <input
                          type="checkbox"
                          aria-label={text.select}
                          checked={action.selected}
                          onChange={(event) => patchAction(action.id, { selected: event.target.checked })}
                        />
                      </td>
                      <td className={styles.orderCell}>
                        <div className={styles.order}>
                          <button
                            type="button"
                            className={styles.dragHandle}
                            draggable={!isRunning}
                            disabled={isRunning}
                            onDragStart={(event) => {
                              setDraggingActionId(action.id);
                              event.dataTransfer.effectAllowed = "move";
                              event.dataTransfer.setData("text/plain", action.id);
                            }}
                            onDragEnd={() => setDraggingActionId(null)}
                            aria-label={`${text.order} ${index + 1}`}
                          >
                            <GripVertical size={14} aria-hidden />
                          </button>
                          <input
                            className={styles.orderInput}
                            type="number"
                            min={1}
                            max={actions.length}
                            value={index + 1}
                            onFocus={(event) => event.currentTarget.select()}
                            onChange={(event) => moveActionToOrder(index, event.target.value)}
                            disabled={isRunning}
                            aria-label={`${text.order} ${index + 1}`}
                          />
                        </div>
                      </td>
                      <td>
                        <CompactPath value={action.source_path} displayMode="filename" copyLabel={messages.common.copyPath} />
                      </td>
                      <td className={toolStyles.number}>{formatBytes(action.size_bytes)}</td>
                      <td>
                        {action.structure_check ? <Outcome status={action.structure_check.status} text={text} /> : "-"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <ToolEmpty>{text.noActions}</ToolEmpty>
          )}
        </>
      ) : null}

      {stage === "progress" ? (
        <>
          <ToolStats
            items={[
              { label: text.processedFiles, value: NUM.format(snapshot.progress.completed) },
              { label: text.failedFiles, value: NUM.format(snapshot.progress.failed) },
            ]}
          />
          <ToolProgress percent={percent} />
        </>
      ) : null}

      {stage === "result" && artifacts ? (
        <>
          <ToolStats
            items={[
              { label: text.mergedCount, value: NUM.format(artifacts.merged_count) },
              { label: text.outputFiles, value: NUM.format(artifacts.output_files.length) },
            ]}
          />
          {showReport && report ? (
            <div className={toolStyles.tableWrap}>
              <table className={toolStyles.table}>
                <thead>
                  <tr>
                    <th>{text.source}</th>
                    <th>{text.result}</th>
                    <th>{text.chapters}</th>
                    <th>{text.resources}</th>
                    <th>{text.fonts}</th>
                    <th>{text.warnings}</th>
                  </tr>
                </thead>
                <tbody>
                  {report.result.processed_files.map((row) => (
                    <tr key={row.source_path}>
                      <td>
                        <CompactPath value={row.source_path} displayMode="filename" copyLabel={messages.common.copyPath} />
                      </td>
                      <td>{row.status}</td>
                      <td className={toolStyles.number}>{NUM.format(row.chapters)}</td>
                      <td className={toolStyles.number}>{NUM.format(row.resources)}</td>
                      <td className={toolStyles.number}>{NUM.format(row.fonts_removed)}</td>
                      <td>{row.warnings.join("\n") || "-"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <OutputFiles files={artifacts.output_files} />
          )}
        </>
      ) : null}
    </ToolLayout>
  );
}

function formatBytes(value: number) {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

function composeOutputPath(folder: string, filename: string, fallbackFolder: string) {
  const name = filename.trim();
  if (!name) return "";
  const dir = (folder.trim() || fallbackFolder.trim()).replace(/[\\/]+$/, "");
  if (!dir) return name;
  const separator = dir.includes("\\") && !dir.includes("/") ? "\\" : "/";
  return `${dir}${separator}${name}`;
}

function splitOutputPath(path: string) {
  const slash = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  if (slash < 0) return { dir: "", name: path };
  return {
    dir: path.slice(0, slash),
    name: path.slice(slash + 1),
  };
}

function withOutputExtension(
  filename: string,
  format: "epub" | "txt",
  defaultFilename = "merged.epub",
) {
  const clean = filename.trim();
  const suffix = `.${format}`;
  if (!clean) return defaultFilename.replace(/\.(epub|txt)$/i, suffix);
  return clean.replace(/\.(epub|txt)$/i, suffix) || clean;
}
