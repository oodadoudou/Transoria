import { useEffect, useRef, type ReactNode } from "react";
import { Plus } from "lucide-react";
import type { ComicLanguages, ComicPlan, ComicSettings, ComicShape, Language } from "@/bridge";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { Select } from "@/components/Select";
import { useMessages } from "@/locales";
import { useModelProfilesStore } from "@/store/useModelProfilesStore";
import { useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
import { useToastStore } from "@/store/useToastStore";
import { PromptField } from "./PromptField";
import { planInUse, shapeOf } from "./presets";
import { SOURCES, TARGETS, withSource, withPrompt } from "./steps";
import styles from "./comic.module.css";

export const Field = ({ label, help, children }: { label: string; help?: string; children: ReactNode }) => (
  <div className={styles.field}>
    <span className={styles.label}>
      {label}
      {help ? <HelpTip>{help}</HelpTip> : null}
    </span>
    {children}
  </div>
);

interface PickProps<T extends string> {
  label: string;
  value: T;
  options: ReadonlyArray<readonly [id: T, label: string]>;
  onChange: (value: T) => void;
}

function Pick<T extends string>({ label, value, options, onChange }: PickProps<T>) {
  return (
    <Field label={label}>
      <Select
        variant="field"
        aria-label={label}
        value={value}
        onChange={({ target }) => onChange(target.value as T)}
      >
        {options.map(([id, name]) => (
          <option key={id} value={id}>
            {name}
          </option>
        ))}
      </Select>
    </Field>
  );
}

type Choice = ComicLanguages & { shape: ComicShape };

interface LanguagesProps {
  value: Choice;
  /** Whether the shape can be left to the program. */
  canGuess?: boolean;
  onChange: (value: Choice) => void;
}

const useShapes = (): ReadonlyArray<readonly [ComicShape, string]> => {
  const t = useMessages().comic;
  return [
    ["", t.auto],
    ["ltr", t.ltr],
    ["rtl", t.rtl],
    ["strip", t.strip],
  ];
};

export function Languages({ value, canGuess = false, onChange }: LanguagesProps) {
  const messages = useMessages();
  const t = messages.comic;
  const shapes = useShapes();
  const { source_language, target_language, shape } = value;
  const language = (id: Language) => [id, messages.language.options[id]] as const;
  return (
    <div className={styles.options}>
      <Pick
        label={t.source}
        value={source_language}
        options={SOURCES.map(language)}
        onChange={(source) => onChange({ ...withSource(value, source), shape })}
      />
      <Pick
        label={t.target}
        value={target_language}
        options={TARGETS.filter((id) => id !== source_language).map(language)}
        onChange={(target) => onChange({ source_language, target_language: target, shape })}
      />
      <Pick
        label={t.layout}
        value={shape}
        options={shapes.slice(canGuess ? 0 : 1)}
        onChange={(next) => onChange({ source_language, target_language, shape: next })}
      />
    </div>
  );
}

/** Tells which models a plan will really use, when one was not chosen or is gone. */
export function useInUse(): (plan: ComicPlan) => ComicPlan {
  const { profiles, imageModels, hydrated, hydrate } = useModelProfilesStore();
  const usual = useSettingsStore((state) => state.app.draft?.active_translation_model_id ?? null);
  useEffect(() => {
    void hydrate();
  }, [hydrate]);
  return (plan) => (hydrated ? planInUse(plan, profiles, imageModels, usual) : plan);
}

/** What is in a preset, or what a comic is set to, in one line. */
export function usePresetSummary(): (value: (Partial<ComicSettings> & Partial<Choice> & { plan: ComicPlan }) | null) => string {
  const { options } = useMessages().language;
  const shapes = useShapes();
  const { profiles } = useModelProfilesStore();
  const inUse = useInUse();
  return (value) => {
    if (!value?.source_language || !value.target_language) return "";
    const shape = value.layout ? shapeOf(value as ComicSettings) : value.shape;
    const model = profiles.find(({ id }) => id === inUse(value.plan).profile_id)?.display_name;
    const languages = `${options[value.source_language]} → ${options[value.target_language]}`;
    return [languages, shape && shapes.find(([id]) => id === shape)?.[1], model].filter(Boolean).join(" · ");
  };
}

/** Where the models are set up. */
export const goToModels = () => useTaskStore.getState().navigate({ module: "model", page: "general" });

interface TranslationProps {
  plan: ComicPlan;
  target: Language;
  onChange: (plan: ComicPlan) => Promise<boolean>;
}

/** The translation model and what it is told. */
export function TranslationChoice({ plan, target, onChange }: TranslationProps) {
  const t = useMessages().comic;
  const { profiles } = useModelProfilesStore();
  const latest = useRef(plan);
  latest.current = plan;

  const drop = (next: ComicPlan) => {
    void onChange({ ...next, prompt: "" });
    if (!plan.prompt) return;
    useToastStore.getState().push({
      variant: "success",
      title: t.promptReset,
      durationMs: 8000,
      action: {
        label: t.undo,
        run: () =>
          void onChange({ ...withPrompt(latest.current, plan.stages.translate.prompt_id), prompt: plan.prompt }),
      },
    });
  };

  const model =
    profiles.length > 0 ? (
      <Pick
        label={t.model}
        value={plan.profile_id}
        options={profiles.map((profile) => [profile.id, profile.display_name] as const)}
        onChange={(profile_id) => void onChange({ ...plan, profile_id })}
      />
    ) : (
      <Field label={t.model}>
        <Button
          variant="ghost"
          className={styles.soft}
          icon={<Plus size={16} />}
          onClick={goToModels}
        >
          {t.addModel}
        </Button>
      </Field>
    );
  return <PromptField plan={plan} target={target} model={model} onChange={onChange} onDrop={drop} />;
}
