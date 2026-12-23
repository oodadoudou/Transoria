import { useState } from "react";
import { Pencil, Plus } from "lucide-react";
import type { ComicPlan, ComicStage, ComicStagePlan, Language, PromptKind, PromptPresetBody } from "@/bridge";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { IconButton } from "@/components/IconButton";
import { PromptPresetModal } from "@/components/PromptPresetModal";
import { Select } from "@/components/Select";
import { format, useI18n, useMessages } from "@/locales";
import { useModelProfilesStore } from "@/store/useModelProfilesStore";
import { usePromptPresets } from "@/store/usePromptPresetsStore";
import { goToModels } from "./Choices";
import { canPaint } from "./presets";
import { HELPERS, STAGES, usualPrompt } from "./steps";
import styles from "./comic.module.css";

const OFF = "-";

const GUIDES: Partial<Record<ComicStage, PromptKind>> = {
  story: "comic_story",
  terms: "comic_terms",
  translate: "comic_translation",
};

/** The preset a stage uses; one that is gone or was never chosen means the usual one. */
export function usePreset(kind: PromptKind, value: string, target: Language) {
  const locale = useI18n((state) => state.locale);
  const store = usePromptPresets(kind);
  const presets = store[kind].presets.filter((preset) => preset.enabled);
  const usual = usualPrompt(kind, locale, target);
  const own = presets.filter((preset) => !preset.is_system);
  return { store, usual, own, shown: own.some((preset) => preset.id === value) ? value : usual };
}

export type Editor = { mode: "create" | "edit"; seed: PromptPresetBody };

/** The built-in ones stay as they are; changing one starts a copy. */
export const editorOf = (body: PromptPresetBody, name: string): Editor =>
  body.is_system
    ? { mode: "create", seed: { ...body, name, description: "", is_system: false } }
    : { mode: "edit", seed: body };

/** Opens a preset in the editor; a built-in one is changed as a copy. */
export function usePromptEditor(kind: PromptKind, onSaved: (id: string) => void) {
  const t = useMessages().comic;
  const store = usePromptPresets(kind);
  const [editor, setEditor] = useState<Editor | null>(null);
  const open = async (id: string) => {
    const body = await store.read(id);
    if (body) setEditor(editorOf(body, format(t.copyOf, { name: t.usualPrompt })));
  };
  const modal = editor ? (
    <PromptPresetModal
      mode={editor.mode}
      kind={kind}
      seed={editor.seed}
      onCancel={() => setEditor(null)}
      onSaved={(saved) => {
        setEditor(null);
        onSaved(saved);
      }}
    />
  ) : null;
  return { open: (id: string) => void open(id), modal };
}

interface PromptPickProps {
  stage: ComicStage;
  kind: PromptKind;
  value: string;
  target: Language;
  /** The text was rewritten for this comic. */
  isEdited?: boolean;
  onChange: (id: string) => void;
}

export function PromptPick({ stage, kind, value, target: language, isEdited = false, onChange }: PromptPickProps) {
  const t = useMessages().comic;
  const { usual, own, shown } = usePreset(kind, value, language);
  return (
    <Select
      variant="field"
      aria-label={`${t.stages[stage]} ${t.planPrompt}`}
      value={isEdited ? "" : shown}
      onChange={({ target }) => onChange(target.value === usual ? "" : target.value)}
    >
      {isEdited ? <option value="">{t.editedPrompt}</option> : null}
      <option value={usual}>{t.usualPrompt}</option>
      {own.map((preset) => (
        <option key={preset.id} value={preset.id}>
          {preset.name}
        </option>
      ))}
    </Select>
  );
}

function StagePrompt({ stage, kind, value, target, onChange }: Omit<PromptPickProps, "isEdited">) {
  const t = useMessages().comic;
  const { shown } = usePreset(kind, value, target);
  const { open, modal } = usePromptEditor(kind, onChange);
  return (
    <div className={styles.prompt}>
      <PromptPick stage={stage} kind={kind} value={value} target={target} onChange={onChange} />
      <IconButton label={t.editPrompt} onClick={() => open(shown)}>
        <Pencil size={16} />
      </IconButton>
      {modal}
    </div>
  );
}

interface StagesProps {
  plan: ComicPlan;
  target: Language;
  /** The translation itself is one of the rows too. */
  withTranslation?: boolean;
  onChange: (plan: ComicPlan) => void;
  onAddModel?: () => void;
}

/** What each step works with, and where to stop for a look. */
export function StageRows({ plan, target: language, withTranslation = false, onChange, onAddModel = goToModels }: StagesProps) {
  const t = useMessages().comic;
  const { profiles, imageModels } = useModelProfilesStore();
  const change = (stage: ComicStage, part: Partial<ComicStagePlan>) =>
    onChange({ ...plan, stages: { ...plan.stages, [stage]: { ...plan.stages[stage], ...part } } });
  const named = (all: typeof profiles) =>
    all.map((profile) => (
      <option key={profile.id} value={profile.id}>
        {profile.display_name}
      </option>
    ));
  const models = named(profiles);
  const add = (label: string) => (
    <Button variant="ghost" className={styles.soft} icon={<Plus size={16} />} onClick={onAddModel}>
      {label}
    </Button>
  );
  const promptOf = (stage: ComicStage) => {
    const kind = GUIDES[stage];
    return kind ? (
      <StagePrompt
        stage={stage}
        kind={kind}
        value={plan.stages[stage].prompt_id}
        target={language}
        onChange={(id) => change(stage, { prompt_id: id })}
      />
    ) : null;
  };
  const painter = imageModels.find(({ id }) => id === plan.painter);
  return (
    <div className={styles.stages}>
      {withTranslation ? (
        <div className={styles.stage}>
          <span>{t.stages.translate}</span>
          {profiles.length > 0 ? (
            <Select
              variant="field"
              aria-label={t.model}
              value={plan.profile_id}
              onChange={({ target }) => onChange({ ...plan, profile_id: target.value })}
            >
              {models}
            </Select>
          ) : (
            add(t.addModel)
          )}
          {promptOf("translate")}
        </div>
      ) : null}
      {HELPERS.map((stage) => (
        <div key={stage} className={styles.stage}>
          <span>{t.stages[stage]}</span>
          <Select
            variant="field"
            aria-label={`${t.stages[stage]} ${t.planModel}`}
            value={plan.stages[stage].profile_id}
            onChange={({ target }) => change(stage, { profile_id: target.value })}
          >
            <option value="">{t.sameModel}</option>
            {models}
          </Select>
          {promptOf(stage)}
        </div>
      ))}
      <div className={styles.stage}>
        <span>{t.stages.check}</span>
        <Select
          variant="field"
          aria-label={`${t.stages.check} ${t.planModel}`}
          value={plan.check ? plan.check_model : OFF}
          onChange={({ target: { value } }) =>
            onChange({ ...plan, check: value !== OFF, check_model: value === OFF ? "" : value })
          }
        >
          <option value={OFF}>{t.noPainter}</option>
          <option value="">{t.sameModel}</option>
          {models}
        </Select>
      </div>
      <div className={styles.stage}>
        <span className={styles.label}>
          {t.stages.paint}
          <HelpTip>{t.painterTip}</HelpTip>
        </span>
        {imageModels.length > 0 ? (
          <Select
            variant="field"
            aria-label={t.painter}
            value={painter?.id ?? ""}
            onChange={({ target }) => onChange({ ...plan, painter: target.value, paint: plan.paint && target.value !== "" })}
          >
            <option value="">{t.noPainter}</option>
            {named(imageModels)}
          </Select>
        ) : (
          add(t.addPainter)
        )}
        {canPaint(painter) ? (
          <Select
            variant="field"
            aria-label={t.paintWhen}
            value={plan.paint ? "on" : "off"}
            onChange={({ target }) => onChange({ ...plan, paint: target.value === "on" })}
          >
            <option value="off">{t.paintByHand}</option>
            <option value="on">{t.paintAlways}</option>
          </Select>
        ) : null}
      </div>
      <div className={styles.stage} role="group" aria-label={t.planPause}>
        <span>{t.planPause}</span>
        <div className={styles.stops}>
          {STAGES.map((stage) => (
            <label key={stage}>
              <input
                type="checkbox"
                checked={plan.stages[stage].pause}
                onChange={({ target }) => change(stage, { pause: target.checked })}
              />
              {t.stages[stage]}
            </label>
          ))}
        </div>
      </div>
    </div>
  );
}
