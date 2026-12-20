import { useMemo } from "react";

import type { TxtToEpubStyle } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { useSettingsStore } from "@/store/useSettingsStore";
import { X } from "lucide-react";
import styles from "./TxtToEpubPage.module.css";

type ToolText = ReturnType<typeof useMessages>["txtToEpubTool"];

export const VISIBLE_STYLE_IDS = new Set([
  "basic:classic",
  "basic:clean",
  "basic:eyecare",
  "basic:modern",
  "basic:minimal",
  "basic:literary",
  "basic:compact",
  "basic:spacious",
  "basic:double_line",
  "basic:sans_clean",
  "basic:framed",
  "basic:sidebar",
  "basic:structure_lines",
  "basic:reader_modern",
  "enhanced:soft_structure",
]);
const EN_STYLE_LABELS: Record<string, string> = {
  classic: "Classic",
  clean: "Clean",
  contrast: "High contrast",
  elegant: "Elegant",
  eyecare: "Eye care",
  fantasy: "Fantasy",
  geometric: "Geometric",
  geometric_frame: "Geometric frame",
  grayscale: "Grayscale",
  line_hierarchy: "Line hierarchy",
  linear: "Linear",
  minimal: "Minimal",
  minimal_grid: "Minimal grid",
  minimal_linear: "Minimal linear",
  minimal_modern: "Modern minimal",
  modern: "Modern",
  monochrome: "Monochrome",
  literary: "Literary",
  compact: "Compact",
  spacious: "Spacious",
  double_line: "Double line title",
  sans_clean: "Clean sans",
  framed: "Framed title",
  sidebar: "Sidebar emphasis",
  structure_lines: "Structure lines",
  reader_modern: "Reader modern",
  soft_structure: "Soft structure",
  soft: "Soft",
  structured_minimal: "Structured minimal",
  warm: "Warm",
};
const ZH_STYLE_LABELS: Record<string, string> = {
  classic: "经典",
  clean: "清爽",
  eyecare: "护眼",
  modern: "现代",
  minimal: "极简",
  literary: "文学排版",
  compact: "紧凑阅读",
  spacious: "宽松阅读",
  double_line: "双线标题",
  sans_clean: "无衬线清爽",
  framed: "框线章名",
  sidebar: "侧栏强调",
  structure_lines: "结构简约",
  reader_modern: "阅读器现代",
  soft_structure: "浅底结构",
};

export function TxtToEpubStyleDialog({ css, activeCss, error, onEdit, onFocus, onClose }: {
  css: string;
  activeCss: string;
  error: string;
  onEdit: (css: string) => void;
  onFocus: () => void;
  onClose: () => void;
}) {
  const messages = useMessages();
  const text = messages.txtToEpubTool;
  const dark = useSettingsStore((state) => state.app.draft?.color_theme === "dark");
  const preview = useMemo(() => previewDocument(activeCss, text, dark), [activeCss, text, dark]);
  useEscapeKey(onClose);
  return (
    <ModalOverlay className={styles.overlay} onClick={onClose}>
      <div
        className={styles.styleDialog}
        role="dialog"
        aria-modal="true"
        aria-label={text.stylePreviewTitle}
        onClick={(event) => event.stopPropagation()}
      >
        <div className={styles.dialogHeader}>
          <h2>{text.stylePreviewTitle}</h2>
          <IconButton label={messages.common.close} onClick={onClose}><X size={16} /></IconButton>
        </div>
        <div className={styles.cssGrid}>
          <textarea
            aria-label={text.customCss}
            value={css}
            onFocus={onFocus}
            onChange={(event) => onEdit(event.target.value)}
            spellCheck={false}
          />
          <iframe title={text.stylePreviewTitle} srcDoc={preview} />
        </div>
        {error ? <div className={styles.cssError} role="alert">{error}</div> : null}
      </div>
    </ModalOverlay>
  );
}

export function validateCss(css: string, text: ToolText): string {
  const lowered = css.toLowerCase();
  if (!css.trim()) return "";
  if (lowered.includes("@import")) return text.cssImportBlocked;
  if (/url\(\s*['"]?\s*(https?:|file:|\/)/.test(lowered)) {
    return text.cssUrlBlocked;
  }
  return "";
}

export function displayStyle(
  style: TxtToEpubStyle,
  englishUi: boolean,
): { label: string; groupLabel: string } {
  const [, key = style.id] = style.id.split(":");
  if (!englishUi) {
    return {
      label: ZH_STYLE_LABELS[key] ?? style.label,
      groupLabel: style.id.startsWith("enhanced:")
        ? "增强样式"
        : "通用兼容样式",
    };
  }
  return {
    label: EN_STYLE_LABELS[key] ?? style.label,
    groupLabel: style.id.startsWith("enhanced:")
      ? "Enhanced style"
      : "Compatible style",
  };
}

function previewDocument(
  css: string,
  text: ToolText,
  dark: boolean,
): string {
  return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>${css}</style>
<style>body{padding:24px;max-width:520px;margin:0 auto;background:${dark ? "transparent" : "#fffaf3"};color:#2a2620}</style>
</head>
<body>
  <h1>${escapeHtml(text.previewHeading1)}</h1>
  <h2>${escapeHtml(text.previewHeading2)}</h2>
  <h3>${escapeHtml(text.previewHeading3)}</h3>
  <h4>${escapeHtml(text.previewHeading4)}</h4>
  <p>${escapeHtml(text.previewParagraph1)}</p>
  <p>${escapeHtml(text.previewParagraph2)}</p>
</body>
</html>`;
}

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
