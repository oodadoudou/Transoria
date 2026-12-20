import { useRef, type ReactNode } from "react";
import { Plus } from "lucide-react";
import { useMessages } from "@/locales";
import { Button } from "./Button";
import { SearchField } from "./SearchField";
import { useSearchShortcut } from "./useSearchShortcut";
import styles from "./RuleToolbar.module.css";

interface RuleToolbarProps {
  query: string;
  onQueryChange: (query: string) => void;
  summary: ReactNode;
  /** Text buttons at the right, before the primary one. */
  children?: ReactNode;
  addLabel?: string;
  onAdd?: () => void;
}

export function RuleToolbar({
  query,
  onQueryChange,
  summary,
  children,
  addLabel,
  onAdd,
}: RuleToolbarProps) {
  const searchLabel = useMessages().common.search;
  const search = useRef<HTMLInputElement>(null);
  useSearchShortcut(() => search.current?.focus());
  return (
    <div className={styles.toolbar}>
      <SearchField
        ref={search}
        className={styles.search}
        label={searchLabel}
        value={query}
        onChange={onQueryChange}
      />
      <div className={styles.summary}>{summary}</div>
      <div className={styles.actions}>
        {children}
        {onAdd ? (
          <Button icon={<Plus size={16} />} onClick={onAdd}>
            {addLabel}
          </Button>
        ) : null}
      </div>
    </div>
  );
}
