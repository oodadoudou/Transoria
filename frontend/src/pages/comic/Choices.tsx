import { useEffect, useRef, type ReactNode } from "react";
import { Plus } from "lucide-react";
import type { ComicPlan, ComicSettings, Language } from "@/bridge";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { Select } from "@/components/Select";
import { useMessages } from "@/locales";
import { useModelProfilesStore } from "@/store/useModelProfilesStore";
import { useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
import { useToastStore } from "@/store/useToastStore";
import { PromptField } from "./PromptField";
import { SOURCES, TARGETS, withSource, withPrompt } from "./steps";
import styles from "./comic.module.css";

type Shape = "ltr" | "rtl" | "strip";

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
  disabled?: boolean;
  onChange: (value: T) => void;
}

function Pick<T extends string>({ label, value, options, disabled, onChange }: PickProps<T>) {
  return (
    <Field label={label}>
      <Select
        variant="field"
        aria-label={label}
        value={value}
        disabled={disabled}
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

interface LanguagesProps {
  value: ComicSettings;
  /** Only a comic has a shape. */
  withShape?: boolean;
  disabled?: boolean;
  onChange: (value: ComicSettings) => void;
}

export function Languages({ value, withShape = true, disabled, onChange }: LanguagesProps) {
  const messages = useMessages();
  const t = messages.comic;
  const language = (id: Language) => [id, messages.language.options[id]] as const;
  return (
    <div className={styles.options} data-tour="options">
      <Pick
        label={t.source}
        value={value.source_language}
        options={SOURCES.map(language)}
        disabled={disabled}
        onChange={(source) => onChange({ ...value, ...withSource(value, source) })}
      />
      <Pick
        label={t.target}
        value={value.target_language}
        options={TARGETS.filter((id) => id !== value.source_language).map(language)}
        disabled={disabled}
        onChange={(target_language) => onChange({ ...value, target_language })}
      />
      {withShape ? (
        <Pick<Shape>
          label={t.layout}
          value={value.layout === "strip" ? "strip" : value.right_to_left ? "rtl" : "ltr"}
          options={[
            ["ltr", t.ltr],
            ["rtl", t.rtl],
            ["strip", t.strip],
          ]}
          disabled={disabled}
          onChange={(shape) =>
            onChange({ ...value, layout: shape === "strip" ? "strip" : "paged", right_to_left: shape === "rtl" })
          }
        />
      ) : null}
    </div>
  );
}

/** The plan with the model that will really be used, when none was chosen or the chosen one is gone. */
export function usePlanInUse(chosen: ComicPlan): ComicPlan {
  const { profiles, hydrate } = useModelProfilesStore();
  const usual = useSettingsStore((state) => state.app.draft?.active_translation_model_id ?? null);
  useEffect(() => {
    void hydrate();
  }, [hydrate]);
  const known = (id: string | null) => profiles.find((profile) => profile.id === id)?.id;
  return { ...chosen, profile_id: known(chosen.profile_id) ?? known(usual) ?? profiles[0]?.id ?? "" };
}

interface TranslationProps {
  plan: ComicPlan;
  target: Language;
  onChange: (plan: ComicPlan) => Promise<boolean>;
}

/** The translation model and what it is told. */
export function TranslationChoice({ plan, target, onChange }: TranslationProps) {
  const t = useMessages().comic;
  const { profiles } = useModelProfilesStore();
  const navigate = useTaskStore((state) => state.navigate);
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
          onClick={() => navigate({ module: "model", page: "general" })}
        >
          {t.addModel}
        </Button>
      </Field>
    );
  return <PromptField plan={plan} target={target} model={model} onChange={onChange} onDrop={drop} />;
}
