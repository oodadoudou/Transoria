import { Copy } from "lucide-react";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { useToastStore } from "@/store/useToastStore";
import styles from "./AssistantPage.module.css";

export function useCopy() {
  const { copyDone, copyFailed } = useMessages().requestLog;
  return async (text: string) => {
    const notify = useToastStore.getState().push;
    try {
      await navigator.clipboard.writeText(text);
      notify({ variant: "success", title: copyDone, durationMs: 1200 });
    } catch {
      notify({ variant: "error", title: copyFailed });
    }
  };
}

export function CopyMessageButton({ text, label }: { text: string; label: string }) {
  const copy = useCopy();
  return (
    <IconButton size="sm" className={styles.copyMessage} label={label} onClick={() => void copy(text)}>
      <Copy size={14} aria-hidden="true" />
    </IconButton>
  );
}
