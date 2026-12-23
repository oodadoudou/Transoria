import { useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { comicBridge, type ComicDefaults, type ComicPlan, type ComicSettings, type ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { Panel } from "@/components/Panel";
import { Select } from "@/components/Select";
import { useMessages } from "@/locales";
import { useModelProfilesStore } from "@/store/useModelProfilesStore";
import { useTaskStore } from "@/store/useTaskStore";
import { Field, Languages, TranslationChoice, usePlanInUse } from "./Choices";
import { Problem } from "./Problem";
import { StageRows } from "./Stages";
import { settingsOf } from "./steps";
import { report } from "./tables";
import { useComicStore } from "./useComicStore";
import { useEnvironment } from "./useEnvironment";
import { useOpenComic } from "./useOpenComic";
import styles from "./comic.module.css";

interface Wanted {
  settings: ComicSettings;
  plan: ComicPlan;
}

const isSame = (one: unknown, other: unknown): boolean => JSON.stringify(one) === JSON.stringify(other);

/** The settings of the comic that is open, or what new ones start with. */
export function ComicSettingsPage() {
  useOpenComic();
  const { comic, returning, reconfigure, save } = useComicStore();
  const [defaults, setDefaults] = useState<ComicDefaults | null>(null);
  const isAlone = comic === null && !returning;
  useEffect(() => {
    if (isAlone) comicBridge.defaults().then(setDefaults, report);
  }, [isAlone]);

  const saveComic = async (now: ComicSnapshot, { settings, plan }: Wanted): Promise<boolean> => {
    if (now.settings) return reconfigure(plan, isSame(settings, settingsOf(now)) ? null : settings);
    // Not started yet, so the first step still asks for the languages and suggests these.
    return save(async ({ task_id }) => {
      await comicBridge.setDefaults({ ...(await comicBridge.defaults()), ...languagesOf(settings) });
      return comicBridge.plan(task_id, plan);
    });
  };
  const saveDefaults = async ({ settings, plan }: Wanted): Promise<boolean> => {
    try {
      setDefaults(await comicBridge.setDefaults({ ...languagesOf(settings), plan }));
      return true;
    } catch (error) {
      report(error);
      return false;
    }
  };

  if (comic) {
    return (
      <Form
        key={comic.task_id}
        comic={comic}
        known={{ settings: settingsOf(comic), plan: comic.plan }}
        onSave={(wanted) => saveComic(comic, wanted)}
      />
    );
  }
  if (!isAlone || !defaults) return null;
  const settings: ComicSettings = { ...languagesOf(defaults), layout: "paged", right_to_left: false };
  return <Form key="new" comic={null} known={{ settings, plan: defaults.plan }} onSave={saveDefaults} />;
}

const languagesOf = ({ source_language, target_language }: Pick<ComicSettings, "source_language" | "target_language">) => ({
  source_language,
  target_language,
});

type Draft = Partial<Wanted & { image: string }>;

interface FormProps {
  comic: ComicSnapshot | null;
  known: Wanted;
  onSave: (wanted: Wanted) => Promise<boolean>;
}

function Form({ comic, known, onSave }: FormProps) {
  const messages = useMessages();
  const t = messages.comic;
  const { busy } = useComicStore();
  const [environment, setEnvironment] = useEnvironment();
  const [draft, setDraft] = useState<Draft>({});
  const [isSaved, setIsSaved] = useState(false);
  const settings = draft.settings ?? known.settings;
  const plan = usePlanInUse(draft.plan ?? known.plan);
  const knownImage = environment?.image_model ?? "";
  const image = draft.image ?? knownImage;
  const isImageChanged = image !== knownImage;
  const isChanged =
    isImageChanged ||
    (draft.settings !== undefined && !isSame(draft.settings, known.settings)) ||
    (draft.plan !== undefined && !isSame(draft.plan, known.plan));

  const latest = useRef({ draft, save: async () => {} });
  const change = (part: Draft) => {
    latest.current.draft = { ...latest.current.draft, ...part };
    setDraft(latest.current.draft);
    setIsSaved(false);
  };
  latest.current.save = async () => {
    const wanted = latest.current.draft;
    const next = { settings: wanted.settings ?? known.settings, plan: wanted.plan ?? plan };
    const isKnown = isSame(next.settings, known.settings) && isSame(next.plan, known.plan);
    if (isKnown && !isImageChanged) return;
    if (isImageChanged) {
      try {
        setEnvironment(await comicBridge.setImageModel(image));
      } catch (error) {
        report(error);
        return;
      }
    }
    if (!isKnown && !(await onSave(next))) return;
    setIsSaved(true);
    // What was changed while it was being saved is still to be saved.
    if (latest.current.draft === wanted) change({ settings: undefined, plan: undefined, image: undefined });
    setIsSaved(true);
  };
  // Leaving the page keeps what was changed, as everywhere in the app; a field that is typed in reports only now.
  useEffect(
    () => () => {
      window.setTimeout(() => void latest.current.save(), 0);
    },
    [],
  );

  return (
    <div className={styles.settings}>
      <Panel
        title={comic ? comic.title : t.newComics}
        titleExtra={
          <>
            <Problem />
            <span className={styles.quiet} role="status">
              {busy ? messages.settingsToolbar.saving : isSaved && !isChanged ? messages.settingsToolbar.saved : ""}
            </span>
            <Button disabled={busy || !isChanged} onClick={() => void latest.current.save()}>
              {messages.settingsToolbar.save}
            </Button>
          </>
        }
      />
      <Panel>
        <Languages value={settings} withShape={Boolean(comic?.settings)} onChange={(next) => change({ settings: next })} />
      </Panel>
      <Panel>
        <TranslationChoice
          plan={plan}
          target={settings.target_language}
          onChange={(next) => {
            change({ plan: next });
            return Promise.resolve(true);
          }}
        />
      </Panel>
      <Panel>
        <ImageModelChoice value={image} onChange={(next) => change({ image: next })} />
      </Panel>
      <Panel label={t.plan}>
        <StageRows
          plan={plan}
          target={settings.target_language}
          painter={environment?.painter ?? null}
          onChange={(next) => change({ plan: next })}
        />
      </Panel>
    </div>
  );
}

interface ImageModelProps {
  value: string;
  onChange: (value: string) => void;
}

function ImageModelChoice({ value, onChange }: ImageModelProps) {
  const t = useMessages().comic;
  const { imageModels } = useModelProfilesStore();
  const navigate = useTaskStore((state) => state.navigate);
  return (
    <div className={styles.options}>
      <Field label={t.painter} help={t.painterTip}>
        {imageModels.length > 0 ? (
          <Select variant="field" aria-label={t.painter} value={value} onChange={({ target }) => onChange(target.value)}>
            <option value="">{t.noPainter}</option>
            {imageModels.map((model) => (
              <option key={model.id} value={model.id}>
                {model.display_name}
              </option>
            ))}
          </Select>
        ) : (
          <Button
            variant="ghost"
            className={styles.soft}
            icon={<Plus size={16} />}
            onClick={() => navigate({ module: "model", page: "general" })}
          >
            {t.addPainter}
          </Button>
        )}
      </Field>
    </div>
  );
}
