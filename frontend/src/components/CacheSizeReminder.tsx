import { X } from "lucide-react";
import { useEffect, useState } from "react";
import { ModalOverlay } from "@/components/ModalOverlay";

import { dialogsBridge, tasksBridge } from "@/bridge";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { format, useMessages } from "@/locales";
import { useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";

import modalStyles from "./GlossaryExportModal.module.css";

const CACHE_REMINDER_THRESHOLD_BYTES = 1024 * 1024 * 1024;
const DISMISSED_KEY = "transoria.cache-size-reminder.dismissed";

function formatBytes(bytes: number): string {
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function CacheSizeReminder() {
  const labels = useMessages().appSettingsExtra;
  const hydrated = useSettingsStore((state) => state.hydrated);
  const navigate = useTaskStore((state) => state.navigate);
  const [cacheInfo, setCacheInfo] = useState<{
    bytes: number;
    root: string;
  } | null>(null);

  useEffect(() => {
    if (!hydrated) return;
    if (window.sessionStorage.getItem(DISMISSED_KEY) === "1") return;

    let cancelled = false;
    void tasksBridge
      .summarizeCaches()
      .then((summary) => {
        if (cancelled) return;
        if (summary.total_bytes >= CACHE_REMINDER_THRESHOLD_BYTES) {
          setCacheInfo({
            bytes: summary.total_bytes,
            root: summary.cache_root,
          });
        }
      })
      .catch(() => {});

    return () => {
      cancelled = true;
    };
  }, [hydrated]);

  const dismiss = () => {
    window.sessionStorage.setItem(DISMISSED_KEY, "1");
    setCacheInfo(null);
  };
  useEscapeKey(dismiss, cacheInfo !== null);

  if (cacheInfo === null) return null;

  return (
    <ModalOverlay className={modalStyles.overlay} role="presentation">
      <section
        aria-labelledby="cache-size-reminder-title"
        aria-modal="true"
        className={modalStyles.modal}
        role="alertdialog"
      >
        <header className={modalStyles.header}>
          <h2 className={modalStyles.title} id="cache-size-reminder-title">
            {labels.cacheLargeTitle}
          </h2>
          <button
            aria-label={labels.cacheLargeLater}
            className={modalStyles.close}
            onClick={dismiss}
            type="button"
          >
            <X size={16} aria-hidden />
          </button>
        </header>
        <div className={modalStyles.body}>
          <p className={modalStyles.hint}>
            {format(labels.cacheLargeBody, {
              size: formatBytes(cacheInfo.bytes),
            })}
          </p>
          <div className={modalStyles.choices}>
            <button
              className={modalStyles.choice}
              onClick={() => {
                dismiss();
                navigate({ module: "app-settings", page: "general" });
              }}
              type="button"
            >
              <span className={modalStyles.choiceText}>
                <span className={modalStyles.choiceLabel}>
                  {labels.cacheLargeOpenSettings}
                </span>
              </span>
            </button>
            <button
              className={modalStyles.choice}
              onClick={() => {
                void dialogsBridge.openDirectory(cacheInfo.root).catch(() => {});
              }}
              type="button"
            >
              <span className={modalStyles.choiceText}>
                <span className={modalStyles.choiceLabel}>
                  {labels.cacheOpenAction}
                </span>
              </span>
            </button>
          </div>
        </div>
        <footer className={modalStyles.footer}>
          <button className={modalStyles.cancel} onClick={dismiss} type="button">
            {labels.cacheLargeLater}
          </button>
        </footer>
      </section>
    </ModalOverlay>
  );
}
