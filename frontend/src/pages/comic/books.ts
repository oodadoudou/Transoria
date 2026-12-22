import type { ComicBook, ComicSnapshot } from "@/bridge";

type Named = Pick<ComicBook, "id">;

/** The book a page or text belongs to: their paths start with the book's, which may lie inside another one's folder. */
export function bookOf<T extends Named>(books: readonly T[], path: string): T | null {
  return books.reduce<T | null>((best, book) => {
    const isInside = book.id === "" || path === book.id || path.startsWith(`${book.id}/`);
    return isInside && (best === null || book.id.length > best.id.length) ? book : best;
  }, null);
}

export const chosenBooks = (comic: Pick<ComicSnapshot, "books">): ComicBook[] => comic.books.filter((book) => book.chosen);

export function shownBook(comic: Pick<ComicSnapshot, "books">, id: string | null): ComicBook | null {
  const books = chosenBooks(comic);
  return books.find((book) => book.id === id) ?? books[0] ?? null;
}

/** Files are listed without their ending. */
export const bookName = (book: Pick<ComicBook, "title" | "kind">): string =>
  book.kind === "epub" || book.kind === "pdf" ? book.title.replace(/\.[^./]+$/, "") : book.title;

/** What an export takes when nothing was ticked: what is ready and not out yet, or else everything ready. */
export function toExport(books: readonly ComicBook[]): string[] {
  const ready = books.filter((book) => book.chosen && book.ready);
  const fresh = ready.filter((book) => !book.exported);
  return (fresh.length > 0 ? fresh : ready).map((book) => book.id);
}

export const canExport = (book: ComicBook): boolean => book.chosen && (book.ready || book.texts > book.todo);
