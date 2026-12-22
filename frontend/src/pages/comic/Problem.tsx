import { CircleAlert, X } from "lucide-react";
import type { BridgeError } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import type { Messages } from "@/locales/types";
import { useComicStore } from "./useComicStore";
import styles from "./comic.module.css";

export function problemText(error: BridgeError, messages: Messages): string {
  const known: Record<string, string> = messages.comic.errors;
  return known[error.code.replace("comic.", "")] ?? error.message;
}

export function Problem() {
  const messages = useMessages();
  const { error, clearError } = useComicStore();
  if (!error) return null;
  return (
    <div className={styles.problem} role="alert">
      <CircleAlert size={16} aria-hidden />
      <span>{problemText(error, messages)}</span>
      <IconButton size="sm" label={messages.comic.close} onClick={clearError}>
        <X size={14} />
      </IconButton>
    </div>
  );
}
