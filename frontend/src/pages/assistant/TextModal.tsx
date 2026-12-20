import { X } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import styles from "./Panels.module.css";

interface TextModalProps {
  title: string;
  initial: string;
  fallback?: string;
  saveLabel?: string;
  saveDisabled?: boolean;
  error?: string | null;
  onSave: (text: string) => void | Promise<void>;
  onCancel: () => void;
}

export function TextModal({ title, initial, fallback = "", saveLabel, saveDisabled, error, onSave, onCancel }: TextModalProps) {
  const m = useMessages().assistant;
  const [text, setText] = useState(initial || fallback);
  const [saving, setSaving] = useState(false);
  useEscapeKey(onCancel, !saving);

  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-labelledby="assistant-text-modal" onClick={saving ? undefined : onCancel}>
      <div className={`${styles.dialog} ${styles.dialogResizable}`} onClick={(event) => event.stopPropagation()}>
        <div className={styles.dialogHead}>
          <span id="assistant-text-modal">{title}</span>
          <IconButton label={m.close} disabled={saving} onClick={onCancel}><X size={16} /></IconButton>
        </div>
        <div className={styles.dialogBody}>
          <textarea
            className={styles.textInput}
            value={text}
            readOnly={saving}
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
          {error ? <span role="alert" className={styles.error}>{error}</span> : null}
          <span className={styles.spacer} />
          <Button variant="ghost" disabled={saving} onClick={onCancel}>
            {m.cancel}
          </Button>
          <Button disabled={saving || saveDisabled} onClick={async () => {
            setSaving(true);
            try {
              await onSave(fallback && text.trim() === fallback.trim() ? "" : text.trim());
            } finally {
              setSaving(false);
            }
          }}>{saveLabel ?? m.save}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
