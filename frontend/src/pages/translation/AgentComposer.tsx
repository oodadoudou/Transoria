import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { BoltIcon, CloseIcon, NoteIcon, PlusIcon, SendIcon, StopIcon } from "@/components/Icon";
import { useMessages } from "@/locales";
import styles from "./AgentPage.module.css";

const MAX_INPUT_HEIGHT = 200;

interface AgentComposerProps {
  draft: string;
  onDraft: (text: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  running: boolean;
  canSend: boolean;
  modelName: string | null;
  onPickModel: () => void;
  notesActive: boolean;
  onOpenNotes: () => void;
  savedPrompts: { text: string }[];
  onSavePrompt: (text: string) => void;
  onRemovePrompt: (index: number) => void;
}

export function AgentComposer({
  draft,
  onDraft,
  onSubmit,
  onStop,
  running,
  canSend,
  modelName,
  onPickModel,
  notesActive,
  onOpenNotes,
  savedPrompts,
  onSavePrompt,
  onRemovePrompt,
}: AgentComposerProps) {
  const m = useMessages().translation.agentPage;
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [menu, setMenu] = useState(false);

  useEffect(() => {
    const node = inputRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(MAX_INPUT_HEIGHT, node.scrollHeight)}px`;
    node.style.overflowY = node.scrollHeight > MAX_INPUT_HEIGHT ? "auto" : "hidden";
  }, [draft]);

  useEffect(() => {
    if (!menu) return;
    const close = (event: MouseEvent) => {
      if (!menuRef.current?.contains(event.target as Node)) setMenu(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [menu]);

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      onSubmit();
    }
  };

  const pick = (text: string) => {
    onDraft(text);
    setMenu(false);
    inputRef.current?.focus();
  };
  const trimmed = draft.trim();
  const canSave = !!trimmed && !savedPrompts.some((prompt) => prompt.text === trimmed);

  return (
    <div className={styles.composer}>
      <textarea
        ref={inputRef}
        className={styles.input}
        value={draft}
        rows={1}
        aria-label={m.message}
        onChange={(event) => onDraft(event.target.value)}
        onKeyDown={onKeyDown}
      />
      <div className={styles.composerBar}>
        <div className={styles.menuAnchor} ref={menuRef}>
          <button
            type="button"
            className={`${styles.barButton} ${menu ? styles.barButtonActive : ""}`.trim()}
            aria-label={m.quickPrompt}
            title={m.quickPrompt}
            aria-expanded={menu}
            onClick={() => setMenu((value) => !value)}
          >
            <BoltIcon size={15} />
          </button>
          {menu ? (
            <div className={styles.menu} role="menu">
              {m.quickPrompts.map((prompt) => (
                <button key={prompt.label} type="button" role="menuitem" className={styles.menuItem} onClick={() => pick(prompt.text)}>
                  <span className={styles.menuLabel}>{prompt.label}</span>
                  <span className={styles.menuText}>{prompt.text}</span>
                </button>
              ))}
              {savedPrompts.length > 0 ? <div className={styles.menuDivider} /> : null}
              {savedPrompts.map((prompt, index) => (
                <div key={`${index}-${prompt.text}`} className={styles.menuRow}>
                  <button type="button" role="menuitem" className={styles.menuItem} onClick={() => pick(prompt.text)}>
                    <span className={styles.menuText}>{prompt.text}</span>
                  </button>
                  <button
                    type="button"
                    className={styles.menuRemove}
                    aria-label={m.removePrompt}
                    title={m.removePrompt}
                    onClick={() => onRemovePrompt(index)}
                  >
                    <CloseIcon size={12} />
                  </button>
                </div>
              ))}
              <div className={styles.menuDivider} />
              <button
                type="button"
                role="menuitem"
                className={styles.menuItem}
                disabled={!canSave}
                onClick={() => {
                  onSavePrompt(trimmed);
                  setMenu(false);
                }}
              >
                <span className={styles.menuLabel}>
                  <PlusIcon size={12} /> {m.savePrompt}
                </span>
              </button>
            </div>
          ) : null}
        </div>
        <button
          type="button"
          className={`${styles.barButton} ${notesActive ? styles.barButtonActive : ""}`.trim()}
          aria-label={m.notes}
          title={m.notes}
          onClick={onOpenNotes}
        >
          <NoteIcon size={15} />
        </button>
        <button type="button" className={styles.modelChip} title={m.model} onClick={onPickModel}>
          <span className={modelName ? undefined : styles.modelMissing}>{modelName ?? m.noModel}</span>
        </button>
        {running ? (
          <button type="button" className={styles.sendButton} aria-label={m.stop} title={m.stop} onClick={onStop}>
            <StopIcon size={14} />
          </button>
        ) : (
          <button
            type="button"
            className={styles.sendButton}
            aria-label={m.send}
            title={m.send}
            disabled={!trimmed || !canSend}
            onClick={onSubmit}
          >
            <SendIcon size={15} />
          </button>
        )}
      </div>
    </div>
  );
}
