import { useState } from "react";
import { Plus } from "lucide-react";
import type { ComicTermEntry } from "@/bridge";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { format, useMessages } from "@/locales";
import { parseTerms } from "./termList";
import dialog from "@/components/CompletionWithFailuresDialog.module.css";
import styles from "./comic.module.css";

interface AddTermsProps {
  /** What was pasted already. */
  text: string;
  onAdd: (entries: ComicTermEntry[]) => Promise<boolean>;
  onClose: () => void;
}

/** Many terms at once, pasted or typed. */
export function AddTerms({ text: pasted, onAdd, onClose }: AddTermsProps) {
  const messages = useMessages();
  const t = messages.comic;
  const [text, setText] = useState(pasted);
  const [isSaving, setIsSaving] = useState(false);
  const { entries, bad } = parseTerms(text);
  useEscapeKey(onClose);
  const add = async () => {
    setIsSaving(true);
    if (await onAdd(entries)) onClose();
    else setIsSaving(false);
  };
  return (
    <ModalOverlay className={dialog.overlay} role="dialog" aria-modal="true" aria-labelledby="add-terms-title">
      <div className={`${dialog.modal} ${styles.addTerms}`}>
        <h2 className={dialog.title} id="add-terms-title">
          {t.addTerms}
          <HelpTip>{t.addTermsFormat}</HelpTip>
        </h2>
        <textarea aria-label={t.addTerms} autoFocus rows={12} spellCheck={false} value={text} onChange={({ target }) => setText(target.value)} />
        <div className={dialog.footer}>
          <span className={styles.failed} role="status">
            {bad.length > 0 ? format(t.badLines, { lines: bad.slice(0, 8).join(t.pageJoiner) }) : ""}
          </span>
          <span className={styles.space} />
          <Button variant="ghost" onClick={onClose}>
            {messages.common.cancel}
          </Button>
          <Button icon={<Plus size={16} />} disabled={entries.length === 0 || isSaving} onClick={() => void add()}>
            {format(t.addCount, { n: entries.length })}
          </Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
