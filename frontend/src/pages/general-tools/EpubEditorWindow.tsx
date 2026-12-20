import { lazy, Suspense, useEffect, useState } from "react";
import { Maximize } from "lucide-react";
import { nativeEditor } from "@/bridge/native";
import { ConfirmHost } from "@/components/confirm";
import { IconButton } from "@/components/IconButton";
import { useI18n, useMessages } from "@/locales";
import { useSettingsStore } from "@/store/useSettingsStore";
import styles from "./EpubToolsPage.module.css";

const Content = lazy(() => import("./EpubContentPage").then((module) => ({ default: module.EpubContentPage })));

export function EpubEditorWindow() {
  const messages = useMessages();
  const hydrate = useSettingsStore((state) => state.hydrate);
  const hydrated = useSettingsStore((state) => state.hydrated);
  const settings = useSettingsStore((state) => state.app.draft);
  const setLocale = useI18n((state) => state.setLocale);
  const [error, setError] = useState("");
  const initialPath = new URLSearchParams(window.location.search).get("path") ?? "";
  useEffect(() => { void hydrate(); }, [hydrate]);
  useEffect(() => {
    if (settings?.interface_language) setLocale(settings.interface_language);
    document.documentElement.dataset.theme = settings?.color_theme ?? "light";
    document.documentElement.classList.add("transoria-epub-editor-open");
    return () => document.documentElement.classList.remove("transoria-epub-editor-open");
  }, [settings?.interface_language, settings?.color_theme, setLocale]);
  const operate = (action: () => Promise<void>) => { void action().catch((cause) => setError(String(cause))); };
  const fullscreen = messages.epubContentTool.toggleFullscreen;
  return <section className={styles.editorWindow} aria-label={messages.generalTools.epubContent.title}>
    <ConfirmHost />
    {error ? <div className={styles.windowError} role="alert">{error}</div> : null}
    {hydrated ? <Suspense fallback={null}><Content initialPath={initialPath} onClose={() => operate(nativeEditor.close)}
      windowActions={<IconButton label={fullscreen} onClick={() => operate(nativeEditor.toggleFullscreen)}><Maximize size={16} /></IconButton>} /></Suspense> : null}
  </section>;
}
