import { FlaskConical, Pencil, Play, Plus } from "lucide-react";
import { comicBridge, type ComicPreset, type ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import { useTaskStore } from "@/store/useTaskStore";
import { BookList } from "./BookList";
import { BookPages } from "./BookPages";
import { chosenBooks } from "./books";
import { Field, useInUse, usePresetSummary } from "./Choices";
import { ComponentRow } from "./ComponentRow";
import { KeptPages } from "./KeptPages";
import { PageGrid } from "./PageGrid";
import { PresetModal } from "./PresetModal";
import { isAsPreset, newPreset, settingsFrom } from "./presets";
import { Problem } from "./Problem";
import { isRunning, screenAfter } from "./steps";
import { useComicPresets, usePresetEditor } from "./useComicPresets";
import { useComicStore } from "./useComicStore";
import { useEnvironment } from "./useEnvironment";
import styles from "./comic.module.css";

export function Setup({ comic }: { comic: ComicSnapshot }) {
  const messages = useMessages();
  const t = messages.comic;
  const { apply, save, busy, go, reconfigure } = useComicStore();
  const { presets, used } = useComicPresets();
  const [environment, setEnvironment] = useEnvironment();
  const { editing, edit, close, leave } = usePresetEditor();
  const navigate = useTaskStore((state) => state.navigate);
  const inUse = useInUse();
  const summary = usePresetSummary();
  const isStarted = comic.settings !== null;
  const find = (id: string) => presets?.find((preset) => preset.id === id);
  const named = find(comic.preset);
  // One that was started keeps what it was started with, whatever became of the preset.
  const preset = isStarted
    ? named && isAsPreset(comic, named, inUse) ? named : undefined
    : (named ?? find(used) ?? presets?.[0]);
  const plan = inUse(isStarted || !preset ? comic.plan : preset.plan);

  const choose = (next: ComicPreset) => {
    if (isStarted) void reconfigure(inUse(next.plan), settingsFrom(next, comic), next.id);
    else void save(({ task_id }) => comicBridge.plan(task_id, inUse(next.plan), next.id));
  };
  const start = async (trial = false) => {
    const started = await apply(async ({ task_id, settings }) => {
      if (!settings && preset) await comicBridge.configure(task_id, settingsFrom(preset, comic));
      await comicBridge.plan(task_id, plan, preset?.id);
      return comicBridge.start(task_id, trial);
    });
    if (!started) await useComicStore.getState().refresh();
    else if (!isStarted || trial) go("texts");
    else go(screenAfter(comic.paused_at) ?? "texts");
  };

  const isLibrary = comic.source_kind === "library";
  const picked = chosenBooks(comic).map((book) => book.id);
  const hasPages = isLibrary ? picked.length > 0 : comic.pages.some((page) => page.state === "on");
  const cannotStart =
    busy ||
    isRunning(comic) ||
    !hasPages ||
    (!isStarted && !preset) ||
    !plan.profile_id ||
    environment?.component.state !== "ready";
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
            detail={(book) => <BookPages taskId={comic.task_id} book={book.id} disabled={isRunning(comic)} />}
            onPick={(ids) => void save(({ task_id }) => comicBridge.chooseBooks(task_id, ids))}
          />
        ) : (
          <PageGrid
            taskId={comic.task_id}
            pages={comic.pages}
            disabled={isRunning(comic)}
            onChange={(paths, state) => void save(({ task_id }) => comicBridge.skipPages(task_id, paths, state))}
          />
        )}
      </div>
      <div className={styles.form}>
        <div data-tour="preset">
          <Field label={messages.pages.comic.presets}>
            {presets && presets.length === 0 && !isStarted ? (
              <Button
                variant="ghost"
                className={styles.soft}
                icon={<Plus size={16} />}
                onClick={() => edit(newPreset(messages.workflowPresets.defaultName))}
              >
                {messages.workflowPresets.addAction}
              </Button>
            ) : (
              <div className={styles.prompt}>
                <Select
                  variant="field"
                  aria-label={messages.pages.comic.presets}
                  value={preset?.id ?? ""}
                  disabled={busy || presets === null}
                  onChange={({ target }) => {
                    const next = find(target.value);
                    if (next) choose(next);
                  }}
                >
                  {preset ? null : <option value="">{isStarted && presets ? t.ownSettings : ""}</option>}
                  {(presets ?? []).map(({ id, name }) => (
                    <option key={id} value={id}>
                      {name}
                    </option>
                  ))}
                </Select>
                <IconButton
                  label={messages.rowMenu.edit}
                  disabled={busy}
                  onClick={() => (preset ? edit(preset) : navigate({ module: "comic", page: "settings" }))}
                >
                  <Pencil size={16} />
                </IconButton>
              </div>
            )}
          </Field>
          <p className={styles.summary}>
            {summary(
              preset && !isStarted
                ? { ...settingsFrom(preset, comic), plan }
                : comic.settings
                  ? { ...comic.settings, plan }
                  : null,
            )}
          </p>
        </div>
        {environment ? <ComponentRow environment={environment} onChange={setEnvironment} /> : null}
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
        <Button size="lg" icon={<Play size={16} />} disabled={cannotStart || isDone} onClick={() => void start()}>
          {isTried ? t.goOn.trial : isStarted ? t.resume : t.start}
        </Button>
      </footer>
      {editing ? (
        <PresetModal
          seed={editing.seed}
          draft={editing.draft}
          onCancel={close}
          onSaved={(saved) => {
            close();
            choose(saved);
          }}
          onLeave={leave}
        />
      ) : null}
    </div>
  );
}
