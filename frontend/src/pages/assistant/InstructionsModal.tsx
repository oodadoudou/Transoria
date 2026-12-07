import { useState } from "react";
import { Button } from "@/components/Button";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import styles from "./Panels.module.css";

interface InstructionsModalProps {
  initial: string;
  fallback: string;
  onSave: (instructions: string) => void;
  onCancel: () => void;
}

export function InstructionsModal({ initial, fallback, onSave, onCancel }: InstructionsModalProps) {
  const m = useMessages().assistant;
  const [text, setText] = useState(initial || fallback);
  useEscapeKey(onCancel);

  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-labelledby="assistant-instructions" onClick={onCancel}>
      <div className={`${styles.dialog} ${styles.dialogResizable}`} onClick={(event) => event.stopPropagation()}>
        <div className={styles.dialogHead}>
          <span id="assistant-instructions">{m.instructions}</span>
        </div>
        <div className={styles.dialogBody}>
          <textarea
            className={styles.instructionsInput}
            value={text}
            aria-labelledby="assistant-instructions"
            autoFocus
            onChange={(event) => setText(event.target.value)}
          />
        </div>
        <div className={styles.dialogFoot}>
          <Button variant="ghost" disabled={text.trim() === fallback.trim()} onClick={() => setText(fallback)}>
            {m.resetDefault}
          </Button>
          <span className={styles.spacer} />
          <Button variant="ghost" onClick={onCancel}>
            {m.cancel}
          </Button>
          <Button onClick={() => onSave(text.trim() === fallback.trim() ? "" : text.trim())}>{m.save}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
