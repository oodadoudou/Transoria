import { useState, type ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import type { ComicBook } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { bookProblem } from "./BookState";
import { bookName } from "./books";
import { KeptPages } from "./KeptPages";
import styles from "./comic.module.css";

interface BookListProps {
  books: readonly ComicBook[];
  picked: readonly string[];
  /** Beside "all". */
  summary: ReactNode;
  disabled?: boolean;
  isFixed?: (book: ComicBook) => boolean;
  state: (book: ComicBook) => ReactNode;
  /** Unfolds below a book. */
  detail?: (book: ComicBook) => ReactNode;
  onPick: (ids: string[]) => void;
}

/** Books with a tick each, and one for all. */
export function BookList({ books, picked, summary, disabled, isFixed = () => false, state, detail, onPick }: BookListProps) {
  const t = useMessages().comic;
  const [open, setOpen] = useState<string | null>(null);
  // One that could not be opened is only tried again when ticked itself.
  const free = books.filter((book) => !isFixed(book) && (book.ready || !book.error)).map((book) => book.id);
  const isAll = free.length > 0 && free.every((id) => picked.includes(id));
  return (
    <ul className={styles.books} data-tour="books">
      <li>
        <label className={styles.book}>
          <input
            type="checkbox"
            checked={isAll}
            ref={(box) => {
              if (box) box.indeterminate = !isAll && picked.length > 0;
            }}
            disabled={disabled || free.length === 0}
            onChange={() => onPick(isAll ? [] : free)}
          />
          <strong className={styles.name}>{t.all}</strong>
          <span className={styles.quiet}>{summary}</span>
        </label>
      </li>
      {books.map((book) => {
        const problem = bookProblem(book, t);
        return (
          <li key={book.id}>
            <div className={styles.bookRow}>
              <label className={styles.book} data-off={isFixed(book) || undefined}>
                <input
                  type="checkbox"
                  checked={picked.includes(book.id)}
                  disabled={disabled || isFixed(book)}
                  onChange={() =>
                    onPick(picked.includes(book.id) ? picked.filter((id) => id !== book.id) : [...picked, book.id])
                  }
                />
                <span className={styles.name} title={bookName(book)}>
                  {bookName(book)}
                </span>
                {state(book)}
              </label>
              {detail ? (
                <IconButton
                  label={t.seePages}
                  aria-expanded={open === book.id}
                  onClick={() => setOpen(open === book.id ? null : book.id)}
                >
                  <ChevronRight size={16} />
                </IconButton>
              ) : null}
            </div>
            {problem ? (
              <p className={styles.failed} title={book.error}>
                {problem}
              </p>
            ) : null}
            <KeptPages pages={book.kept_pages} />
            {detail && open === book.id ? detail(book) : null}
          </li>
        );
      })}
    </ul>
  );
}
