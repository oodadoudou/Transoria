import { Copy } from "lucide-react";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { useToastStore } from "@/store/useToastStore";
import styles from "./AssistantPage.module.css";

export function CopyMessageButton({ text, label }: { text: string; label: string }) {
  const { copyDone, copyFailed } = useMessages().requestLog;
  const copy = async () => {
    const notify = useToastStore.getState().push;
    try {
      await navigator.clipboard.writeText(text);
      notify({ variant: "success", title: copyDone, durationMs: 1200 });
    } catch {
      notify({ variant: "error", title: copyFailed });
    }
  };

  return (
    <IconButton size="sm" className={styles.copyMessage} label={label} onClick={copy}>
      <Copy size={14} aria-hidden="true" />
    </IconButton>
  );
}
