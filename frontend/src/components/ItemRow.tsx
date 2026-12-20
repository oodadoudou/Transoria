import type { ReactNode } from "react";
import { Copy, Eye, Pencil, Trash2 } from "lucide-react";
import { format, useMessages } from "@/locales";
import { askConfirm } from "./confirm";
import { IconButton } from "./IconButton";
import styles from "./ItemRow.module.css";

interface ItemRowProps {
  name: string;
  meta: string;
  metaTitle?: string;
  badge?: string;
  /** Adds a radio; omit `onSelect` for a row that only states the current choice. */
  selected?: boolean;
  onSelect?: () => void;
  onEdit?: () => void;
  readOnly?: boolean;
  onDuplicate?: () => void;
  onDelete?: () => void;
}

export function ItemList({ children }: { children: ReactNode }) {
  return <div className={styles.list}>{children}</div>;
}

export function ItemRow({
  name,
  meta,
  metaTitle = meta,
  badge,
  selected,
  onSelect,
  onEdit,
  readOnly = false,
  onDuplicate,
  onDelete,
}: ItemRowProps) {
  const labels = useMessages().rowMenu;
  const text = (
    <span className={styles.text}>
      <span className={styles.name} title={name}>
        {name}
      </span>
      <span className={styles.meta} title={metaTitle}>
        {meta}
      </span>
    </span>
  );
  return (
    <div
      className={`${styles.row} ${selected ? styles.selected : ""}`.trim()}
      onDoubleClick={onEdit}
    >
      {selected === undefined ? (
        <div className={styles.body}>{text}</div>
      ) : (
        <button
          type="button"
          role="radio"
          aria-checked={selected}
          disabled={!onSelect}
          className={styles.body}
          onClick={onSelect}
        >
          <span className={styles.radio} aria-hidden />
          {text}
        </button>
      )}
      {badge ? <span className={styles.badge}>{badge}</span> : null}
      {onEdit ? (
        <div className={styles.actions} onDoubleClick={(event) => event.stopPropagation()}>
          <IconButton label={readOnly ? labels.view : labels.edit} onClick={onEdit}>
            {readOnly ? <Eye size={16} /> : <Pencil size={16} />}
          </IconButton>
          {onDuplicate ? (
            <IconButton label={labels.duplicate} onClick={onDuplicate}>
              <Copy size={16} />
            </IconButton>
          ) : null}
          {onDelete ? (
            <IconButton
              label={labels.delete}
              onClick={() => {
                void askConfirm(format(labels.deleteConfirm, { name })).then((ok) => {
                  if (ok) onDelete();
                });
              }}
            >
              <Trash2 size={16} />
            </IconButton>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
