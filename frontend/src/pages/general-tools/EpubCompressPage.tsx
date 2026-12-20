import { useEffect, useState } from "react";

import {
  BridgeError,
  dialogsBridge,
  epubCompressBridge,
  type EpubCompressAction,
  type EpubCompressArtifacts,
  type EpubCompressOptions,
  type EpubCompressPlan,
  type EpubCompressReport,
} from "@/bridge";
import { Button } from "@/components/Button";
import { Segmented } from "@/components/Segmented";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { CompactPath } from "@/components/CompactPath";
import { epubCompressDefaultSuffixes, useMessages } from "@/locales";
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
import { Select } from "@/components/Select";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, Outcome, ToolEmpty, ToolLayout, ToolProgress, ToolStats, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";

const NUM = new Intl.NumberFormat("en");
const MODE_SESSION_KEY = "transoria.generalTools.epubCompress.mode";
const INPUT_LOCAL_KEY = "transoria.generalTools.epubCompress.inputPath";
const OPTIONS_SESSION_KEY = "transoria.generalTools.epubCompress.options";
const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "stopped",
]);

function defaultOptions(suffix: string): EpubCompressOptions {
  return {
    suffix,
    replace_original: false,
    preserve_first_cover: false,
    font_mode: "deduplicate",
    quality: 50,
    max_size: 1200,
    recursive: true,
  };
}

export function EpubCompressPage() {
  const messages = useMessages();
  const text = messages.epubCompressTool;
  const sections = messages.generalTools.sections;
  const [mode, setMode] = useSessionState<"file" | "folder">(
    MODE_SESSION_KEY,
    "folder",
  );
  const [inputPath, setInputPath] = useLocalState(INPUT_LOCAL_KEY, "");
  const [options, setOptions] = useSessionState<EpubCompressOptions>(
    OPTIONS_SESSION_KEY,
    defaultOptions(text.defaultSuffix),
  );
  const [plan, setPlan] = useState<EpubCompressPlan | null>(null);
  const [actions, setActions] = useState<EpubCompressAction[]>([]);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [artifacts, setArtifacts] = useState<EpubCompressArtifacts | null>(null);
  const [report, setReport] = useState<EpubCompressReport | null>(null);
  const [showReport, setShowReport] = useState(false);
  const snapshot = useRunSnapshot("epub_compress");
  usePollRunSnapshot("epub_compress");
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const activeTaskId = useRuntimeStore(
    (state) => state.epub_compress.activeTaskId,
  );

  useEffect(() => {
    setOptions((prev) => {
      if (prev.suffix && !epubCompressDefaultSuffixes.has(prev.suffix)) {
        return prev;
      }
      return prev.suffix === text.defaultSuffix
        ? prev
        : { ...prev, suffix: text.defaultSuffix };
    });
  }, [text.defaultSuffix]);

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
        const result = await epubCompressBridge.readArtifacts(activeTaskId);
        if (!cancelled) setArtifacts(result);
      } catch (error) {
        if (BridgeError.isBridgeError(error) && !cancelled) {
          setActionError(error);
        }
      }
      try {
        const result = await epubCompressBridge.readReport(activeTaskId);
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
    (action) => action.structure_check?.status !== "ok",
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
        : activeTaskId
          ? "progress"
          : "idle";

  const handleChooseFile = async () => {
    try {
      const result = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (result.path) {
        setMode("file");
        setInputPath(result.path);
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
    const requestOptions = normalizeOptions(options, text.defaultSuffix);
    setOptions(requestOptions);
    try {
      const next = await epubCompressBridge.preview(inputPath, mode, requestOptions);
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
    const requestOptions = normalizeOptions(options, text.defaultSuffix);
    setOptions(requestOptions);
    try {
      const requestId = `epub-compress-${Date.now().toString(36)}`;
      const { task_id } = await epubCompressBridge.startTask(
        requestId,
        inputPath,
        mode,
        requestOptions,
        actions,
      );
      setActiveTaskId("epub_compress", task_id);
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
      await epubCompressBridge.stopTask(activeTaskId);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const patchAction = (id: string, patch: Partial<EpubCompressAction>) => {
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
      status={
        stage === "progress"
          ? messages.status[snapshot.status]
          : stage === "result" && report
            ? <Outcome status={report.outcome} text={text} />
            : null
      }
      options={
        <>
          <OptionGroup title={sections.source} fields>
            <Segmented<"folder" | "file">
              options={[
                { id: "folder", label: text.folderMode },
                { id: "file", label: text.fileMode },
              ]}
              value={mode}
              onChange={(next) => setMode(next)}
            />
            {mode === "folder" ? (
              <FolderPickerRow
                label={text.inputFolder}
                value={inputPath}
                variant="input"
                onChange={setInputPath}
                historyKey="general_tools:epub_compress:input_folder"
              />
            ) : (
              <FileField
                label={text.epubsFound}
                value={inputPath}
                onChange={setInputPath}
                chooseLabel={text.chooseFile}
                onChoose={() => void handleChooseFile()}
              />
            )}
            <ToggleSwitch
              label={text.recursive}
              checked={options.recursive}
              disabled={mode === "file"}
              onChange={(recursive) => setOptions((prev) => ({ ...prev, recursive }))}
            />
          </OptionGroup>
          <OptionGroup title={sections.compress} fields>
            <div className={toolStyles.line}>
              <span>{text.fontMode}</span>
              <Select
                aria-label={text.fontMode}
                value={options.font_mode}
                onChange={(event) => setOptions((prev) => ({ ...prev, font_mode: event.target.value }))}
              >
                <option value="deduplicate">{text.fontModeDeduplicate}</option>
                <option value="remove">{text.fontModeRemove}</option>
              </Select>
            </div>
            <ToggleSwitch
              label={text.preserveCover}
              checked={options.preserve_first_cover}
              onChange={(checked) => setOptions((prev) => ({ ...prev, preserve_first_cover: checked }))}
            />
          </OptionGroup>
          <OptionGroup title={sections.output} fields>
            <ToggleSwitch
              label={text.replaceOriginal}
              checked={options.replace_original}
              onChange={(checked) => setOptions((prev) => ({ ...prev, replace_original: checked }))}
            />
            <label className={toolStyles.line}>
              <span>{text.suffix}</span>
              <input
                type="text"
                value={options.suffix}
                disabled={options.replace_original}
                onBlur={() => setOptions((prev) => normalizeOptions(prev, text.defaultSuffix))}
                onChange={(event) => setOptions((prev) => ({ ...prev, suffix: event.target.value }))}
              />
            </label>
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
          <Button variant="quiet" onClick={handlePreview} disabled={!inputPath || isRunning}>
            {text.scan}
          </Button>
          <Button onClick={handleExecute} disabled={!plan || selectedCount === 0 || isRunning}>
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
                    <th>{text.source}</th>
                    <th>{text.output}</th>
                    <th>{text.structure}</th>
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
                      <td><Outcome status={action.structure_check?.status ?? "failed"} text={text} /></td>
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
              { label: text.compressedCount, value: NUM.format(artifacts.compressed_count) },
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
                    <th>{text.saved}</th>
                    <th>{text.images}</th>
                    <th>{text.fonts}</th>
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
                      <td className={toolStyles.number}>{formatSaved(row.saved_bytes, row.saved_percent)}</td>
                      <td className={toolStyles.number}>{row.images_compressed}</td>
                      <td className={toolStyles.number}>{row.fonts_removed}</td>
                      <td>{row.status === "compressed" ? <Outcome status={row.outcome} text={text} /> : row.error}</td>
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

function normalizeOptions(
  options: EpubCompressOptions,
  defaultSuffix: string,
): EpubCompressOptions {
  const suffix = options.suffix.trim() || defaultSuffix;
  return suffix === options.suffix ? options : { ...options, suffix };
}

function formatSaved(bytes: number, percent: number): string {
  const mb = Math.abs(bytes) / 1024 / 1024;
  const sign = bytes >= 0 ? "" : "+";
  return `${sign}${mb.toFixed(2)} MB (${percent.toFixed(1)}%)`;
}
