import { useEffect, useRef, useState, type ReactNode } from "react";
import { Copy, FileSearch, FolderOpen, List } from "lucide-react";

import { dialogsBridge } from "@/bridge";
import { CompactPath } from "@/components/CompactPath";
import { OptionGroup, OptionRow } from "@/components/Options";
import { useMessages } from "@/locales";
import { asBridgeError } from "@/store/useRuntimeStore";
import { FailureReason, toolStyles } from "./ToolLayout";

interface ResultText {
  artifactsLabel: string;
  openOutputFolder: string;
  copyOutputPaths: string;
  copyOutputPathsDone: string;
}

/** What to do with the files of a finished run. */
export function ToolResults({ text, folder, files, reveal, report, children }: {
  text: ResultText;
  folder: string;
  files: string[];
  reveal?: string;
  report?: { label: string; onClick: () => void };
  children?: ReactNode;
}) {
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  // Finished files belong in view even when the options above fill the panel.
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, []);
  const attempt = async (action: () => Promise<unknown>) => {
    try {
      await action();
      setError(null);
    } catch (cause) {
      setError(asBridgeError(cause).message);
    }
  };
  return (
    <OptionGroup title={text.artifactsLabel}>
      {children}
      {report ? (
        <OptionRow
          icon={<List size={16} />}
          label={report.label}
          opens
          onClick={report.onClick}
        />
      ) : null}
      <OptionRow
        icon={<FolderOpen size={16} />}
        label={text.openOutputFolder}
        disabled={!folder}
        onClick={() => void attempt(() => dialogsBridge.openDirectory(folder))}
      />
      {reveal ? (
        <OptionRow
          icon={<FileSearch size={16} />}
          label={reveal}
          disabled={files.length === 0}
          onClick={() => void attempt(() => dialogsBridge.revealFile(files[0]))}
        />
      ) : null}
      <OptionRow
        icon={<Copy size={16} />}
        label={copied ? text.copyOutputPathsDone : text.copyOutputPaths}
        disabled={files.length === 0}
        onClick={() => void attempt(async () => {
          await navigator.clipboard.writeText(files.join("\n"));
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1600);
        })}
      />
      <div ref={end} />
      {error ? <div className={toolStyles.error} role="alert"><FailureReason message={error} detail /></div> : null}
    </OptionGroup>
  );
}

export function OutputFiles({ files }: { files: string[] }) {
  const copyLabel = useMessages().common.copyPath;
  if (files.length === 0) return null;
  return (
    <ul className={toolStyles.files}>
      {files.map((path) => (
        <li key={path}><CompactPath value={path} copyLabel={copyLabel} /></li>
      ))}
    </ul>
  );
}
