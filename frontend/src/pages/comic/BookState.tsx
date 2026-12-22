import { Check } from "lucide-react";
import type { ComicBook, ComicSnapshot } from "@/bridge";
import { format, useMessages } from "@/locales";
import type { Messages } from "@/locales/types";
import { isRunning } from "./steps";
import styles from "./comic.module.css";

export function bookProblem(book: ComicBook, t: Messages["comic"]): string {
  const known: Record<string, string> = t.errors;
  if (!book.error) return "";
  return known[book.error] ?? (book.ready ? book.error : t.errors.unreadable);
}

/** Where one book stands, in as little room as possible. */
export function BookState({ comic, book }: { comic: ComicSnapshot; book: ComicBook }) {
  const t = useMessages().comic;
  const { progress } = comic;
  if (book.error && !book.ready) return <span className={styles.failed}>{t.notOpened}</span>;
  if (book.ready) {
    if (book.not_erased > 0) return <span className={styles.doubt}>{`${t.issues.not_erased} ${book.not_erased}`}</span>;
    return <Check size={16} className={styles.ready} aria-label={t.status.completed} />;
  }
  if (isRunning(comic)) {
    if (!progress || progress.book !== book.id) return <span className={styles.quiet}>{t.queued}</span>;
    return <progress className={styles.bar} max={progress.total || 1} value={progress.done} aria-label={t.stages[progress.step]} />;
  }
  if (book.texts === 0) return <span className={styles.quiet}>{t.status.pending}</span>;
  return <span className={styles.quiet}>{format(t.left, { n: book.todo })}</span>;
}
