import type { ReactNode } from "react";
import { FolderOpen, X } from "lucide-react";

import { Field } from "@/components/Field";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import styles from "./EpubEditorDialog.module.css";

export const dialogStyles = styles;

export function EditorDialog({ title, size = "md", busy = false, onClose, footer, children }: {
  title: string;
  size?: "md" | "lg" | "xl";
  busy?: boolean;
  onClose: () => void;
  footer?: ReactNode;
  children?: ReactNode;
}) {
  const close = useMessages().common.close;
  useEscapeKey(() => { if (!busy) onClose(); });
  return (
    <ModalOverlay className={styles.overlay}>
      <section className={`${styles.dialog} ${styles[size]}`} data-editor-dialog role="dialog" aria-modal="true" aria-label={title}>
        <header className={styles.header}>
          <h3 className={styles.title}>{title}</h3>
          <IconButton label={close} disabled={busy} onClick={onClose}><X size={16} /></IconButton>
        </header>
        {children ? <div className={styles.body}>{children}</div> : null}
        {footer ? <footer className={styles.footer}>{footer}</footer> : null}
      </section>
    </ModalOverlay>
  );
}

export function PathField({ label, value, onChange, onChoose, disabled }: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  onChoose?: () => void;
  disabled?: boolean;
}) {
  const chooseFile = useMessages().epubContentTool.chooseFile;
  return (
    <Field label={label}>
      <span className={styles.path}>
        <input value={value} title={value || undefined} spellCheck={false} onChange={(event) => onChange(event.target.value)} />
        {onChoose ? <IconButton label={chooseFile} disabled={disabled} onClick={onChoose}><FolderOpen size={16} /></IconButton> : null}
      </span>
    </Field>
  );
}
