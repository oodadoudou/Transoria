import type { ReactNode } from "react";
import { ArrowRight, Pause, Pencil, Play } from "lucide-react";
import { comicBridge, type ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { RequestLogPanel } from "@/components/RequestLogPanel";
import { format, useMessages } from "@/locales";
import type { Messages } from "@/locales/types";
import { bookName } from "./books";
import { Problem } from "./Problem";
import { isFinished, isRunning, screenAfter, SCREENS, secondsFor, type ComicResult } from "./steps";
import { useComicStore } from "./useComicStore";
import styles from "./comic.module.css";

function lasted(seconds: number, t: Messages["comic"]): string {
  const whole = Math.round(seconds);
  const time =
    whole < 60 ? format(t.seconds, { n: whole }) : format(t.minutes, { m: Math.floor(whole / 60), s: whole % 60 });
  return format(t.took, { time });
}

function amount(comic: ComicSnapshot, screen: ComicResult, t: Messages["comic"]): string {
  const { texts = 0, terms = 0, translated = 0 } = comic.counts;
  if (screen === "texts") return format(t.texts, { n: texts });
  if (screen === "terms") return format(t.terms, { n: terms });
  const unchecked = comic.plan.check && comic.status === "completed" ? (comic.counts.unchecked ?? 0) : 0;
  return [translated < texts ? `${translated} / ${texts}` : "", unchecked > 0 ? format(t.unchecked, { n: unchecked }) : ""].filter(Boolean).join(" · ");
}

export function Progress({ comic, screen }: { comic: ComicSnapshot; screen?: ComicResult }) {
  const t = useMessages().comic;
  const { apply, busy } = useComicStore();
  const { progress, status } = comic;
  const running = isRunning(comic);
  const known: Record<string, string> = t.errors;
  const reason = known[comic.error] ?? comic.error;
  const at = progress && comic.books.length > 1 ? comic.books.find((book) => book.id === progress.book) : undefined;
  const seconds = screen ? secondsFor(comic, screen) : 0;
  const label =
    status === "running" && progress
      ? [t.stages[progress.step], at && bookName(at)].filter(Boolean).join(" · ")
      : screen && !comic.error && isFinished(comic, screen)
        ? t.finished[screen]
        : comic.paused_at === "trial" && !comic.error
          ? t.tried
          : t.status[status];
  return (
    <div className={styles.progress} data-tour="progress">
      <span className={status === "failed" ? styles.failed : undefined} title={seconds > 0 ? lasted(seconds, t) : undefined}>
        {label}
      </span>
      {comic.error ? (
        <span className={styles.reason} role="alert" title={reason}>
          {reason}
        </span>
      ) : running && progress ? (
        <>
          <progress max={progress.total || 1} value={progress.done} aria-label={label} />
          <span className={styles.count}>
            {progress.done} / {progress.total}
          </span>
        </>
      ) : screen ? (
        <span className={styles.count}>{amount(comic, screen, t)}</span>
      ) : null}
      {running ? (
        <IconButton
          label={status === "stopping" ? t.stopping : t.stop}
          disabled={busy || status === "stopping"}
          onClick={() => void apply(({ task_id }) => comicBridge.stop(task_id))}
        >
          <Pause size={18} />
        </IconButton>
      ) : null}
      {screen ? <RequestLogPanel kind="comic" taskId={comic.task_id} taskStatus={comic.status} launcher="icon" /> : null}
    </div>
  );
}

/** Where the job is, and the one thing to do next. */
export function Footer({ comic, screen, children }: { comic: ComicSnapshot; screen: ComicResult; children?: ReactNode }) {
  const t = useMessages().comic;
  const { apply, busy, go } = useComicStore();
  const running = isRunning(comic);
  const isOpen = comic.status !== "completed" || comic.waiting;
  const paused = comic.paused_at === "translate" ? "" : comic.paused_at;

  const goOn = async () => {
    const started = await apply(({ task_id }) => comicBridge.start(task_id));
    const next = screenAfter(comic.paused_at);
    if (started && next && next !== screen) go(next);
  };
  const isLast = screen === "translation";
  const isTried = comic.paused_at === "trial" && !running;
  const canLeave = isTried ? false : isLast ? (comic.counts.translated ?? 0) > 0 : comic.status === "completed";
  return (
    <footer className={styles.footer}>
      <Progress comic={comic} screen={screen} />
      <Problem />
      {children}
      {isTried ? (
        <Button variant="ghost" className={styles.soft} icon={<Pencil size={16} />} onClick={() => go("confirm")}>
          {t.changePrompt}
        </Button>
      ) : null}
      {isOpen && !running ? (
        <Button icon={<Play size={16} />} disabled={busy || !comic.plan.profile_id} onClick={() => void goOn()}>
          {paused ? t.goOn[paused] : t.resume}
        </Button>
      ) : null}
      {canLeave ? (
        <Button
          variant={isOpen ? "ghost" : "primary"}
          className={isOpen ? styles.soft : undefined}
          icon={<ArrowRight size={16} />}
          disabled={running && !(comic.source_kind === "library" && comic.books.some((book) => book.ready))}
          onClick={() => go(SCREENS[SCREENS.indexOf(screen) + 1])}
        >
          {isLast ? t.toExport : t.nextStep}
        </Button>
      ) : null}
    </footer>
  );
}
