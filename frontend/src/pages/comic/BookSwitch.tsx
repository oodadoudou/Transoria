import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { ChevronDown, ChevronLeft, ChevronRight } from "lucide-react";
import type { ComicBook, ComicSnapshot } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { BookState } from "./BookState";
import { bookName, chosenBooks } from "./books";
import { useComicStore } from "./useComicStore";
import styles from "./comic.module.css";

export function BookSwitch({ comic, book }: { comic: ComicSnapshot; book: ComicBook }) {
  const t = useMessages().comic;
  const show = useComicStore((state) => state.showBook);
  const [isOpen, setIsOpen] = useState(false);
  const anchor = useRef<HTMLDivElement>(null);
  const books = chosenBooks(comic);
  const at = books.findIndex((item) => item.id === book.id);
  useEscapeKey(() => setIsOpen(false), isOpen);

  useEffect(() => {
    if (!isOpen) return;
    anchor.current?.querySelector<HTMLElement>("li [aria-current]")?.focus();
    const outside = (event: Event) => {
      if (!anchor.current?.contains(event.target as Node)) setIsOpen(false);
    };
    document.addEventListener("pointerdown", outside, true);
    return () => document.removeEventListener("pointerdown", outside, true);
  }, [isOpen]);

  const onKeyDown = (event: KeyboardEvent) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const rows = [...(anchor.current?.querySelectorAll<HTMLElement>("li button") ?? [])];
    rows[rows.indexOf(document.activeElement as HTMLElement) + step]?.focus();
  };

  return (
    <div ref={anchor} className={styles.switch} data-tour="switch">
      <IconButton label={t.previousBook} disabled={at <= 0} onClick={() => show(books[at - 1].id)}>
        <ChevronLeft size={18} />
      </IconButton>
      <button
        type="button"
        className={styles.current}
        aria-expanded={isOpen}
        aria-label={`${t.book} ${bookName(book)}`}
        title={bookName(book)}
        onClick={() => setIsOpen(!isOpen)}
      >
        <span className={styles.name}>{bookName(book)}</span>
        <ChevronDown size={14} aria-hidden />
      </button>
      <IconButton label={t.nextBook} disabled={at === books.length - 1} onClick={() => show(books[at + 1].id)}>
        <ChevronRight size={18} />
      </IconButton>
      {isOpen ? (
        <ul className={styles.menu} onKeyDown={onKeyDown}>
          {books.map((item) => (
            <li key={item.id}>
              <button
                type="button"
                className={styles.item}
                aria-current={item.id === book.id || undefined}
                onClick={() => {
                  setIsOpen(false);
                  show(item.id);
                }}
              >
                <span className={styles.name}>{bookName(item)}</span>
                <BookState comic={comic} book={item} />
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
