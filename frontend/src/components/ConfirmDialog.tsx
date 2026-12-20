import { useEffect, useRef, useState } from "react";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { Button } from "./Button";
import styles from "./ConfirmDialog.module.css";

interface ConfirmDialogProps {
  title?: string;
  body: string;
  confirm: string;
  cancel: string;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({ title, body, confirm, cancel, onConfirm, onCancel }: ConfirmDialogProps) {
  useEscapeKey(onCancel);
  const [opener] = useState(() => document.activeElement);
  const dialog = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const node = dialog.current;
    return () => {
      // Still mounted means a development-mode effect replay, not a close.
      if (!node?.isConnected && opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, [opener]);
  return (
    <ModalOverlay
      className={styles.overlay}
      role="dialog"
      aria-modal="true"
      aria-label={title ?? body}
      onClick={onCancel}
    >
      <div ref={dialog} data-confirm-dialog className={styles.dialog} onClick={(e) => e.stopPropagation()}>
        {title ? <h2 className={styles.title}>{title}</h2> : null}
        <p className={title ? styles.body : styles.question}>{body}</p>
        <div className={styles.actions}>
          <Button variant="ghost" onClick={onCancel}>
            {cancel}
          </Button>
          <Button autoFocus onClick={onConfirm}>{confirm}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
