import type { ComicScreen } from "./steps";

const KEY = "transoria.comic.open";

export interface LastOpen {
  taskId: string;
  screen: ComicScreen;
  book: string | null;
}

/** The page can be reloaded under the user at any time; which comic was open must survive that. */
export function lastOpen(): LastOpen | null {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(KEY) ?? "null") as Partial<LastOpen> | null;
    return saved?.taskId && saved.screen ? { taskId: saved.taskId, screen: saved.screen, book: saved.book ?? null } : null;
  } catch {
    return null;
  }
}

export function rememberOpen(open: LastOpen | null): void {
  try {
    if (open) window.sessionStorage.setItem(KEY, JSON.stringify(open));
    else window.sessionStorage.removeItem(KEY);
  } catch {
    // Without storage the list of comics opens instead.
  }
}
