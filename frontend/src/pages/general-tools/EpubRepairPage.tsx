import { useState } from "react";

import {
  BridgeError,
  dialogsBridge,
  epubRepairBridge,
  type EpubRepairPreview,
  type EpubRepairResult,
} from "@/bridge";
import { Button } from "@/components/Button";
import { CompactPath } from "@/components/CompactPath";
import { useMessages } from "@/locales";
import { useLocalState } from "@/utils/localState";
import { FolderOpen } from "lucide-react";
import { OptionGroup } from "@/components/Options";
import { FileField, Outcome, ToolEmpty, ToolLayout, ToolStats, toolStyles } from "./ToolLayout";

const INPUT_LOCAL_KEY = "transoria.generalTools.epubRepair.inputPath";
const OUTPUT_FOLDER_LOCAL_KEY = "transoria.generalTools.epubRepair.outputFolder";

function splitPath(path: string): { dir: string; name: string } {
  const index = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  if (index < 0) return { dir: "", name: path };
  return { dir: path.slice(0, index + 1), name: path.slice(index + 1) };
}

function joinPath(dir: string, name: string): string {
  const folder = dir.trim();
  if (!folder) return name;
  const separator = folder.includes("\\") && !folder.includes("/") ? "\\" : "/";
  return `${folder.replace(/[\\/]+$/, "")}${separator}${name}`;
}

function defaultOutputFolder(inputPath: string): string {
  return splitPath(inputPath.trim()).dir.replace(/[\\/]$/, "");
}

function repairedFilename(inputPath: string): string {
  const fallback = splitPath(inputPath.trim()).name.replace(/\.epub$/i, "");
  return fallback ? `${fallback}-repaired.epub` : "repaired.epub";
}

export function EpubRepairPage() {
  const messages = useMessages();
  const text = messages.epubRepairTool;
  const sections = messages.generalTools.sections;
  const [inputPath, setInputPath] = useLocalState(INPUT_LOCAL_KEY, "");
  const [outputFolderPath, setOutputFolderPath] = useLocalState(
    OUTPUT_FOLDER_LOCAL_KEY,
    "",
  );
  const [result, setResult] = useState<EpubRepairResult | null>(null);
  const [preview, setPreview] = useState<EpubRepairPreview | null>(null);
  const [actionError, setActionError] = useState<BridgeError | null>(null);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const resolvedOutputFolder =
    outputFolderPath.trim() || defaultOutputFolder(inputPath);
  const resolvedOutputPath = joinPath(
    resolvedOutputFolder,
    repairedFilename(inputPath),
  );

  const handleChooseInput = async () => {
    try {
      const selected = await dialogsBridge.chooseEpubFile(inputPath || undefined);
      if (selected.path) {
        setInputPath(selected.path);
        setPreview(null);
        setResult(null);
        if (!outputFolderPath.trim()) {
          setOutputFolderPath(defaultOutputFolder(selected.path));
        }
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handleChooseOutputFolder = async () => {
    try {
      const selected = await dialogsBridge.chooseOutputDirectory(
        resolvedOutputFolder || undefined,
      );
      if (selected.path) {
        setOutputFolderPath(selected.path);
        setPreview(null);
        setResult(null);
      }
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
    }
  };

  const handlePreview = async () => {
    if (!inputPath.trim() || !resolvedOutputPath.trim()) return;
    setActionError(null);
    setFeedback(null);
    setResult(null);
    setLoading(true);
    try {
      setPreview(await epubRepairBridge.preview(inputPath, resolvedOutputPath));
    } catch (error) {
      if (BridgeError.isBridgeError(error)) setActionError(error);
      else throw error;
    } finally {
      setLoading(false);
    }
  };

  const handleRepair = async () => {
    if (!inputPath.trim() || !resolvedOutputPath.trim()) return;
    setActionError(null);
    setFeedback(null);
    setLoading(true);
    try {
      const next = await epubRepairBridge.apply(
        inputPath,
        resolvedOutputPath,
        false,
      );
      setResult(next);
      setFeedback(text.repaired);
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

  const handleRevealOutput = async () => {
    const path = result?.output_path || resolvedOutputPath;
    if (!path.trim()) return;
    try {
      await dialogsBridge.revealFile(path);
      setFeedback(null);
    } catch {
      const folder = splitPath(path).dir || resolvedOutputFolder;
      if (folder) await dialogsBridge.openDirectory(folder);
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
          <OptionGroup title={sections.source} fields>
            <FileField
              label={text.inputFile}
              value={inputPath}
              onChange={(path) => {
                setInputPath(path);
                setPreview(null);
                setResult(null);
              }}
              chooseLabel={text.chooseEpub}
              onChoose={() => void handleChooseInput()}
              disabled={loading}
            />
          </OptionGroup>
          <OptionGroup title={sections.output} fields>
            <FileField
              label={text.outputFolder}
              value={outputFolderPath}
              onChange={(path) => {
                setOutputFolderPath(path);
                setPreview(null);
                setResult(null);
              }}
              chooseLabel={text.chooseOutputFolder}
              onChoose={() => void handleChooseOutputFolder()}
              icon={<FolderOpen size={16} />}
              disabled={loading}
              fallback={defaultOutputFolder(inputPath)}
            />
            <div className={toolStyles.outputPath}>
              <span>{text.generatedOutput}</span>
              <CompactPath
                value={inputPath.trim() ? result?.output_path ?? resolvedOutputPath : ""}
                copyLabel={messages.common.copyPath}
              />
            </div>
          </OptionGroup>
        </>
      }
      actions={
        <>
          <Button variant="quiet" onClick={handleRevealOutput} disabled={!result}>
            {text.openOutput}
          </Button>
          <Button variant="quiet" onClick={handlePreview} disabled={!inputPath || loading}>
            {text.preview}
          </Button>
          <Button
            onClick={handleRepair}
            disabled={!preview || preview.output_path !== resolvedOutputPath || loading}
          >
            {text.repair}
          </Button>
        </>
      }
    >
      {result ? (
        <>
          <ToolStats
            items={[
              { label: text.scanned, value: String(result.documents_scanned) },
              { label: text.repairedFiles, value: String(result.documents_repaired) },
            ]}
          />
          <dl className={toolStyles.facts}>
            <div><dt>{text.htmlScanned}</dt><dd>{result.html_files_scanned}</dd></div>
            <div><dt>{text.xmlRepaired}</dt><dd>{result.xml_files_repaired}</dd></div>
            <div><dt>{text.voidContainers}</dt><dd>{result.void_containers_repaired}</dd></div>
            <div><dt>{text.wrappersAdded}</dt><dd>{result.document_wrappers_added}</dd></div>
            <div><dt>{text.currentLabel}</dt><dd><Outcome status={result.outcome} text={text} /></dd></div>
          </dl>
        </>
      ) : preview ? (
        <>
          <ToolStats
            items={[
              { label: text.scanned, value: String(preview.documents_scanned) },
              { label: text.toRepair, value: String(preview.documents_to_repair) },
            ]}
          />
          <dl className={toolStyles.facts}>
            <div>
              <dt>{text.structure}</dt>
              <dd><Outcome status={preview.structure_check.status} text={text} /></dd>
            </div>
          </dl>
        </>
      ) : (
        <ToolEmpty>{text.noResult}</ToolEmpty>
      )}
    </ToolLayout>
  );
}
