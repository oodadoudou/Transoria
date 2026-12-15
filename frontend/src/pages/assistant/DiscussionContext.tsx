import { MessageCircleQuestion } from "lucide-react";
import { createContext, useContext } from "react";
import { useMessages } from "@/locales";
import styles from "./Panels.module.css";

export const DiscussionContext = createContext<((key: string) => void) | null>(null);

export function AskButton({ threadKey }: { threadKey: string }) {
  const open = useContext(DiscussionContext);
  const label = useMessages().assistant.askAgain;
  if (!open) return null;
  return (
    <button className={styles.action} type="button" aria-label={label} title={label}
      onClick={(event) => { event.stopPropagation(); open(threadKey); }}>
      <MessageCircleQuestion size={15} />
    </button>
  );
}
