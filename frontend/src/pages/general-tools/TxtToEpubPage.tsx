import { askConfirm } from "@/components/confirm";
import { useEffect, useMemo, useRef, useState } from "react";
import { Check, Image, Minus, Plus, Trash2 } from "lucide-react";

import {
  BridgeError,
  dialogsBridge,
  txtToEpubBridge,
  type TxtToEpubArtifacts,
  type TxtToEpubOptions,
  type TxtToEpubPreset,
  type TxtToEpubReport,
  type TxtToEpubRule,
  type TxtToEpubStyle,
  type TxtToEpubTocEntry,
} from "@/bridge";
import { Segmented } from "@/components/Segmented";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import { HelpTip } from "@/components/HelpTip";
import { Field } from "@/components/Field";
import { IconButton } from "@/components/IconButton";
import { OptionGroup } from "@/components/Options";
import { Select } from "@/components/Select";
import { ToggleSwitch } from "@/components/ToggleSwitch";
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
import { FileField, ToolEmpty, ToolLayout, ToolProgress, toolStyles } from "./ToolLayout";
import { OutputFiles, ToolResults } from "./ToolResults";
import { displayStyle, TxtToEpubStyleDialog, validateCss, VISIBLE_STYLE_IDS } from "./TxtToEpubStyle";
import styles from "./TxtToEpubPage.module.css";

const NUM = new Intl.NumberFormat("en");
const INPUT_LOCAL_KEY = "transoria.generalTools.txtToEpub.inputPath";
const OUTPUT_LOCAL_KEY = "transoria.generalTools.txtToEpub.outputDir";
const COVER_LOCAL_KEY = "transoria.generalTools.txtToEpub.coverPath";
const DRAFT_SESSION_KEY = "transoria.generalTools.txtToEpub.draft";
const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "stopped",
]);
const SIMPLE_RULE_LEVELS = [1, 2, 3, 4] as const;
const CHINESE_PRESET_IDS = new Set(["zh_novel", "zh_webnovel", "zh_published", "extra"]);
const EN_PRESET_TEXT: Record<string, { label: string; description: string }> = {
  markdown: {
    label: "Markdown headings",
    description: "#, ##, ###, #### headings",
  },
  zh_novel: {
    label: "Chinese fiction headings",
    description: "Web novel, published chapter, extra, side story, and numeric headings",
  },
  ko_novel: {
    label: "Korean fiction",
    description: "Korean prologue, episode, volume, side story, epilogue, and numeric headings",
  },
  ja_novel: {
    label: "Japanese fiction",
    description: "Japanese prologue, episode, volume, side story, epilogue, and numeric headings",
  },
  en_chapter: {
    label: "English chapters",
    description: "Chapter, Volume, Prologue, Epilogue, and numeric headings",
  },
  numeric: {
    label: "Numeric headings",
    description: "1., 1.1, 01, 001",
  },
};
interface DraftState {
  title: string;
  syncOutputFilename: boolean;
  customOutputFilename: string;
  author: string;
  presetId: string;
  regexMode: "preset" | "simple" | "advanced";
  customRules: TxtToEpubRule[];
  advancedPattern: string;
  styleId: string;
  customCss: string;
}

function defaultDraft(): DraftState {
  return {
    title: "",
    syncOutputFilename: true,
    customOutputFilename: "",
    author: "",
    presetId: "markdown",
    regexMode: "preset",
    customRules: [
      { level: 1, pattern: "" },
      { level: 2, pattern: "" },
      { level: 3, pattern: "" },
      { level: 4, pattern: "" },
    ],
    advancedPattern: "",
    styleId: "basic:classic",
    customCss: "",
  };
}

function splitPath(path: string): { name: string } {
  const index = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  if (index < 0) return { name: path };
  return { name: path.slice(index + 1) };
}

function filenameFromTitle(title: string, inputPath: string): string {
  const fallback = splitPath(inputPath.trim()).name.replace(/\.txt$/i, "");
  const stem = (title.trim() || fallback || "book")
    .replace(/[\\/:*?"<>|\x00-\x1f]/g, "_")
    .replace(/\s+/g, " ")
    .trim();
  return `${stem || "book"}.epub`;
}

function normalizeOutputFilename(
  filename: string,
  title: string,
  inputPath: string,
): string {
  const fallback = filenameFromTitle(title, inputPath);
  const stem = (filename.trim() || fallback)
    .replace(/[\\/:*?"<>|\x00-\x1f]/g, "_")
    .replace(/\s+/g, " ")
    .trim();
  const name = stem && stem !== ".epub" ? stem : fallback;
  return name.toLowerCase().endsWith(".epub") ? name : `${name}.epub`;
}

export function TxtToEpubPage() {
  const messages = useMessages();
  const pageText = messages.generalTools.txtToEpub;
  const text = messages.txtToEpubTool;
  const sections = messages.generalTools.sections;
  const [inputPath, setInputPath] = useLocalState(INPUT_LOCAL_KEY, "");
  const [outputDir, setOutputDir] = useLocalState(OUTPUT_LOCAL_KEY, "");
  const [coverPath, setCoverPath] = useLocalState(COVER_LOCAL_KEY, "");
  const [draft, setDraft] = useSessionState<DraftState>(
    DRAFT_SESSION_KEY,
    defaultDraft(),
  );
  const [presets, setPresets] = useState<TxtToEpubPreset[]>([]);
  const [styleTemplate, setStyleTemplate] = useState("");
  const [styleOptions, setStyleOptions] = useState<TxtToEpubStyle[]>([]);
  const [tocEntries, setTocEntries] = useState<TxtToEpubTocEntry[]>([]);
  const [selectedTocIds, setSelectedTocIds] = useState<string[]>([]);
  const [manualTocText, setManualTocText] = useState("");
  const [manualTocLevel, setManualTocLevel] = useState(1);
  const [batchLevel, setBatchLevel] = useState(1);
  const [scanInfo, setScanInfo] = useState<{
    lineCount: number;
    characterCount: number;
  } | null>(null);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [artifacts, setArtifacts] = useState<TxtToEpubArtifacts | null>(null);
  const [report, setReport] = useState<TxtToEpubReport | null>(null);
  const [styleOpen, setStyleOpen] = useState(false);
  const [templateCopied, setTemplateCopied] = useState(false);
  const cssFileInputRef = useRef<HTMLInputElement | null>(null);
  const snapshot = useRunSnapshot("txt_to_epub");
  usePollRunSnapshot("txt_to_epub");
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const activeTaskId = useRuntimeStore(
    (state) => state.txt_to_epub.activeTaskId,
  );
  const tocPresets = useMemo(() => mergeChinesePresets(presets), [presets]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [styleResult, presetResult] = await Promise.all([
          txtToEpubBridge.listStyles(),
          txtToEpubBridge.listPresets(),
        ]);
        if (cancelled) return;
        const visibleStyles = styleResult.styles.filter((style) =>
          VISIBLE_STYLE_IDS.has(style.id),
        );
        setStyleOptions(visibleStyles);
        setStyleTemplate(styleResult.template);
        setPresets(presetResult.presets);
        setDraft((prev) => ({
          ...prev,
          customCss: prev.customCss || styleResult.template,
          styleId:
            prev.styleId === "custom" || VISIBLE_STYLE_IDS.has(prev.styleId)
              ? prev.styleId
              : "basic:classic",
        }));
      } catch (error) {
        if (BridgeError.isBridgeError(error) && !cancelled) {
          setActionError(error);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [setDraft]);

  useEffect(() => {
    if (tocPresets.length === 0) return;
    if (["zh_webnovel", "zh_published", "extra"].includes(draft.presetId)) {
      setDraft((prev) => ({ ...prev, presetId: "zh_novel" }));
      return;
    }
    if (!tocPresets.some((preset) => preset.id === draft.presetId)) {
      setDraft((prev) => ({ ...prev, presetId: tocPresets[0].id }));
    }
  }, [draft.presetId, tocPresets, setDraft]);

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
        const result = await txtToEpubBridge.readArtifacts(activeTaskId);
        if (!cancelled) setArtifacts(result);
      } catch (error) {
        if (BridgeError.isBridgeError(error) && !cancelled) setActionError(error);
      }
      try {
        const result = await txtToEpubBridge.readReport(activeTaskId);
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

  const selectedStyle = useMemo(
    () => styleOptions.find((style) => style.id === draft.styleId) ?? null,
    [draft.styleId, styleOptions],
  );
  const selectedPreset = useMemo(
    () => tocPresets.find((preset) => preset.id === draft.presetId) ?? null,
    [draft.presetId, tocPresets],
  );
  const activeCss = draft.styleId === "custom"
    ? draft.customCss
    : selectedStyle?.css ?? styleTemplate;
  const selectedCount = tocEntries.filter((entry) => entry.enabled).length;
  const selectedTocIdSet = useMemo(() => new Set(selectedTocIds), [selectedTocIds]);
  const selectedTocCount = selectedTocIds.length;
  const allTocSelected =
    tocEntries.length > 0 && selectedTocCount === tocEntries.length;
  const isRunning =
    activeTaskId !== null &&
    (snapshot.status === "running" || snapshot.status === "pending");
  const settled = snapshot.progress.completed;
  const percent =
    snapshot.progress.total > 0
      ? Math.floor((settled / snapshot.progress.total) * 100)
      : 0;
  const englishUi = messages.generalTools.crumb === "General Tools";
  const syncOutputFilename = draft.syncOutputFilename !== false;
  const customOutputFilename = draft.customOutputFilename ?? "";

  const cssError = validateCss(draft.styleId === "custom" ? draft.customCss : "", text);

  const updateInputPath = (nextPath: string) => {
    if (nextPath === inputPath) return;
    setInputPath(nextPath);
    setCoverPath("");
    setDraft((prev) => ({
      ...prev,
      title: "",
      syncOutputFilename: true,
      customOutputFilename: "",
      author: "",
    }));
    setTocEntries([]);
    setSelectedTocIds([]);
    setScanInfo(null);
    setManualTocText("");
    setActionError(null);
    setArtifacts(null);
    setReport(null);
  };

  const handleChooseTxt = async () => {
    try {
      const result = await dialogsBridge.chooseTxtFile(inputPath || undefined);
      if (result.path) updateInputPath(result.path);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handleChooseCover = async () => {
    try {
      const result = await dialogsBridge.chooseImageFile(coverPath || undefined);
      if (result.path) setCoverPath(result.path);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handleScan = async () => {
    setActionError(null);
    setArtifacts(null);
    setReport(null);
    try {
      const presetRules =
        draft.regexMode === "preset" && draft.presetId === "zh_novel"
          ? selectedPreset?.rules ?? []
          : [];
      const result = await txtToEpubBridge.scanToc(
        inputPath,
        draft.regexMode === "preset" && presetRules.length === 0 ? draft.presetId : "",
        draft.regexMode === "simple" ? draft.customRules : presetRules,
        draft.regexMode === "advanced" ? draft.advancedPattern : "",
      );
      setTocEntries(result.entries);
      setSelectedTocIds([]);
      setScanInfo({
        lineCount: result.line_count,
        characterCount: result.character_count,
      });
      if (!draft.title.trim()) {
        setDraft((prev) => ({ ...prev, title: result.title }));
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        if (error.message.includes("cannot find TOC text")) {
          setActionError(
            new BridgeError({
              code: error.code,
              message: text.addTocNotFound,
              retryable: false,
            }),
          );
        } else {
          setActionError(error);
        }
      } else {
        throw error;
      }
    }
  };

  const optionsForRun = (overwrite: boolean): TxtToEpubOptions => ({
    source_path: inputPath,
    output_dir: outputDir,
    title: draft.title,
    output_filename: syncOutputFilename
      ? ""
      : normalizeOutputFilename(customOutputFilename, draft.title, inputPath),
    author: draft.author,
    language: "zh",
    cover_path: coverPath,
    style_id: draft.styleId,
    custom_css: draft.styleId === "custom" ? draft.customCss : "",
    overwrite,
    toc_entries: tocEntries,
  });

  const handleExecute = async () => {
    setActionError(null);
    setArtifacts(null);
    setReport(null);
    if (cssError) {
      setActionError(
        new BridgeError({
          code: "bridge.invalid_argument",
          message: cssError,
          retryable: false,
        }),
      );
      return;
    }
    try {
      let overwrite = false;
      const plan = await txtToEpubBridge.preview(optionsForRun(false));
      if (plan.output_exists) {
        overwrite = await askConfirm(
          text.overwriteConfirm.replace("{path}", plan.output_path),
        );
        if (!overwrite) return;
      }
      const requestId = `txt-to-epub-${Date.now().toString(36)}`;
      const { task_id } = await txtToEpubBridge.startTask(
        requestId,
        optionsForRun(overwrite),
      );
      setActiveTaskId("txt_to_epub", task_id);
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
      await txtToEpubBridge.stopTask(activeTaskId);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const patchEntry = (id: string, patch: Partial<TxtToEpubTocEntry>) => {
    setTocEntries((prev) =>
      prev.map((entry) => (entry.id === id ? { ...entry, ...patch } : entry)),
    );
  };

  const toggleEntrySelection = (id: string, selected: boolean) => {
    setSelectedTocIds((prev) => {
      if (selected) return prev.includes(id) ? prev : [...prev, id];
      return prev.filter((selectedId) => selectedId !== id);
    });
  };

  const toggleAllEntries = (selected: boolean) => {
    setSelectedTocIds(selected ? tocEntries.map((entry) => entry.id) : []);
  };

  const patchSelectedEntries = (patch: Partial<TxtToEpubTocEntry>) => {
    if (selectedTocIds.length === 0) return;
    setTocEntries((prev) =>
      prev.map((entry) =>
        selectedTocIdSet.has(entry.id) ? { ...entry, ...patch } : entry,
      ),
    );
  };

  const deleteEntries = (ids: string[]) => {
    if (ids.length === 0) return;
    const idSet = new Set(ids);
    setTocEntries((prev) => prev.filter((entry) => !idSet.has(entry.id)));
    setSelectedTocIds((prev) => prev.filter((id) => !idSet.has(id)));
  };

  const handleAddTocEntry = async () => {
    const query = manualTocText.trim();
    if (!query) return;
    setActionError(null);
    try {
      const entry = await txtToEpubBridge.locateTocEntry(
        inputPath,
        query,
        manualTocLevel,
        tocEntries.map((item) => item.startLine),
      );
      setTocEntries((prev) =>
        [...prev, { ...entry, id: `toc-manual-${Date.now().toString(36)}` }]
          .sort((left, right) => left.startLine - right.startLine),
      );
      setManualTocText("");
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    }
  };

  const patchRule = (level: number, pattern: string) => {
    setDraft((prev) => ({
      ...prev,
      customRules: prev.customRules.map((rule) =>
        rule.level === level ? { ...rule, pattern } : rule,
      ),
    }));
  };

  const handleCssImport = async (file: File | undefined) => {
    if (!file) return;
    const text = await file.text();
    setDraft((prev) => ({ ...prev, styleId: "custom", customCss: text }));
  };

  const handleCopyTemplate = async () => {
    await navigator.clipboard.writeText(styleTemplate || draft.customCss);
    setTemplateCopied(true);
    window.setTimeout(() => setTemplateCopied(false), 1600);
  };

  const handleDownloadTemplate = () => {
    const blob = new Blob([styleTemplate || draft.customCss], {
      type: "text/css;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "transoria-epub-style-template.css";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const confidenceLabel = (confidence?: number) => {
    const value = typeof confidence === "number" ? confidence : 1;
    if (value >= 0.85) return text.confidenceHigh;
    if (value >= 0.65) return text.confidenceMedium;
    return text.confidenceLow;
  };

  const confidenceClass = (confidence?: number) => {
    const value = typeof confidence === "number" ? confidence : 1;
    if (value >= 0.85) return toolStyles.muted;
    if (value >= 0.65) return toolStyles.warn;
    return toolStyles.bad;
  };

  return (
    <ToolLayout
      title={pageText.title}
      help={pageText.sub}
      error={actionError}
      status={
        isRunning
          ? `${messages.status[snapshot.status]} · ${settled} / ${snapshot.progress.total || 1}`
          : report
            ? text.reportSummary
                .replace("{chapters}", NUM.format(report.totals.chapters_written))
                .replace("{toc}", NUM.format(report.totals.toc_entries))
                .replace("{characters}", NUM.format(report.totals.characters_written))
            : null
      }
      floating={
        selectedTocCount > 0 ? (
          <div className={styles.selectionBar}>
            <span className={styles.selectionCount}>
              {text.selectedRows.replace("{count}", NUM.format(selectedTocCount))}
            </span>
            <LevelSelect label={text.level} value={batchLevel} onChange={setBatchLevel} />
            <Button variant="quiet" onClick={() => patchSelectedEntries({ level: batchLevel })}>
              {text.applyLevel}
            </Button>
            <Button variant="quiet" onClick={() => patchSelectedEntries({ enabled: true })}>
              {text.enableSelected}
            </Button>
            <Button variant="quiet" onClick={() => patchSelectedEntries({ enabled: false })}>
              {text.disableSelected}
            </Button>
            <Button variant="danger" onClick={() => deleteEntries(selectedTocIds)}>
              {text.deleteSelected}
            </Button>
          </div>
        ) : null
      }
      options={
        <>
          <OptionGroup title={sections.files} fields>
            <FileField
              label={text.inputTxt}
              value={inputPath}
              onChange={updateInputPath}
              chooseLabel={text.chooseTxt}
              onChoose={() => void handleChooseTxt()}
            />
            <FolderPickerRow
              label={text.outputDir}
              value={outputDir}
              variant="output"
              onChange={setOutputDir}
              onError={setActionError}
              historyKey="general_tools:txt_to_epub:output_folder"
            />
          </OptionGroup>
          <OptionGroup title={sections.book} fields>
            <label className={toolStyles.line}>
              <span>{text.titleLabel}</span>
              <input
                type="text"
                value={draft.title}
                onChange={(event) => setDraft((prev) => ({ ...prev, title: event.target.value }))}
              />
            </label>
            <label className={toolStyles.line}>
              <span>{text.authorLabel}</span>
              <input
                type="text"
                value={draft.author}
                onChange={(event) => setDraft((prev) => ({ ...prev, author: event.target.value }))}
              />
            </label>
            <FileField
              inline
              label={text.cover}
              value={coverPath}
              onChange={setCoverPath}
              chooseLabel={text.chooseCover}
              onChoose={() => void handleChooseCover()}
              icon={<Image size={16} />}
            />
            <ToggleSwitch
              label={text.syncFilenameWithTitle}
              checked={syncOutputFilename}
              onChange={(checked) =>
                setDraft((prev) => {
                  const currentFilename = prev.customOutputFilename ?? "";
                  return {
                    ...prev,
                    syncOutputFilename: checked,
                    customOutputFilename:
                      checked || currentFilename.trim()
                        ? currentFilename
                        : filenameFromTitle(prev.title, inputPath),
                  };
                })
              }
            />
            {!syncOutputFilename ? (
              <Field label={text.outputFilename}>
                <input
                  type="text"
                  value={customOutputFilename}
                  onChange={(event) => setDraft((prev) => ({ ...prev, customOutputFilename: event.target.value }))}
                  placeholder={filenameFromTitle(draft.title, inputPath)}
                />
              </Field>
            ) : null}
          </OptionGroup>
          <OptionGroup title={text.chapterRecognition} help={text.scanHint} fields>
            <Segmented<"preset" | "simple" | "advanced">
              options={[
                { id: "preset", label: text.modePreset },
                { id: "simple", label: text.modeSimple },
                { id: "advanced", label: text.modeAdvanced },
              ]}
              value={draft.regexMode}
              onChange={(mode) => setDraft((prev) => ({ ...prev, regexMode: mode }))}
            />
            {draft.regexMode === "preset" ? (
              <div className={toolStyles.line}>
                <span className={styles.labelWithHelp}>
                  {text.modePreset}
                  {tocPresets.length > 0 ? (
                    <HelpTip>{displayPreset(selectedPreset ?? tocPresets[0], englishUi).description}</HelpTip>
                  ) : null}
                </span>
                <Select
                  aria-label={text.modePreset}
                  value={draft.presetId}
                  onChange={(event) => setDraft((prev) => ({ ...prev, presetId: event.target.value }))}
                >
                  {tocPresets.map((preset) => (
                    <option key={preset.id} value={preset.id}>{displayPreset(preset, englishUi).label}</option>
                  ))}
                </Select>
              </div>
            ) : draft.regexMode === "simple" ? (
              SIMPLE_RULE_LEVELS.map((level) => (
                <Field
                  key={level}
                  label={text.levelRule.replace("{level}", String(level))}
                  help={text.levelRuleHelp.replace("{level}", `{${level}}`)}
                >
                  <input
                    type="text"
                    value={draft.customRules.find((rule) => rule.level === level)?.pattern ?? ""}
                    onChange={(event) => patchRule(level, event.target.value)}
                    spellCheck={false}
                  />
                </Field>
              ))
            ) : (
              <Field label={text.advancedRegex} help={text.advancedRegexHelp}>
                <input
                  type="text"
                  value={draft.advancedPattern}
                  onChange={(event) => setDraft((prev) => ({ ...prev, advancedPattern: event.target.value }))}
                  spellCheck={false}
                />
              </Field>
            )}
          </OptionGroup>
          <OptionGroup title={text.epubStyle} fields>
            <div className={toolStyles.line}>
              <span>{text.styleLabel}</span>
              <Select
                aria-label={text.epubStyle}
                value={draft.styleId}
                onChange={(event) => setDraft((prev) => ({ ...prev, styleId: event.target.value }))}
              >
                {styleOptions.map((style) => {
                  const display = displayStyle(style, englishUi);
                  return (
                    <option key={style.id} value={style.id}>
                      {display.label} - {display.groupLabel}
                    </option>
                  );
                })}
                <option value="custom">{text.customCss}</option>
              </Select>
            </div>
            <div className={styles.styleActions}>
              <button type="button" onClick={() => setStyleOpen(true)}>{text.stylePreview}</button>
              <button type="button" onClick={() => void handleCopyTemplate()}>
                {templateCopied ? messages.requestLog.copyDone : text.copyTemplate}
              </button>
              <button type="button" onClick={handleDownloadTemplate}>{text.downloadTemplate}</button>
              <button type="button" onClick={() => cssFileInputRef.current?.click()}>{text.importCss}</button>
              <button
                type="button"
                onClick={() => setDraft((prev) => ({ ...prev, styleId: "custom", customCss: styleTemplate }))}
              >
                {text.resetTemplate}
              </button>
            </div>
            <input
              ref={cssFileInputRef}
              type="file"
              accept=".css,text/css"
              hidden
              onChange={(event) => {
                void handleCssImport(event.target.files?.[0]);
                event.currentTarget.value = "";
              }}
            />
          </OptionGroup>
          {artifacts ? (
            <ToolResults
              text={{
                artifactsLabel: text.output,
                openOutputFolder: text.openOutputFolder,
                copyOutputPaths: text.copyPath,
                copyOutputPathsDone: text.copiedPath,
              }}
              folder={artifacts.output_folder}
              files={artifacts.output_files}
            >
              <div className={styles.outputFiles}>
                {artifacts.output_files.length > 0 ? (
                  <OutputFiles files={artifacts.output_files} />
                ) : (
                  text.noOutput
                )}
              </div>
            </ToolResults>
          ) : null}
        </>
      }
      actions={
        <>
          <Button variant="quiet" onClick={handleStop} disabled={!isRunning}>
            {text.stop}
          </Button>
          <Button variant="quiet" onClick={handleScan} disabled={isRunning}>
            {text.scanToc}
          </Button>
          <Button onClick={handleExecute} disabled={isRunning || !inputPath.trim()}>
            {isRunning ? text.generating : text.generate}
          </Button>
        </>
      }
    >
      <div className={styles.toolbar}>
        <label className={styles.addToc}>
          <span>{text.addTocText}</span>
          <input
            type="text"
            value={manualTocText}
            onChange={(event) => setManualTocText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                void handleAddTocEntry();
              }
            }}
          />
        </label>
        <LevelSelect label={text.level} value={manualTocLevel} onChange={setManualTocLevel} />
        <Button variant="quiet" icon={<Plus size={16} />} onClick={() => void handleAddTocEntry()}>
          {text.addToc}
        </Button>
        {scanInfo ? (
          <span className={styles.summary}>
            {text.scanSummary
              .replace("{candidates}", NUM.format(tocEntries.length))
              .replace("{selected}", NUM.format(selectedCount))
              .replace("{lines}", NUM.format(scanInfo.lineCount))}
          </span>
        ) : null}
      </div>
      {isRunning ? <ToolProgress percent={percent} /> : null}
      {tocEntries.length === 0 ? (
        <ToolEmpty>{text.noToc}</ToolEmpty>
      ) : (
        <div className={`${toolStyles.tableWrap} ${selectedTocCount > 0 ? styles.underBar : ""}`.trim()}>
          <table className={toolStyles.table}>
            <thead>
              <tr>
                <th className={toolStyles.check}>
                  <input
                    type="checkbox"
                    checked={allTocSelected}
                    onChange={(event) => toggleAllEntries(event.target.checked)}
                    aria-label={text.selectAll}
                  />
                </th>
                <th>{text.enabled}</th>
                <th>{text.level}</th>
                <th className={styles.titleCell}>{text.headingTitle}</th>
                <th>{text.lineNumber}</th>
                <th>{text.confidence}</th>
                <th className={styles.previewCell}>{text.sourcePreview}</th>
                <th aria-label={text.deleteRow} />
              </tr>
            </thead>
            <tbody>
              {tocEntries.map((entry) => (
                <tr
                  key={entry.id}
                  className={[
                    selectedTocIdSet.has(entry.id) ? toolStyles.selected : "",
                    entry.enabled ? "" : styles.off,
                  ].join(" ").trim() || undefined}
                >
                  <td className={toolStyles.check}>
                    <input
                      type="checkbox"
                      checked={selectedTocIdSet.has(entry.id)}
                      onChange={(event) => toggleEntrySelection(entry.id, event.target.checked)}
                      aria-label={text.selectAll}
                    />
                  </td>
                  <td>
                    <button
                      type="button"
                      role="switch"
                      className={styles.enabled}
                      aria-checked={entry.enabled}
                      aria-label={text.enabled}
                      title={text.enabled}
                      onClick={() => patchEntry(entry.id, { enabled: !entry.enabled })}
                    >
                      {entry.enabled ? <Check size={16} aria-hidden /> : <Minus size={16} aria-hidden />}
                    </button>
                  </td>
                  <td>
                    <LevelSelect
                      label={text.level}
                      bare
                      value={entry.level}
                      onChange={(level) => patchEntry(entry.id, { level })}
                    />
                  </td>
                  <td className={styles.titleCell} style={{ paddingLeft: (entry.level - 1) * 18 }}>
                    <input
                      type="text"
                      className={`${styles.title} ${entry.level === 1 ? styles.titleTop : ""}`.trim()}
                      aria-label={text.headingTitle}
                      value={entry.title}
                      onChange={(event) => patchEntry(entry.id, { title: event.target.value })}
                    />
                  </td>
                  <td className={toolStyles.number}>{entry.startLine}</td>
                  <td className={confidenceClass(entry.confidence)}>{confidenceLabel(entry.confidence)}</td>
                  <td className={styles.previewCell} title={entry.sourcePreview}>{entry.sourcePreview}</td>
                  <td>
                    <IconButton label={text.deleteRow} onClick={() => deleteEntries([entry.id])}>
                      <Trash2 size={16} />
                    </IconButton>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {styleOpen ? (
        <TxtToEpubStyleDialog
          css={draft.customCss}
          activeCss={activeCss}
          error={cssError}
          onEdit={(customCss) => setDraft((prev) => ({ ...prev, styleId: "custom", customCss }))}
          onFocus={() => setDraft((prev) => ({ ...prev, styleId: "custom" }))}
          onClose={() => setStyleOpen(false)}
        />
      ) : null}
    </ToolLayout>
  );
}

function LevelSelect({ label, value, onChange, bare = false }: {
  label: string;
  value: number;
  onChange: (level: number) => void;
  bare?: boolean;
}) {
  return (
    <Select
      label={bare ? undefined : label}
      aria-label={label}
      value={value}
      onChange={(event) => onChange(Number(event.target.value))}
    >
      {SIMPLE_RULE_LEVELS.map((level) => <option key={level} value={level}>{level}</option>)}
    </Select>
  );
}

function displayPreset(
  preset: TxtToEpubPreset,
  englishUi: boolean,
): { label: string; description: string } {
  if (!englishUi) return { label: preset.label, description: preset.description };
  return EN_PRESET_TEXT[preset.id] ?? { label: preset.label, description: preset.description };
}

function mergeChinesePresets(presets: TxtToEpubPreset[]): TxtToEpubPreset[] {
  const chinesePresets = presets.filter((preset) => CHINESE_PRESET_IDS.has(preset.id));
  if (chinesePresets.length === 0) return presets;
  if (chinesePresets.length === 1 && chinesePresets[0].id === "zh_novel") return presets;

  const seenRules = new Set<string>();
  const mergedRules: TxtToEpubRule[] = [];
  for (const preset of chinesePresets) {
    for (const rule of preset.rules) {
      const key = `${rule.level}\n${rule.pattern}`;
      if (seenRules.has(key)) continue;
      seenRules.add(key);
      mergedRules.push(rule);
    }
  }

  const merged: TxtToEpubPreset = {
    id: "zh_novel",
    label: "中文章节综合",
    description: "网文、出版、番外/外传标题",
    rules: mergedRules,
  };
  const next: TxtToEpubPreset[] = [];
  let inserted = false;
  for (const preset of presets) {
    if (CHINESE_PRESET_IDS.has(preset.id)) {
      if (!inserted) {
        next.push(merged);
        inserted = true;
      }
      continue;
    }
    next.push(preset);
  }
  return next;
}
