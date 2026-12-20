import { useState } from "react";

import {
  BridgeError,
  dialogsBridge,
  epubMetadataBridge,
  type EpubMetadataApplyResult,
  type EpubMetadataInfo,
} from "@/bridge";
import { Button } from "@/components/Button";
import { CompactPath } from "@/components/CompactPath";
import { useMessages } from "@/locales";
import { useLocalState } from "@/utils/localState";
import { BookOpen, FolderOpen, Image } from "lucide-react";
import { askConfirm } from "@/components/confirm";
import { Field } from "@/components/Field";
import { OptionGroup, OptionRow } from "@/components/Options";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { FileField, Outcome, ToolEmpty, ToolLayout, toolStyles } from "./ToolLayout";
import styles from "./EpubMetadataPage.module.css";

const INPUT_LOCAL_KEY = "transoria.generalTools.epubMetadata.inputPath";
const OUTPUT_FOLDER_LOCAL_KEY = "transoria.generalTools.epubMetadata.outputFolder";
const COVER_LOCAL_KEY = "transoria.generalTools.epubMetadata.coverPath";

function splitPath(path: string): { dir: string; name: string } {
  const index = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  if (index < 0) return { dir: "", name: path };
  return { dir: path.slice(0, index + 1), name: path.slice(index + 1) };
}

function defaultOutputFolder(inputPath: string): string {
  return outputFolder(inputPath.trim());
}

function filenameFromTitle(title: string, inputPath: string): string {
  const fallback = splitPath(inputPath.trim()).name.replace(/\.epub$/i, "");
  const stem = (title.trim() || fallback || "metadata")
    .replace(/[\\/:*?"<>|\x00-\x1f]/g, "_")
    .replace(/\s+/g, " ")
    .trim();
  return `${stem || "metadata"}.epub`;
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

function outputFolder(path: string): string {
  const { dir } = splitPath(path);
  return dir.replace(/[\\/]$/, "");
}

function normalizePath(path: string): string {
  return path.trim().replace(/\\/g, "/").replace(/\/+$/, "");
}

function isSamePath(left: string, right: string): boolean {
  const normalizedLeft = normalizePath(left);
  const normalizedRight = normalizePath(right);
  return Boolean(normalizedLeft && normalizedLeft === normalizedRight);
}

function joinPath(dir: string, name: string): string {
  const folder = dir.trim();
  if (!folder) return name;
  const separator = folder.includes("\\") && !folder.includes("/") ? "\\" : "/";
  return `${folder.replace(/[\\/]+$/, "")}${separator}${name}`;
}

export function EpubMetadataPage({ onEditContent }: { onEditContent?: (path: string) => void } = {}) {
  const messages = useMessages();
  const text = messages.epubMetadataTool;
  const sections = messages.generalTools.sections;
  const [inputPath, setInputPath] = useLocalState(INPUT_LOCAL_KEY, "");
  const [outputFolderPath, setOutputFolderPath] = useLocalState(
    OUTPUT_FOLDER_LOCAL_KEY,
    "",
  );
  const [coverPath, setCoverPath] = useLocalState(COVER_LOCAL_KEY, "");
  const [coverPreviewUrl, setCoverPreviewUrl] = useState("");
  const [title, setTitle] = useState("");
  const [author, setAuthor] = useState("");
  const [description, setDescription] = useState("");
  const [syncOutputFilename, setSyncOutputFilename] = useState(true);
  const [customOutputFilename, setCustomOutputFilename] = useState("");
  const [compressOutput, setCompressOutput] = useState(false);
  const [info, setInfo] = useState<EpubMetadataInfo | null>(null);
  const [result, setResult] = useState<EpubMetadataApplyResult | null>(null);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const resolvedOutputFolder =
    outputFolderPath.trim() || defaultOutputFolder(inputPath);
  const resolvedOutputFilename = syncOutputFilename
    ? filenameFromTitle(title, inputPath)
    : normalizeOutputFilename(customOutputFilename, title, inputPath);
  const resolvedOutputPath = joinPath(
    resolvedOutputFolder,
    resolvedOutputFilename,
  );

  const loadMetadata = async (path: string, resetOutputPath = false) => {
    setActionError(null);
    setFeedback(null);
    setResult(null);
    setLoading(true);
    try {
      const next = await epubMetadataBridge.read(path);
      setInputPath(path);
      setInfo(next);
      setTitle(next.title);
      setAuthor(next.authors.join(", "));
      setDescription(next.description ?? "");
      setCoverPath("");
      setCoverPreviewUrl(next.cover_preview_data_url);
      setSyncOutputFilename(true);
      setCustomOutputFilename(filenameFromTitle(next.title, path));
      if (resetOutputPath || !outputFolderPath.trim()) {
        setOutputFolderPath(defaultOutputFolder(path));
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        setActionError(error);
      } else {
        throw error;
      }
    } finally {
      setLoading(false);
    }
  };

  const handleChooseInput = async () => {
    try {
      const selected = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (selected.path) await loadMetadata(selected.path, true);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handleChooseOutputFolder = async () => {
    try {
      const selected = await dialogsBridge.chooseOutputDirectory(
        resolvedOutputFolder || undefined,
      );
      if (selected.path) setOutputFolderPath(selected.path);
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handleChooseCover = async () => {
    try {
      const selected = await dialogsBridge.chooseImageFile(coverPath || undefined);
      if (selected.path) {
        setCoverPath(selected.path);
        const preview = await epubMetadataBridge.coverPreview(selected.path);
        setCoverPreviewUrl(preview.data_url);
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const applyMetadata = async (overwrite: boolean, probe = false) => {
    setActionError(null);
    setFeedback(null);
    setLoading(true);
    try {
      const next = await epubMetadataBridge.apply(
        inputPath,
        resolvedOutputPath,
        title,
        author,
        coverPath,
        overwrite,
        compressOutput,
        description,
      );
      setResult(next);
      setFeedback(next.compressed ? text.savedCompressed : text.saved);
      setInfo(await epubMetadataBridge.read(next.output_path));
    } catch (error) {
      if (BridgeError.isBridgeError(error)) {
        if (
          probe &&
          !overwrite &&
          /confirm overwrite first/i.test(error.message)
        ) {
          setLoading(false);
          const confirmed = await askConfirm(
            messages.txtToEpubTool.overwriteConfirm.replace("{path}", resolvedOutputPath),
          );
          if (confirmed) await applyMetadata(true);
          return;
        }
        setActionError(error);
      } else {
        throw error;
      }
    } finally {
      setLoading(false);
    }
  };

  const handleApplyRequest = async () => {
    if (!inputPath.trim() || !resolvedOutputPath.trim()) return;
    if (isSamePath(inputPath, resolvedOutputPath)) {
      if (await askConfirm(text.overwriteOriginal.replace("{path}", resolvedOutputPath))) {
        await applyMetadata(true);
      }
      return;
    }
    await applyMetadata(false, true);
  };

  const handleRevealOutput = async () => {
    const path = result?.output_path || resolvedOutputPath;
    if (!path.trim()) return;
    try {
      await dialogsBridge.revealFile(path);
      setFeedback(null);
    } catch {
      const folder = outputFolder(path) || resolvedOutputFolder;
      if (!folder) return;
      await dialogsBridge.openDirectory(folder);
    }
  };

  return (
    <ToolLayout
      title={text.title}
      help={text.sub}
      error={actionError}
      status={loading ? messages.status.running : feedback}
      options={
        <>
          <OptionGroup title={sections.files} fields>
            <FileField
              label={text.inputFile}
              value={inputPath}
              onChange={(path) => {
                setInputPath(path);
                setInfo(null);
                setResult(null);
                setFeedback(null);
              }}
              chooseLabel={text.chooseEpub}
              onChoose={() => void handleChooseInput()}
              disabled={loading}
            />
            {info ? (
              <div className={toolStyles.line}>
                <span>{text.structure}</span>
                <Outcome status={result?.outcome ?? info.structure_check.status} text={text} />
              </div>
            ) : null}
            {onEditContent ? (
              <OptionRow
                icon={<BookOpen size={16} />}
                label={text.editContent}
                opens
                disabled={!inputPath || loading}
                onClick={() => onEditContent(result?.output_path || inputPath.trim())}
              />
            ) : null}
          </OptionGroup>
          <OptionGroup title={sections.output} fields>
            <FileField
              label={text.outputFolder}
              value={outputFolderPath}
              onChange={setOutputFolderPath}
              chooseLabel={text.chooseOutputFolder}
              onChoose={() => void handleChooseOutputFolder()}
              icon={<FolderOpen size={16} />}
              fallback={defaultOutputFolder(inputPath)}
            />
            <ToggleSwitch
              label={text.syncFilenameWithTitle}
              checked={syncOutputFilename}
              onChange={(checked) => {
                setSyncOutputFilename(checked);
                if (!checked && !customOutputFilename.trim()) {
                  setCustomOutputFilename(filenameFromTitle(title, inputPath));
                }
              }}
            />
            {!syncOutputFilename ? (
              <Field label={text.outputFilename}>
                <input
                  type="text"
                  value={customOutputFilename}
                  onChange={(event) => setCustomOutputFilename(event.target.value)}
                  placeholder={filenameFromTitle(title, inputPath)}
                />
              </Field>
            ) : null}
            <ToggleSwitch
              label={text.compressOutput}
              checked={compressOutput}
              onChange={setCompressOutput}
            />
            {info ? (
              <div className={toolStyles.outputPath}>
                <span>{text.generatedOutput}</span>
                <CompactPath value={resolvedOutputPath} copyLabel={messages.common.copyPath} />
              </div>
            ) : null}
          </OptionGroup>
        </>
      }
      actions={
        <>
          <Button variant="quiet" onClick={handleRevealOutput} disabled={!result}>
            {text.openOutput}
          </Button>
          <Button
            variant="quiet"
            onClick={() => void loadMetadata(inputPath.trim())}
            disabled={!inputPath.trim() || loading}
          >
            {text.read}
          </Button>
          <Button onClick={() => void handleApplyRequest()} disabled={!info || !resolvedOutputPath || loading}>
            {text.apply}
          </Button>
        </>
      }
    >
      {info ? (
        <div className={styles.editor}>
          <div className={styles.cover}>
            <div className={styles.coverBox}>
              {coverPreviewUrl ? (
                <img src={coverPreviewUrl} alt={text.currentCover} />
              ) : (
                <span>{info.has_cover ? text.coverPresent : text.coverMissing}</span>
              )}
            </div>
            {info.cover_archive_path ? (
              <CompactPath
                className={toolStyles.muted}
                value={info.cover_archive_path}
                copyLabel={messages.common.copyPath}
              />
            ) : null}
            <FileField
              label={text.coverFile}
              value={coverPath}
              onChange={(path) => {
                setCoverPath(path);
                if (!path.trim()) setCoverPreviewUrl(info.cover_preview_data_url);
              }}
              chooseLabel={text.chooseCover}
              onChoose={() => void handleChooseCover()}
              icon={<Image size={16} />}
            />
          </div>
          <div className={styles.fields}>
            <Field label={text.titleLabel}>
              <input type="text" value={title} onChange={(event) => setTitle(event.target.value)} />
            </Field>
            <Field label={text.authorLabel}>
              <input type="text" value={author} onChange={(event) => setAuthor(event.target.value)} />
            </Field>
            <Field label={text.descriptionLabel}>
              <textarea value={description} onChange={(event) => setDescription(event.target.value)} rows={8} />
            </Field>
          </div>
        </div>
      ) : (
        <ToolEmpty>{text.noMetadata}</ToolEmpty>
      )}
    </ToolLayout>
  );
}
