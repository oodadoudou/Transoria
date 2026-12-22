import { useState } from "react";
import { FlaskConical, Play } from "lucide-react";
import { comicBridge, type ComicPlan, type ComicSettings, type ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { format, useI18n, useMessages } from "@/locales";
import { ComponentRow } from "./ComponentRow";
import { BookList } from "./BookList";
import { chosenBooks } from "./books";
import { Languages, TranslationChoice, usePlanInUse } from "./Choices";
import { KeptPages } from "./KeptPages";
import { Problem } from "./Problem";
import { Stages, usualPrompt } from "./Stages";
import { isRunning, screenAfter, settingsOf, STAGES } from "./steps";
import { Thumbnail } from "./Thumbnail";
import { useComicStore } from "./useComicStore";
import { useEnvironment } from "./useEnvironment";
import styles from "./comic.module.css";

export function Setup({ comic }: { comic: ComicSnapshot }) {
  const t = useMessages().comic;
  const locale = useI18n((state) => state.locale);
  const { apply, save, busy, go, reconfigure } = useComicStore();
  const isFixed = comic.settings !== null;
  const [wanted, setWanted] = useState<ComicSettings>(() => settingsOf(comic));
  const [chosen, setChosen] = useState<ComicPlan>(comic.plan);
  const [environment, setEnvironment] = useEnvironment();
  const plan = usePlanInUse(chosen);
  const draft = comic.settings ?? wanted;
  const change = (next: ComicSettings) => {
    if (isFixed) void reconfigure(plan, next);
    else setWanted(next);
  };
  const changePlan = (next: ComicPlan) => {
    setChosen(next);
    return isRunning(comic) ? reconfigure(next, null) : save(({ task_id }) => comicBridge.plan(task_id, next));
  };

  const start = async (trial = false) => {
    // Written down in full, so that the job does not change with the language of the app.
    const stages = Object.fromEntries(
      STAGES.map((stage) => {
        const own = plan.stages[stage];
        return [stage, { ...own, prompt_id: own.prompt_id || usualPrompt(stage, locale) }];
      }),
    ) as ComicPlan["stages"];
    const started = await apply(async ({ task_id, settings }) => {
      if (!settings) await comicBridge.configure(task_id, draft);
      await comicBridge.plan(task_id, { ...plan, stages, paint: plan.paint && Boolean(environment?.painter) });
      return comicBridge.start(task_id, trial);
    });
    if (!started) await useComicStore.getState().refresh();
    else if (!isFixed || trial) go("texts");
    else go(screenAfter(comic.paused_at) ?? "texts");
  };

  const chapters = [...new Set(comic.pages.map((page) => page.chapter))];
  const isLibrary = comic.source_kind === "library";
  const picked = chosenBooks(comic).map((book) => book.id);
  const cannotStart =
    busy || isRunning(comic) || (isLibrary && picked.length === 0) || !plan.profile_id || environment?.component.state !== "ready";
  const isTried = comic.paused_at === "trial";
  const isDone = comic.status === "completed" && !comic.waiting;
  return (
    <div className={styles.setup}>
      <div className={styles.pages}>
        <KeptPages pages={comic.kept_pages} />
        {isLibrary ? (
          <BookList
            books={comic.books}
            picked={picked}
            summary={format(t.amount, { n: picked.length, pages: chosenBooks(comic).reduce((sum, book) => sum + book.pages, 0) })}
            disabled={isRunning(comic)}
            state={({ pages }) => (pages > 0 ? <span className={styles.quiet}>{format(t.pageCount, { n: pages })}</span> : null)}
            onPick={(ids) => void save(({ task_id }) => comicBridge.chooseBooks(task_id, ids))}
          />
        ) : null}
        {(isLibrary ? [] : chapters).map((chapter) => (
          <section key={chapter}>
            {chapters.length > 1 ? <h2 className={styles.label}>{chapter}</h2> : null}
            <div className={styles.thumbs}>
              {comic.pages
                .filter((page) => page.chapter === chapter)
                .map((page) => (
                  <Thumbnail key={page.path} taskId={comic.task_id} page={page} />
                ))}
            </div>
          </section>
        ))}
      </div>
      <div className={styles.form}>
        <Languages value={draft} disabled={busy} onChange={change} />
        {environment ? <ComponentRow environment={environment} onChange={setEnvironment} /> : null}
        <TranslationChoice plan={plan} onChange={changePlan} />
        <Stages plan={plan} painter={environment?.painter ?? null} onChange={(next) => void changePlan(next)} />
      </div>
      <footer className={styles.footer}>
        <Problem />
        <span className={styles.space} />
        {comic.can_try ? (
          <Button
            size="lg"
            variant="ghost"
            className={styles.soft}
            data-tour="trial"
            icon={<FlaskConical size={16} />}
            disabled={cannotStart}
            onClick={() => void start(true)}
          >
            {isTried ? t.tryAgain : t.tryFirst}
          </Button>
        ) : null}
        <Button
          size="lg"
          icon={<Play size={16} />}
          disabled={cannotStart || isDone}
          onClick={() => void start()}
        >
          {isTried ? t.goOn.trial : isFixed ? t.resume : t.start}
        </Button>
      </footer>
    </div>
  );
}
