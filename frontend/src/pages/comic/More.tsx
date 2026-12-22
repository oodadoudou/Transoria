import type { ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import styles from "./comic.module.css";

interface MoreProps {
  label: string;
  /** What is set in there, so that nothing takes effect unseen. */
  summary?: string;
  isOpen: boolean;
  onToggle: (isOpen: boolean) => void;
  children: ReactNode;
}

export function More({ label, summary, isOpen, onToggle, children }: MoreProps) {
  return (
    <div className={styles.more}>
      <button type="button" className={styles.moreHead} aria-expanded={isOpen} onClick={() => onToggle(!isOpen)}>
        <ChevronRight size={16} aria-hidden />
        {label}
        {summary && !isOpen ? <span className={styles.quiet}>{summary}</span> : null}
      </button>
      {isOpen ? <div className={styles.moreBody}>{children}</div> : null}
    </div>
  );
}
