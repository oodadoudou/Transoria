import { useState } from "react";
import { Button } from "@/components/Button";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import styles from "./Panels.module.css";

interface TextModalProps {
  title: string;
  initial: string;
  fallback?: string;
  onSave: (text: string) => void;
  onCancel: () => void;
}

export function TextModal({ title, initial, fallback = "", onSave, onCancel }: TextModalProps) {
  const m = useMessages().assistant;
  const [text, setText] = useState(initial || fallback);
  useEscapeKey(onCancel);

  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-labelledby="assistant-text-modal" onClick={onCancel}>
      <div className={`${styles.dialog} ${styles.dialogResizable}`} onClick={(event) => event.stopPropagation()}>
        <div className={styles.dialogHead}>
          <span id="assistant-text-modal">{title}</span>
        </div>
        <div className={styles.dialogBody}>
          <textarea
            className={styles.textInput}
            value={text}
            aria-labelledby="assistant-text-modal"
            autoFocus
            onChange={(event) => setText(event.target.value)}
          />
        </div>
        <div className={styles.dialogFoot}>
          {fallback ? (
            <Button variant="ghost" disabled={text.trim() === fallback.trim()} onClick={() => setText(fallback)}>
              {m.resetDefault}
            </Button>
          ) : null}
          <span className={styles.spacer} />
          <Button variant="ghost" onClick={onCancel}>
            {m.cancel}
          </Button>
          <Button onClick={() => onSave(fallback && text.trim() === fallback.trim() ? "" : text.trim())}>{m.save}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
