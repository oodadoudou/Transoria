import { useEffect, useState } from "react";

import {
  dialogsBridge,
  epubCompressBridge,
  type EpubCompressAction,
  type EpubCompressOptions,
  type EpubCompressPlan,
  type EpubCompressReport,
} from "@/bridge";
import { Button } from "@/components/Button";
import { Segmented } from "@/components/Segmented";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { CompactPath } from "@/components/CompactPath";
import { epubCompressDefaultSuffixes, useMessages } from "@/locales";
import { useLocalState } from "@/utils/localState";
import { useSessionState } from "@/utils/sessionState";
import { OptionGroup } from "@/components/Options";
import { Select } from "@/components/Select";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, Outcome, ToolEmpty, ToolLayout, ToolFailures, ToolRunning, ToolStats, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";
import { useToolRun, type FileFailure } from "./useToolRun";

const NUM = new Intl.NumberFormat("en");
const MODE_SESSION_KEY = "transoria.generalTools.epubCompress.mode";
const INPUT_LOCAL_KEY = "transoria.generalTools.epubCompress.inputPath";
const OPTIONS_SESSION_KEY = "transoria.generalTools.epubCompress.options";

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

function readFailures(report: EpubCompressReport): FileFailure[] {
  return report.results
    .filter((row) => row.error)
    .map((row) => ({ path: row.source_path, reason: row.error }));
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
  const [showReport, setShowReport] = useState(false);
  const run = useToolRun("epub_compress", epubCompressBridge, readFailures);
  const { isRunning, result } = run;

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

  const selectedCount = actions.filter((action) => action.selected).length;
  const structureIssueCount = actions.filter(
    (action) => action.structure_check?.status !== "ok",
  ).length;

  const handleChooseFile = async () => {
    await run.attempt(async () => {
      const result = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (result.path) {
        setMode("file");
        setInputPath(result.path);
      }
    });
  };

  const handlePreview = async () => {
    setShowReport(false);
    const requestOptions = normalizeOptions(options, text.defaultSuffix);
    setOptions(requestOptions);
    await run.attempt(async () => {
      run.clear();
      const next = await epubCompressBridge.preview(inputPath, mode, requestOptions);
      setPlan(next);
      setActions(next.actions);
    });
  };

  const handleExecute = async () => {
    setShowReport(false);
    const requestOptions = normalizeOptions(options, text.defaultSuffix);
    setOptions(requestOptions);
    await run.begin(async () => {
      const requestId = `epub-compress-${Date.now().toString(36)}`;
      return epubCompressBridge.startTask(
        requestId,
        inputPath,
        mode,
        requestOptions,
        actions,
      );
    });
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
      error={run.error}
      status={
        isRunning
          ? <ToolRunning progress={run.progress} />
          : result?.report
            ? <Outcome
                status={result.failures.length > 0 && result.artifacts.output_files.length > 0
                  ? "success_with_warnings"
                  : result.report.outcome}
                text={text}
              />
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
          {result && result.artifacts.output_files.length > 0 ? (
            <ToolResults
              text={text}
              folder={result.artifacts.output_folder}
              files={result.artifacts.output_files}
              reveal={text.revealOutput}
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
          <Button variant="quiet" onClick={handlePreview} disabled={!inputPath || isRunning}>
            {text.scan}
          </Button>
          <Button onClick={handleExecute} disabled={!plan || selectedCount === 0 || isRunning}>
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

      {result ? (
        <>
          <ToolStats
            items={[
              { label: text.compressedCount, value: NUM.format(result.artifacts.compressed_count) },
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
                    <th>{text.saved}</th>
                    <th>{text.images}</th>
                    <th>{text.fonts}</th>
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
            <OutputFiles files={result.artifacts.output_files} />
          )}
          <ToolFailures title={text.failedFiles} failures={result.failures} />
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
