import { useState } from "react";
import { Pencil } from "lucide-react";
import type { ComicPlan, ComicStage, ComicStagePlan, PromptKind, PromptPresetBody } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { PromptPresetModal } from "@/components/PromptPresetModal";
import { Select } from "@/components/Select";
import { format, useI18n, useMessages } from "@/locales";
import { useModelProfilesStore } from "@/store/useModelProfilesStore";
import { usePromptPresets } from "@/store/usePromptPresetsStore";
import { More } from "./More";
import { HELPERS, ownStages, STAGES } from "./steps";
import styles from "./comic.module.css";

const OFF = "-";

const GUIDES: Partial<Record<ComicStage, PromptKind>> = {
  story: "comic_story",
  terms: "comic_terms",
  translate: "comic_translation",
};

/** The usual prompt in the language of the app. */
export const usualPrompt = (stage: ComicStage, locale: string): string =>
  GUIDES[stage] ? `default-${GUIDES[stage].replace("_", "-")}-${locale}` : "";

/** The preset a stage uses; one that is gone or was never chosen means the usual one. */
export function usePreset(stage: ComicStage, kind: PromptKind, value: string) {
  const locale = useI18n((state) => state.locale);
  const store = usePromptPresets(kind);
  const presets = store[kind].presets.filter((preset) => preset.enabled);
  const usual = presets.find((preset) => preset.is_system && preset.id === value)?.id ?? usualPrompt(stage, locale);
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
  /** The text was rewritten for this comic. */
  isEdited?: boolean;
  onChange: (id: string) => void;
}

export function PromptPick({ stage, kind, value, isEdited = false, onChange }: PromptPickProps) {
  const t = useMessages().comic;
  const { usual, own, shown } = usePreset(stage, kind, value);
  return (
    <Select
      variant="field"
      aria-label={`${t.stages[stage]} ${t.planPrompt}`}
      value={isEdited ? "" : shown}
      onChange={({ target }) => onChange(target.value)}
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

function StagePrompt({ stage, kind, value, onChange }: Omit<PromptPickProps, "isEdited">) {
  const t = useMessages().comic;
  const { shown } = usePreset(stage, kind, value);
  const { open, modal } = usePromptEditor(kind, onChange);
  return (
    <div className={styles.prompt}>
      <PromptPick stage={stage} kind={kind} value={value} onChange={onChange} />
      <IconButton label={t.editPrompt} onClick={() => open(shown)}>
        <Pencil size={16} />
      </IconButton>
      {modal}
    </div>
  );
}

interface StagesProps {
  plan: ComicPlan;
  painter: string | null;
  onChange: (plan: ComicPlan) => void;
}

/** The steps beside the translation itself, and where to stop for a look. */
export function StageRows({ plan, painter, onChange }: StagesProps) {
  const t = useMessages().comic;
  const { profiles } = useModelProfilesStore();
  const change = (stage: ComicStage, part: Partial<ComicStagePlan>) =>
    onChange({ ...plan, stages: { ...plan.stages, [stage]: { ...plan.stages[stage], ...part } } });
  const models = profiles.map((profile) => (
    <option key={profile.id} value={profile.id}>
      {profile.display_name}
    </option>
  ));
  return (
    <div className={styles.stages}>
      {HELPERS.map((stage) => {
        const { profile_id, prompt_id } = plan.stages[stage];
        const kind = GUIDES[stage];
        return (
          <div key={stage} className={styles.stage}>
            <span>{t.stages[stage]}</span>
            <Select
              variant="field"
              aria-label={`${t.stages[stage]} ${t.planModel}`}
              value={profile_id}
              onChange={({ target }) => change(stage, { profile_id: target.value })}
            >
              <option value="">{t.sameModel}</option>
              {models}
            </Select>
            {kind ? (
              <StagePrompt stage={stage} kind={kind} value={prompt_id} onChange={(id) => change(stage, { prompt_id: id })} />
            ) : null}
          </div>
        );
      })}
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
      {painter ? (
        <div className={styles.stage}>
          <span>{t.stages.paint}</span>
          <Select
            variant="field"
            aria-label={t.painter}
            value={plan.paint ? "on" : "off"}
            onChange={({ target }) => onChange({ ...plan, paint: target.value === "on" })}
          >
            <option value="off">{t.noPainter}</option>
            <option value="on">{painter}</option>
          </Select>
        </div>
      ) : null}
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

/** The same behind one line that says what is set in there. */
export function Stages(props: StagesProps) {
  const { plan, painter } = props;
  const t = useMessages().comic;
  const [isOpen, setIsOpen] = useState(false);
  const own = ownStages(plan, painter !== null).map((step) => t.stages[step]);
  const stops = STAGES.filter((stage) => plan.stages[stage].pause).map((stage) => t.stages[stage]);
  const summary = [
    own.length > 0 ? format(t.ownStages, { names: own.join(t.pageJoiner) }) : "",
    stops.length > 0 ? format(t.stopsAfter, { names: stops.join(t.pageJoiner) }) : "",
  ];
  return (
    <div data-tour="plan">
      <More label={t.plan} summary={summary.filter(Boolean).join(" · ")} isOpen={isOpen} onToggle={setIsOpen}>
        <StageRows {...props} />
      </More>
    </div>
  );
}
