import { useState } from "react";
import { Button } from "@/components/Button";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import styles from "@/components/CompletionWithFailuresDialog.module.css";
import pageStyles from "./AgentPage.module.css";

interface AgentNotesModalProps {
  initial: string;
  onSave: (notes: string) => void;
  onCancel: () => void;
}

export function AgentNotesModal({ initial, onSave, onCancel }: AgentNotesModalProps) {
  const m = useMessages().translation.agentPage;
  const [notes, setNotes] = useState(initial);
  useEscapeKey(onCancel);

  return (
    <ModalOverlay
      className={styles.overlay}
      role="dialog"
      aria-modal="true"
      aria-labelledby="agent-notes-title"
      onClick={onCancel}
    >
      <div className={styles.modal} onClick={(event) => event.stopPropagation()}>
        <h2 className={styles.title} id="agent-notes-title">
          {m.notes}
        </h2>
        <textarea
          className={pageStyles.notesInput}
          value={notes}
          rows={10}
          aria-labelledby="agent-notes-title"
          autoFocus
          onChange={(event) => setNotes(event.target.value)}
        />
        <div className={styles.footer}>
          <Button variant="ghost" onClick={onCancel}>
            {m.cancel}
          </Button>
          <Button onClick={() => onSave(notes.trim())}>{m.save}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
