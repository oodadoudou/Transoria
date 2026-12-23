import { useState } from "react";
import { comicBridge, type ComicPageState } from "@/bridge";
import { useMessages } from "@/locales";
import { PageGrid } from "./PageGrid";
import { problemText } from "./Problem";
import { useComicStore } from "./useComicStore";
import { useLatest } from "./useLatest";
import styles from "./comic.module.css";

/** The pictures of one book of several, which may not have been opened yet. */
export function BookPages({ taskId, book, disabled }: { taskId: string; book: string; disabled: boolean }) {
  const messages = useMessages();
  const save = useComicStore((state) => state.save);
  const [version, setVersion] = useState(0);
  const { value, error } = useLatest(`${taskId}\n${book}`, String(version), () => comicBridge.bookPages(taskId, book));
  const change = async (paths: string[], state: ComicPageState) => {
    await save(({ task_id }) => comicBridge.skipPages(task_id, paths, state));
    setVersion((count) => count + 1);
  };
  if (error) return <p className={styles.failed}>{problemText(error, messages)}</p>;
  if (!value) return <progress className={styles.bar} aria-label={messages.comic.stages.open} />;
  return <PageGrid taskId={taskId} pages={value.pages} disabled={disabled} onChange={(paths, state) => void change(paths, state)} />;
}
