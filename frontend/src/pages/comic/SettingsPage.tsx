import { useEffect, useRef, useState } from "react";
import type { ComicPlan, ComicSettings, ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { Panel } from "@/components/Panel";
import { useMessages } from "@/locales";
import { useTaskStore } from "@/store/useTaskStore";
import { Languages, TranslationChoice, useInUse } from "./Choices";
import { shapeOf, withShape } from "./presets";
import { Problem } from "./Problem";
import { StageRows } from "./Stages";
import { useComicStore } from "./useComicStore";
import { useOpenComic } from "./useOpenComic";
import styles from "./comic.module.css";

interface Wanted {
  settings: ComicSettings;
  plan: ComicPlan;
}

const isSame = (one: unknown, other: unknown): boolean => JSON.stringify(one) === JSON.stringify(other);

/** The settings of the comic that is open. One that was not started yet has only its preset. */
export function ComicSettingsPage() {
  useOpenComic();
  const messages = useMessages();
  const { comic, returning } = useComicStore();
  const navigate = useTaskStore((state) => state.navigate);
  if (comic?.settings) return <Form key={comic.task_id} comic={comic} settings={comic.settings} />;
  if (returning) return null;
  return (
    <div className={styles.settings}>
      <Panel
        title={messages.comic.noneStarted}
        titleExtra={
          <Button onClick={() => navigate({ module: "comic", page: "presets" })}>{messages.pages.comic.presets}</Button>
        }
      />
    </div>
  );
}

function Form({ comic, settings: knownSettings }: { comic: ComicSnapshot; settings: ComicSettings }) {
  const messages = useMessages();
  const t = messages.comic;
  const { busy, reconfigure } = useComicStore();
  const inUse = useInUse();
  const [draft, setDraft] = useState<Partial<Wanted>>({});
  const [isSaved, setIsSaved] = useState(false);
  const settings = draft.settings ?? knownSettings;
  const plan = inUse(draft.plan ?? comic.plan);
  const isChanged =
    (draft.settings !== undefined && !isSame(draft.settings, knownSettings)) ||
    (draft.plan !== undefined && !isSame(draft.plan, inUse(comic.plan)));

  const latest = useRef({ draft, save: async () => {} });
  const change = (part: Partial<Wanted>) => {
    latest.current.draft = { ...latest.current.draft, ...part };
    setDraft(latest.current.draft);
    setIsSaved(false);
  };
  latest.current.save = async () => {
    const wanted = latest.current.draft;
    const next = wanted.settings ?? knownSettings;
    const nextPlan = inUse(wanted.plan ?? comic.plan);
    const isSettled = isSame(next, knownSettings);
    if (isSettled && isSame(nextPlan, inUse(comic.plan))) return;
    if (!(await reconfigure(nextPlan, isSettled ? null : next))) return;
    // What was changed while it was being saved is still to be saved.
    if (latest.current.draft === wanted) change({ settings: undefined, plan: undefined });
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
        title={comic.title}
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
        <Languages
          value={{ ...settings, shape: shapeOf(settings) }}
          onChange={(next) => change({ settings: withShape(next, next.shape) })}
        />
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
      <Panel label={t.plan}>
        <StageRows plan={plan} target={settings.target_language} onChange={(next) => change({ plan: next })} />
      </Panel>
    </div>
  );
}
