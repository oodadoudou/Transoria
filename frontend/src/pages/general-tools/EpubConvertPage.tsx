import { useEffect, useState } from "react";

import {
  BridgeError,
  dialogsBridge,
  epubConvertBridge,
  type EpubConvertAction,
  type EpubConvertArtifacts,
  type EpubConvertOptions,
  type EpubConvertPlan,
  type EpubConvertReport,
} from "@/bridge";
import { Segmented } from "@/components/Segmented";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { CompactPath } from "@/components/CompactPath";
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
import { OptionGroup } from "@/components/Options";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, ToolEmpty, ToolLayout, ToolProgress, ToolStats, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";

const NUM = new Intl.NumberFormat("en");
const MODE_SESSION_KEY = "transoria.generalTools.epubConvert.mode";
const INPUT_LOCAL_KEY = "transoria.generalTools.epubConvert.inputPath";
const OPTIONS_SESSION_KEY = "transoria.generalTools.epubConvert.options";
const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "stopped",
]);

function defaultOptions(): EpubConvertOptions {
  return {
    output_dir: "",
    recursive: true,
  };
}

export function EpubConvertPage() {
  const messages = useMessages();
  const text = messages.epubConvertTool;
  const sections = messages.generalTools.sections;
  const [mode, setMode] = useSessionState<"file" | "folder">(
    MODE_SESSION_KEY,
    "folder",
  );
  const [inputPath, setInputPath] = useLocalState(INPUT_LOCAL_KEY, "");
  const [options, setOptions] = useSessionState<EpubConvertOptions>(
    OPTIONS_SESSION_KEY,
    defaultOptions(),
  );
  const [plan, setPlan] = useState<EpubConvertPlan | null>(null);
  const [actions, setActions] = useState<EpubConvertAction[]>([]);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [artifacts, setArtifacts] = useState<EpubConvertArtifacts | null>(null);
  const [report, setReport] = useState<EpubConvertReport | null>(null);
  const [showReport, setShowReport] = useState(false);
  const snapshot = useRunSnapshot("epub_convert");
  usePollRunSnapshot("epub_convert");
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const activeTaskId = useRuntimeStore(
    (state) => state.epub_convert.activeTaskId,
  );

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
        const result = await epubConvertBridge.readArtifacts(activeTaskId);
        if (!cancelled) setArtifacts(result);
      } catch (error) {
        if (BridgeError.isBridgeError(error) && !cancelled) {
          setActionError(error);
        }
      }
      try {
        const result = await epubConvertBridge.readReport(activeTaskId);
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
  const isRunning =
    activeTaskId !== null &&
    (snapshot.status === "running" || snapshot.status === "pending");
  const settled = snapshot.progress.completed;
  const percent =
    snapshot.progress.total > 0
      ? Math.floor((settled / snapshot.progress.total) * 100)
      : 0;
  const canExecute =
    Boolean(inputPath) && !isRunning && (mode === "file" || selectedCount > 0);
  const stage = isRunning
    ? "progress"
    : artifacts
      ? "result"
      : mode === "folder"
        ? "preview"
        : activeTaskId
          ? "progress"
          : "idle";

  const clearPreviewState = () => {
    setPlan(null);
    setActions([]);
    setActionError(null);
    setArtifacts(null);
    setReport(null);
    setShowReport(false);
  };

  const handleModeChange = (nextMode: "file" | "folder") => {
    if (nextMode === mode) return;
    setMode(nextMode);
    clearPreviewState();
  };

  const handleInputPathChange = (nextPath: string) => {
    setInputPath(nextPath);
    clearPreviewState();
  };

  const handleChooseFile = async () => {
    try {
      const result = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (result.path) {
        setMode("file");
        handleInputPathChange(result.path);
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handlePreview = async () => {
    setActionError(null);
    setArtifacts(null);
    setReport(null);
    setShowReport(false);
    try {
      const next = await epubConvertBridge.preview(inputPath, mode, {
        ...options,
      });
      setPlan(next);
      setActions(next.actions);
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
      let executionActions = actions;
      if (mode === "file") {
        const next = await epubConvertBridge.preview(inputPath, mode, {
          ...options,
        });
        executionActions = next.actions;
        setPlan(next);
        setActions(next.actions);
      }
      const requestId = `epub-convert-${Date.now().toString(36)}`;
      const { task_id } = await epubConvertBridge.startTask(
        requestId,
        inputPath,
        mode,
        { ...options },
        executionActions,
      );
      setActiveTaskId("epub_convert", task_id);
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
      await epubConvertBridge.stopTask(activeTaskId);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const patchAction = (id: string, patch: Partial<EpubConvertAction>) => {
    setActions((prev) =>
      prev.map((action) =>
        action.id === id ? { ...action, ...patch } : action,
      ),
    );
  };

  return (
    <ToolLayout
      title={text.title}
      help={text.sub}
      error={actionError}
      status={stage === "progress" || stage === "result" ? messages.status[snapshot.status] : null}
      options={
        <>
          <OptionGroup title={sections.source} fields>
            <Segmented<"folder" | "file">
              options={[
                { id: "folder", label: text.folderMode },
                { id: "file", label: text.fileMode },
              ]}
              value={mode}
              onChange={(next) => handleModeChange(next)}
            />
            {mode === "folder" ? (
              <>
                <FolderPickerRow
                  label={text.inputFolder}
                  value={inputPath}
                  variant="input"
                  onChange={handleInputPathChange}
                  historyKey="general_tools:epub_convert:input_folder"
                />
                <ToggleSwitch
                  label={text.recursive}
                  checked={options.recursive}
                  onChange={(recursive) => setOptions((prev) => ({ ...prev, recursive }))}
                />
              </>
            ) : (
              <FileField
                label={text.epubsFound}
                value={inputPath}
                onChange={handleInputPathChange}
                chooseLabel={text.chooseFile}
                onChoose={() => void handleChooseFile()}
              />
            )}
          </OptionGroup>
          <OptionGroup title={sections.output} fields>
            <FolderPickerRow
              label={text.outputFolder}
              value={options.output_dir}
              variant="output"
              onChange={(output_dir) => setOptions((prev) => ({ ...prev, output_dir }))}
              historyKey="general_tools:epub_convert:output_folder"
              help={text.outputHint}
            />
          </OptionGroup>
          {stage === "result" && artifacts ? (
            <ToolResults
              text={text}
              folder={artifacts.output_folder}
              files={artifacts.output_files}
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
          {mode === "folder" ? (
            <Button variant="quiet" onClick={handlePreview} disabled={!inputPath || isRunning}>
              {text.scan}
            </Button>
          ) : null}
          <Button onClick={handleExecute} disabled={!canExecute}>
            {text.execute}
          </Button>
        </>
      }
    >
      {stage === "idle" || (stage === "preview" && !plan) ? <ToolEmpty>{text.noPlan}</ToolEmpty> : null}

      {stage === "preview" && plan ? (
        <>
          <ToolStats
            items={[
              { label: text.epubsFound, value: NUM.format(plan.totals.epub_files) },
              { label: text.selectedCount, value: `${NUM.format(selectedCount)} / ${NUM.format(actions.length)}` },
            ]}
          />
          {actions.length > 0 ? (
            <div className={toolStyles.tableWrap}>
              <table className={toolStyles.table}>
                <thead>
                  <tr>
                    <th className={toolStyles.check} aria-label={text.select} />
                    <th>{text.source}</th>
                    <th>{text.output}</th>
                  </tr>
                </thead>
                <tbody>
                  {actions.map((action) => (
                    <tr key={action.id}>
                      <td className={toolStyles.check}>
                        <input
                          type="checkbox"
                          aria-label={text.select}
                          checked={action.selected}
                          onChange={(event) => patchAction(action.id, { selected: event.target.checked })}
                        />
                      </td>
                      <td>
                        <CompactPath value={action.source_path} displayMode="filename" copyLabel={messages.common.copyPath} />
                      </td>
                      <td className={toolStyles.muted}>
                        <CompactPath value={action.output_path} displayMode="filename" copyLabel={messages.common.copyPath} />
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
              { label: text.processedFiles, value: `${NUM.format(settled)} / ${NUM.format(snapshot.progress.total)}` },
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
              { label: text.convertedCount, value: NUM.format(artifacts.converted_count) },
              { label: text.failedFiles, value: NUM.format(artifacts.failed_count) },
              { label: text.outputFiles, value: NUM.format(artifacts.output_files.length) },
            ]}
          />
          {showReport && report ? (
            <div className={toolStyles.tableWrap}>
              <table className={toolStyles.table}>
                <thead>
                  <tr>
                    <th>{text.source}</th>
                    <th>{text.output}</th>
                    <th>{text.segments}</th>
                    <th>{text.characters}</th>
                    <th>{text.documents}</th>
                    <th>{text.result}</th>
                  </tr>
                </thead>
                <tbody>
                  {report.results.map((row) => (
                    <tr key={row.action_id}>
                      <td>
                        <CompactPath value={row.source_path} displayMode="filename" copyLabel={messages.common.copyPath} />
                      </td>
                      <td className={toolStyles.muted}>
                        <CompactPath value={row.output_path} displayMode="filename" copyLabel={messages.common.copyPath} />
                      </td>
                      <td className={toolStyles.number}>{NUM.format(row.segments_written)}</td>
                      <td className={toolStyles.number}>{NUM.format(row.characters_written)}</td>
                      <td className={toolStyles.number}>{NUM.format(row.spine_documents)}</td>
                      <td>{row.status === "converted" ? text.converted : row.error}</td>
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
