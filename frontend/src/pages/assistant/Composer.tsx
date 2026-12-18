import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { QuickPrompt } from "@/bridge";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { CopyMessageButton } from "./CopyMessageButton";
import { editPrompt } from "./reviewMode";
import { QuickPromptDialog } from "./Dialogs";
import { ChevronDownIcon, EditIcon, NoteIcon, PlusIcon, SendIcon, StopIcon } from "@/components/Icon";
import { useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

const MAX_INPUT_HEIGHT = 220;

interface ComposerProps {
  confirmation?: ReactNode;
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
  onPickModel: () => void;
  instructionsEdited: boolean;
  onOpenInstructions: () => void;
  savedPrompts: QuickPrompt[];
  canEditPrompts: boolean;
  promptError?: string;
  onChangePrompts: (prompts: QuickPrompt[]) => void;
}

export function Composer({
  confirmation,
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
  onPickModel,
  instructionsEdited,
  onOpenInstructions,
  savedPrompts,
  canEditPrompts,
  promptError,
  onChangePrompts,
}: ComposerProps) {
  const m = useMessages().assistant;
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [menu, setMenu] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  useEscapeKey(() => {
    setMenu(false);
    trigger.current?.focus();
  }, menu);

  const hasPrompt = Boolean(confirmation);
  useEffect(() => {
    const node = inputRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(MAX_INPUT_HEIGHT, node.scrollHeight)}px`;
    node.style.overflowY = hasPrompt || node.scrollHeight > MAX_INPUT_HEIGHT ? "auto" : "hidden";
  }, [draft, hasPrompt]);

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
      if (canSend && draft.trim()) onSubmit();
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
          {savedPrompts.map((prompt, index) => (
            <span key={prompt.template_id ?? index} className={styles.savedTemplate}>
              <button type="button" className={styles.template} title={prompt.text} onClick={() => pick(prompt.text)}>
                {prompt.label || prompt.text}
              </button>
              <button
                type="button"
                className={styles.templateEdit}
                disabled={!canEditPrompts}
                aria-label={m.editPrompt + " · " + (prompt.label || prompt.text)}
                title={m.editPrompt}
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
          disabled={!canEditPrompts}
          aria-label={m.savePrompt}
          title={m.savePrompt}
          onClick={() => setEditing("new")}
        >
          <PlusIcon size={13} />
        </button>
      </div>
      {promptError && <div role="alert" className={styles.error}>{promptError}</div>}
      {editing !== null && <QuickPromptDialog
        existing={savedPrompts.filter((_, index) => index !== editing)}
        initial={editing === "new" ? { text: trimmed } : savedPrompts[editing]}
        onCancel={() => setEditing(null)}
        onRemove={editing === "new" || savedPrompts[editing].template_id ? undefined : () => {
          onChangePrompts(savedPrompts.filter((_, i) => i !== editing));
          setEditing(null);
        }}
        onSave={(prompt) => {
          onChangePrompts(editPrompt(savedPrompts, editing, prompt));
          setEditing(null);
        }}
      />}
      <div className={styles.composerDock}>
        {confirmation}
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
            <div className={styles.modelAnchor} ref={menuRef}>
              <button
                type="button"
                ref={trigger}
                className={styles.modelChip}
                title={modelName ?? m.model}
                aria-label={m.model}
                aria-expanded={menu}
                onClick={() => setMenu((value) => !value)}
              >
                <span className={modelName ? undefined : styles.modelMissing}>{modelName ?? m.noModel}</span>
                <ChevronDownIcon size={12} />
              </button>
              {menu ? (
                <div className={styles.modelPanel} role="group" aria-label={m.model}>
                  <button type="button" className={styles.modelPick} onClick={() => {
                    setMenu(false);
                    onPickModel();
                  }}>
                    <span>{m.model}</span>
                    <span className={styles.modelValue} title={modelName ?? m.noModel}>{modelName ?? m.noModel}</span>
                    <ChevronDownIcon size={12} />
                  </button>
                  <div className={styles.jobOptions}>
                    <ToggleSwitch label={m.reviewByChapter} help={m.reviewByChapterHelp} checked={wholeBook} onChange={onWholeBook} />
                    <label className={styles.budgetField}>
                      <span>{m.jobBudget}</span>
                      <input type="number" min="0" step="1" value={budget} onChange={(event) => onBudget(event.target.value)} />
                    </label>
                  </div>
                </div>
              ) : null}
            </div>
            {draft && <CopyMessageButton text={draft} label={m.copyDraft} />}
            {running ? (
              <button type="button" className={styles.sendButton} aria-label={m.stop} title={m.stop} onClick={onStop}>
                <StopIcon size={14} />
              </button>
            ) : null}
            {!running || trimmed ? (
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
            ) : null}
          </div>
        </div>
      </div>
    </>
  );
}
