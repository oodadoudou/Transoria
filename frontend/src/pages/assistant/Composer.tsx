import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { CloseIcon, NoteIcon, PlusIcon, SendIcon, StopIcon } from "@/components/Icon";
import { useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

const MAX_INPUT_HEIGHT = 220;

interface ComposerProps {
  draft: string;
  onDraft: (text: string) => void;
  budget: string;
  onBudget: (value: string) => void;
  wholeBook: boolean;
  onWholeBook: (value: boolean) => void;
  onSubmit: () => void;
  onStop: () => void;
  running: boolean;
  canSend: boolean;
  modelName: string | null;
  reviewModelName: string | null;
  onPickModel: (which: "assistant" | "review") => void;
  instructionsEdited: boolean;
  onOpenInstructions: () => void;
  savedPrompts: { text: string }[];
  onSavePrompt: (text: string) => void;
  onRemovePrompt: (index: number) => void;
}

export function Composer({
  draft,
  onDraft,
  budget,
  onBudget,
  wholeBook,
  onWholeBook,
  onSubmit,
  onStop,
  running,
  canSend,
  modelName,
  reviewModelName,
  onPickModel,
  instructionsEdited,
  onOpenInstructions,
  savedPrompts,
  onSavePrompt,
  onRemovePrompt,
}: ComposerProps) {
  const m = useMessages().assistant;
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
    const node = inputRef.current;
    if (!node) return;
    node.focus();
    requestAnimationFrame(() => node.setSelectionRange(text.length, text.length));
  };
  const trimmed = draft.trim();
  const canSave =
    !!trimmed &&
    !savedPrompts.some((prompt) => prompt.text === trimmed) &&
    !m.templates.some((prompt) => prompt.text === trimmed);

  return (
    <>
      <div className={styles.templates}>
        {m.templates.map((prompt) => (
          <button key={prompt.label} type="button" className={styles.template} title={prompt.text} onClick={() => pick(prompt.text)}>
            {prompt.label}
          </button>
        ))}
        {savedPrompts.map((prompt, index) => (
          <span key={`${index}-${prompt.text}`} className={styles.savedTemplate}>
            <button type="button" className={styles.template} title={prompt.text} onClick={() => pick(prompt.text)}>
              {prompt.text}
            </button>
            <button
              type="button"
              className={styles.templateRemove}
              aria-label={m.removePrompt}
              title={m.removePrompt}
              onClick={() => onRemovePrompt(index)}
            >
              <CloseIcon size={11} />
            </button>
          </span>
        ))}
        <button
          type="button"
          className={styles.templateAdd}
          aria-label={m.savePrompt}
          title={m.savePrompt}
          disabled={!canSave}
          onClick={() => onSavePrompt(trimmed)}
        >
          <PlusIcon size={13} />
        </button>
      </div>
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
          <button
            type="button"
            className={`${styles.barButton} ${instructionsEdited ? styles.barButtonActive : ""}`.trim()}
            aria-label={m.instructions}
            title={m.instructions}
            onClick={onOpenInstructions}
          >
            <NoteIcon size={15} />
          </button>
          <div className={styles.menuAnchor} ref={menuRef}>
            <button
              type="button"
              className={styles.modelChip}
              title={m.model}
              aria-expanded={menu}
              onClick={() => setMenu((value) => !value)}
            >
              <span className={modelName ? undefined : styles.modelMissing}>{modelName ?? m.noModel}</span>
            </button>
            {menu ? (
              <div className={styles.menu} role="menu">
                {(
                  [
                    ["assistant", m.model, modelName],
                    ["review", m.reviewModel, reviewModelName],
                  ] as const
                ).map(([which, label, name]) => (
                  <button
                    key={which}
                    type="button"
                    role="menuitem"
                    className={styles.menuItem}
                    onClick={() => {
                      setMenu(false);
                      onPickModel(which);
                    }}
                  >
                    <span className={styles.menuLabel}>{label}</span>
                    <span className={name ? styles.menuText : styles.modelMissing}>{name ?? m.noModel}</span>
                  </button>
                ))}
                <label className={styles.menuItem}>
                  {m.wholeBookJob}
                  <input type="checkbox" checked={wholeBook} onChange={(event) => onWholeBook(event.target.checked)} />
                </label>
                <label className={styles.menuItem}>
                  {m.jobBudget}
                  <input aria-label={m.jobBudget} type="number" min="0" value={budget}
                    onChange={(event) => onBudget(event.target.value)} />
                </label>
              </div>
            ) : null}
          </div>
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
    </>
  );
}
