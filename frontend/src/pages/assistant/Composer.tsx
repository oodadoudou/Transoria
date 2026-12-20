import { ArrowUp, ChevronDown, FileText, Pencil, Plus, Square } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { QuickPrompt } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { CopyMessageButton } from "./CopyMessageButton";
import { editPrompt } from "./reviewMode";
import { QuickPromptDialog } from "./Dialogs";
import { useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

const MAX_INPUT_HEIGHT = 220;

interface ComposerProps {
  confirmation?: ReactNode;
  draft: string;
  onDraft: (text: string) => void;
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
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [managing, setManaging] = useState(false);

  const hasPrompt = Boolean(confirmation);
  useEffect(() => {
    const node = inputRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(MAX_INPUT_HEIGHT, node.scrollHeight)}px`;
    node.style.overflowY = running || hasPrompt || node.scrollHeight > MAX_INPUT_HEIGHT ? "auto" : "hidden";
  }, [draft, hasPrompt, running]);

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
          {savedPrompts.map((prompt, index) => {
            const name = prompt.label || prompt.text;
            return (
              <button
                key={prompt.template_id ?? index}
                type="button"
                className={styles.template}
                aria-label={managing ? `${m.editPrompt} · ${name}` : undefined}
                title={managing ? m.editPrompt : prompt.text}
                onClick={() => managing ? setEditing(index) : pick(prompt.text)}
              >
                <span>{name}</span>
                {managing ? <Pencil size={12} aria-hidden /> : null}
              </button>
            );
          })}
        </div>
        <IconButton size="sm" label={m.editPrompt} disabled={!canEditPrompts} active={managing} aria-pressed={managing}
          onClick={() => setManaging(!managing)}>
          <Pencil size={14} />
        </IconButton>
        <IconButton size="sm" label={m.savePrompt} disabled={!canEditPrompts} onClick={() => setEditing("new")}>
          <Plus size={16} />
        </IconButton>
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
            <IconButton label={m.instructions} active={instructionsEdited} onClick={onOpenInstructions}>
              <FileText size={16} />
            </IconButton>
            <button type="button" className={styles.modelChip} title={modelName ?? m.model} aria-label={m.model} onClick={onPickModel}>
              <span className={modelName ? undefined : styles.modelMissing}>{modelName ?? m.noModel}</span>
              <ChevronDown size={14} aria-hidden />
            </button>
            <span className={styles.barEnd}>
              {draft && <CopyMessageButton text={draft} label={m.copyDraft} />}
              {running ? (
                <button type="button" className={styles.sendButton} aria-label={m.stop} title={m.stop} onClick={onStop}>
                  <Square size={14} fill="currentColor" />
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
                  <ArrowUp size={16} />
                </button>
              ) : null}
            </span>
          </div>
        </div>
      </div>
    </>
  );
}
