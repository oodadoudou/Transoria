import { useEffect, useState, type ReactNode } from "react";
import { RotateCcw, Save } from "lucide-react";
import type { ComicPlan, Language, PromptPresetBody } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { PromptPresetModal } from "@/components/PromptPresetModal";
import { format, useMessages } from "@/locales";
import { DraftField } from "./DraftField";
import { editorOf, PromptPick, usePreset, type Editor } from "./Stages";
import { promptEdit, withPrompt } from "./steps";
import styles from "./comic.module.css";

const KIND = "comic_translation";

interface PromptFieldProps {
  plan: ComicPlan;
  target: Language;
  /** The model the prompt is for, shown beside it. */
  model: ReactNode;
  onChange: (plan: ComicPlan) => Promise<boolean>;
  /** Goes back to the preset; what was typed can be brought back. */
  onDrop: (plan: ComicPlan) => void;
}

/** The translation prompt itself. Changing it changes this comic only, until it is saved as a preset. */
export function PromptField({ plan, target, model, onChange, onDrop }: PromptFieldProps) {
  const t = useMessages().comic;
  const { store, shown } = usePreset(KIND, plan.stages.translate.prompt_id, target);
  const { read } = store;
  const { presets } = store[KIND];
  const [preset, setPreset] = useState<PromptPresetBody | null>(null);
  const [editor, setEditor] = useState<Editor | null>(null);

  useEffect(() => {
    let isCurrent = true;
    void read(shown).then((body) => {
      if (isCurrent) setPreset(body);
    });
    return () => {
      isCurrent = false;
    };
  }, [read, shown, presets]);

  const usual = preset?.system_prompt ?? "";
  const save = (typed: string): Promise<boolean> => {
    const prompt = promptEdit(typed, usual);
    // Nothing to keep: the field shows the preset again.
    if (prompt === plan.prompt) return Promise.resolve(false);
    if (prompt) return onChange({ ...plan, prompt });
    onDrop(plan);
    return Promise.resolve(true);
  };
  const saveAsPreset = () => {
    if (preset) setEditor(editorOf({ ...preset, system_prompt: plan.prompt }, format(t.copyOf, { name: t.usualPrompt })));
  };
  return (
    <div className={styles.field} data-tour="prompt">
      <div className={styles.engine}>
        {model}
        <div className={styles.field}>
          <span className={styles.label}>{t.prompt}</span>
          <div className={styles.prompt}>
            <PromptPick
              stage="translate"
              kind={KIND}
              value={plan.stages.translate.prompt_id}
              target={target}
              isEdited={plan.prompt !== ""}
              onChange={(id) => onDrop(withPrompt(plan, id))}
            />
            {plan.prompt ? (
              <>
                <IconButton label={t.savePrompt} onClick={saveAsPreset}>
                  <Save size={16} />
                </IconButton>
                <IconButton label={t.resetPrompt} onClick={() => onDrop(plan)}>
                  <RotateCcw size={16} />
                </IconButton>
              </>
            ) : null}
          </div>
        </div>
      </div>
      <DraftField label={t.prompt} rows={9} value={plan.prompt || usual} onSave={save} />
      {editor ? (
        <PromptPresetModal
          mode={editor.mode}
          kind={KIND}
          seed={editor.seed}
          onCancel={() => setEditor(null)}
          onSaved={(id) => {
            setEditor(null);
            void onChange(withPrompt(plan, id));
          }}
        />
      ) : null}
    </div>
  );
}
