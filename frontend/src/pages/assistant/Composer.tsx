import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import type { QuickPrompt } from "@/bridge";
import { QuickPromptDialog } from "./Dialogs";
import { EditIcon, NoteIcon, PlusIcon, SendIcon, StopIcon } from "@/components/Icon";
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
  savedPrompts: QuickPrompt[];
  onChangePrompts: (prompts: QuickPrompt[]) => void;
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
  onChangePrompts,
}: ComposerProps) {
  const m = useMessages().assistant;
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [editing, setEditing] = useState<number | "new" | null>(null);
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
  return (
    <>
      <div className={styles.templates}>
        <div className={styles.templateList}>
          {m.templates.map((prompt) => (
            <button key={prompt.label} type="button" className={styles.template} title={prompt.text} onClick={() => pick(prompt.text)}>
              {prompt.label}
            </button>
          ))}
          {savedPrompts.map((prompt, index) => (
            <span key={`${index}-${prompt.text}`} className={styles.savedTemplate}>
              <button type="button" className={styles.template} title={prompt.text} onClick={() => pick(prompt.text)}>
                {prompt.label || prompt.text}
              </button>
              <button
                type="button"
                className={styles.templateEdit}
                aria-label={m.edit + " · " + (prompt.label || prompt.text)}
                title={m.edit}
                onClick={() => setEditing(index)}
              >
                <EditIcon size={11} />
              </button>
            </span>
          ))}
        </div>
        <button
          type="button"
          className={styles.templateAdd}
          aria-label={m.savePrompt}
          title={m.savePrompt}
          onClick={() => setEditing("new")}
        >
          <PlusIcon size={13} />
        </button>
      </div>
      {editing !== null && <QuickPromptDialog
        existing={[...m.templates, ...savedPrompts.filter((_, index) => index !== editing)]}
        initial={editing === "new" ? { text: trimmed } : savedPrompts[editing]}
        onCancel={() => setEditing(null)}
        onRemove={editing === "new" ? undefined : () => {
          onChangePrompts(savedPrompts.filter((_, i) => i !== editing));
          setEditing(null);
        }}
        onSave={(prompt) => {
          onChangePrompts(editing === "new" ? [...savedPrompts, prompt] : savedPrompts.map((old, i) => i === editing ? prompt : old));
          setEditing(null);
        }}
      />}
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
