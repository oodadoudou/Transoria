import { useState } from "react";

import {
  dialogsBridge,
  epubConvertBridge,
  type EpubConvertAction,
  type EpubConvertOptions,
  type EpubConvertPlan,
  type EpubConvertReport,
} from "@/bridge";
import { Segmented } from "@/components/Segmented";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { CompactPath } from "@/components/CompactPath";
import { Button } from "@/components/Button";
import { useMessages } from "@/locales";
import { useLocalState } from "@/utils/localState";
import { useSessionState } from "@/utils/sessionState";
import { OptionGroup } from "@/components/Options";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, ToolEmpty, ToolLayout, ToolFailures, ToolRunning, ToolStats, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";
import { useToolRun, type FileFailure } from "./useToolRun";

const NUM = new Intl.NumberFormat("en");
const MODE_SESSION_KEY = "transoria.generalTools.epubConvert.mode";
const INPUT_LOCAL_KEY = "transoria.generalTools.epubConvert.inputPath";
const OPTIONS_SESSION_KEY = "transoria.generalTools.epubConvert.options";

function defaultOptions(): EpubConvertOptions {
  return {
    output_dir: "",
    recursive: true,
  };
}

function readFailures(report: EpubConvertReport): FileFailure[] {
  return report.results
    .filter((row) => row.error)
    .map((row) => ({ path: row.source_path, reason: row.error }));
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
  const [showReport, setShowReport] = useState(false);
  const run = useToolRun("epub_convert", epubConvertBridge, readFailures);
  const { isRunning, result } = run;

  const selectedCount = actions.filter((action) => action.selected).length;
  const canExecute =
    Boolean(inputPath) && !isRunning && (mode === "file" || selectedCount > 0);

  const clearPreviewState = () => {
    run.clear();
    setPlan(null);
    setActions([]);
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
    await run.attempt(async () => {
      const result = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (result.path) {
        setMode("file");
        handleInputPathChange(result.path);
      }
    });
  };

  const handlePreview = async () => {
    setShowReport(false);
    await run.attempt(async () => {
      run.clear();
      const next = await epubConvertBridge.preview(inputPath, mode, {
        ...options,
      });
      setPlan(next);
      setActions(next.actions);
    });
  };

  const handleExecute = async () => {
    setShowReport(false);
    await run.begin(async () => {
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
      return epubConvertBridge.startTask(
        requestId,
        inputPath,
        mode,
        { ...options },
        executionActions,
      );
    });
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
      error={run.error}
      status={isRunning ? <ToolRunning progress={run.progress} /> : result ? messages.status[result.status] : null}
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
          {result && result.artifacts.output_files.length > 0 ? (
            <ToolResults
              text={text}
              folder={result.artifacts.output_folder}
              files={result.artifacts.output_files}
              report={result.report ? {
                label: showReport ? text.hideReport : text.viewReport,
                onClick: () => setShowReport((open) => !open),
              } : undefined}
            />
          ) : null}
        </>
      }
      actions={
        <>
          <Button variant="quiet" onClick={() => void run.stop()} disabled={!isRunning}>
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
      {!result && !plan && !isRunning ? <ToolEmpty>{text.noPlan}</ToolEmpty> : null}

      {!result && plan ? (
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

      {result ? (
        <>
          <ToolStats
            items={[
              { label: text.convertedCount, value: NUM.format(result.artifacts.converted_count) },
              { label: text.outputFiles, value: NUM.format(result.artifacts.output_files.length) },
            ]}
          />
          {showReport && result.report ? (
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
                  {result.report.results.map((row) => (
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
            <OutputFiles files={result.artifacts.output_files} />
          )}
          <ToolFailures title={text.failedFiles} failures={result.failures} />
        </>
      ) : null}
    </ToolLayout>
  );
}
