import { useState } from "react";
import { Check, Download, Folder } from "lucide-react";
import { comicBridge, dialogsBridge, type ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { format, useMessages } from "@/locales";
import { BookList } from "./BookList";
import { BookState } from "./BookState";
import { canExport, chosenBooks, toExport } from "./books";
import { KeptPages } from "./KeptPages";
import { Problem } from "./Problem";
import { Progress } from "./Footer";
import { isRunning } from "./steps";
import { asError, useComicStore } from "./useComicStore";
import styles from "./comic.module.css";

export function Export({ comic }: { comic: ComicSnapshot }) {
  const t = useMessages().comic;
  const { apply, busy } = useComicStore();
  const [folder, setFolder] = useState(comic.export_folder);
  const [ticked, setTicked] = useState<readonly string[] | null>(null);
  const report = (error: unknown) => useComicStore.setState({ error: asError(error) });
  const running = isRunning(comic);
  const { exporting } = comic;
  const isLibrary = comic.source_kind === "library";
  const books = chosenBooks(comic);
  const picked = isLibrary ? (ticked ?? toExport(books)) : [];
  const known: Record<string, string> = t.errors;

  const start = async () => {
    if (await apply(({ task_id }) => comicBridge.export(task_id, folder, isLibrary ? [...picked] : undefined))) {
      setTicked(null);
    }
  };

  return (
    <div className={styles.export} data-books={isLibrary || undefined}>
      {isLibrary ? (
        <BookList
          books={books}
          picked={picked}
          summary={format(t.readyBooks, { n: books.filter((book) => book.ready).length, all: books.length })}
          disabled={exporting !== null}
          isFixed={(book) => !canExport(book)}
          state={(book) => <BookState comic={comic} book={book} />}
          onPick={setTicked}
        />
      ) : null}
      <div className={styles.field}>
        <span className={styles.label}>{t.folder}</span>
        <div className={styles.path}>
          <input type="text" readOnly value={folder} aria-label={t.folder} title={folder} />
          <IconButton
            label={t.chooseFolder}
            onClick={() =>
              void dialogsBridge.chooseOutputDirectory(folder).then(({ path }) => path && setFolder(path), report)
            }
          >
            <Folder size={18} />
          </IconButton>
        </div>
      </div>
      <KeptPages pages={comic.kept_pages} />
      <Button
        size="lg"
        data-tour="export"
        icon={<Download size={16} />}
        disabled={busy || exporting !== null || (isLibrary ? picked.length === 0 : running)}
        onClick={() => void start()}
      >
        {isLibrary ? format(t.exportBooks, { n: picked.length }) : comic.exported ? t.exportAgain : t.export}
      </Button>
      {exporting ? (
        <div className={styles.progress}>
          <span>{t.exporting}</span>
          <progress max={exporting.total} value={isLibrary ? exporting.done : undefined} aria-label={t.exporting} />
          {isLibrary ? <span className={styles.count}>{`${exporting.done} / ${exporting.total}`}</span> : null}
        </div>
      ) : running || comic.error ? (
        <Progress comic={comic} />
      ) : null}
      {comic.export_error ? (
        <p className={styles.problem} role="alert">
          {known[comic.export_error] ?? comic.export_error}
        </p>
      ) : null}
      {comic.exported && !exporting ? (
        <div className={styles.done}>
          <Check size={18} aria-hidden />
          <span className={styles.name}>{comic.exported.split(/[\\/]/).pop()}</span>
          <Button
            variant="ghost"
            className={styles.soft}
            icon={<Folder size={16} />}
            onClick={() => void dialogsBridge.revealFile(comic.exported).catch(report)}
          >
            {t.show}
          </Button>
        </div>
      ) : null}
      <Problem />
    </div>
  );
}
