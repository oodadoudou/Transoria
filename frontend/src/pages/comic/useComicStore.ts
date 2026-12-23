import { create } from "zustand";
import { BridgeError, comicBridge, type ComicPlan, type ComicSettings, type ComicSnapshot } from "@/bridge";
import { bookOf } from "./books";
import { lastOpen, rememberOpen } from "./lastOpen";
import { followed, isRunning, reachable, screenToOpen, type ComicScreen } from "./steps";

/** What was changed in the settings and not saved yet. */
export type SettingsDraft = { settings?: ComicSettings; plan?: ComicPlan };

interface ComicState {
  comic: ComicSnapshot | null;
  screen: ComicScreen;
  /** The text to show first on the next screen. */
  wanted: string | null;
  /** The book that is shown; null is the first. */
  book: string | null;
  /** The page shown last in each book. */
  pages: Readonly<Record<string, string>>;
  busy: boolean;
  /** The comic that was open before the page was reloaded is on its way. */
  returning: boolean;
  /** Null while the settings are closed; kept while the person is away to add a model. */
  settingsDraft: SettingsDraft | null;
  error: BridgeError | null;
  open: (load: () => Promise<ComicSnapshot>) => Promise<void>;
  comeBack: () => Promise<void>;
  close: () => void;
  go: (screen: ComicScreen, wanted?: string) => void;
  showBook: (id: string) => void;
  showPage: (book: string, path: string) => void;
  /** Runs a change and takes over the state it answers with. */
  apply: (change: (comic: ComicSnapshot) => Promise<ComicSnapshot>) => Promise<boolean>;
  /** Like apply, but leaves the controls usable: a click that takes the focus from a field must still count. */
  save: (change: (comic: ComicSnapshot) => Promise<ComicSnapshot>) => Promise<boolean>;
  /** Other languages, models or prompts, also in the middle of a run: that one stops and goes on with them. */
  reconfigure: (plan: ComicPlan, settings: ComicSettings | null, presetId?: string) => Promise<boolean>;
  refresh: () => Promise<void>;
  clearError: () => void;
  openSettings: () => void;
  draftSettings: (part: SettingsDraft) => void;
  closeSettings: () => void;
}

const STOP_POLL_MS = 300;
const soon = () => new Promise((resolve) => window.setTimeout(resolve, STOP_POLL_MS));

export function asError(error: unknown): BridgeError {
  if (BridgeError.isBridgeError(error)) return error;
  const message = error instanceof Error ? error.message : String(error);
  return new BridgeError({ code: "bridge.io_error", message, retryable: true });
}

export const useComicStore = create<ComicState>((set, get) => {
  // A slow answer must not replace the state of a newer one.
  let latest = 0;

  const settle = (ticket: number, comic: ComicSnapshot): void => {
    const before = get().comic;
    if (ticket < latest || before?.task_id !== comic.task_id) return;
    latest = ticket;
    const typing = document.activeElement instanceof HTMLElement && document.activeElement.matches("input, textarea");
    const next = typing ? null : followed(before, comic, get().screen);
    set({ comic, ...(next ? { screen: next } : {}) });
  };

  let tickets = 0;

  let queue: Promise<unknown> = Promise.resolve();

  /** One change after the other, so none is refused and none overtakes another. */
  const inTurn = (change: (comic: ComicSnapshot) => Promise<ComicSnapshot>): Promise<boolean> => {
    const started = get().comic;
    if (!started) return Promise.resolve(false);
    const run = queue.then(async () => {
      const now = get().comic;
      try {
        const answer = await change(now?.task_id === started.task_id ? now : started);
        settle(++tickets, answer);
        return true;
      } catch (error) {
        set({ error: asError(error) });
        return false;
      }
    });
    queue = run;
    return run;
  };

  return {
    comic: null,
    screen: "confirm",
    wanted: null,
    book: null,
    pages: {},
    busy: false,
    returning: lastOpen() !== null,
    settingsDraft: null,
    error: null,

    open: async (load) => {
      if (get().busy) return;
      set({ busy: true, error: null });
      try {
        const comic = await load();
        latest = ++tickets;
        const { place } = comic;
        set({ comic, settingsDraft: null, screen: screenToOpen(comic), wanted: null, book: place?.book || null, pages: place?.pages ?? {} });
      } catch (error) {
        set({ error: asError(error) });
      } finally {
        set({ busy: false });
      }
    },

    comeBack: async () => {
      // The first call is still at it, and says itself when it is done.
      if (get().busy) return;
      const last = lastOpen();
      if (last && !get().comic) {
        await get().open(() => comicBridge.snapshot(last.taskId));
        const { comic, error } = get();
        if (comic && reachable(comic).includes(last.screen)) set({ screen: last.screen, book: last.book });
        if (error?.code === "bridge.not_found") {
          rememberOpen(null);
          set({ error: null });
        }
      }
      set({ returning: false });
    },

    close: () => set({ comic: null, settingsDraft: null, error: null }),
    go: (screen, wanted) => {
      const book = wanted ? (bookOf(get().comic?.books ?? [], wanted)?.id ?? null) : get().book;
      set({ screen, wanted: wanted ?? null, book, error: null });
    },
    showBook: (book) => set({ book, wanted: null, error: null }),
    showPage: (book, path) => {
      if (get().pages[book] !== path) set({ pages: { ...get().pages, [book]: path } });
    },
    clearError: () => set({ error: null }),
    openSettings: () => {
      // One that was not started yet has only its preset.
      if (get().comic?.settings) set({ settingsDraft: {}, error: null });
    },
    draftSettings: (part) => {
      const { settingsDraft } = get();
      // A field that is typed in reports after the settings were closed.
      if (settingsDraft) set({ settingsDraft: { ...settingsDraft, ...part } });
    },
    closeSettings: () => set({ settingsDraft: null }),

    apply: async (change) => {
      if (get().busy) return false;
      set({ busy: true, error: null });
      try {
        return await inTurn(change);
      } finally {
        set({ busy: false });
      }
    },

    save: (change) => {
      set({ error: null });
      return inTurn(change);
    },

    reconfigure: async (plan, settings, presetId) => {
      const changed = await get().apply(async ({ task_id }) => {
        let now = await comicBridge.snapshot(task_id);
        const { run } = now;
        if (now.status === "running") now = await comicBridge.stop(task_id);
        while (isRunning(now)) {
          settle(++tickets, now);
          await soon();
          now = await comicBridge.snapshot(task_id);
        }
        if (settings) await comicBridge.configure(task_id, settings);
        now = await comicBridge.plan(task_id, plan, presetId);
        return run === "all" || run === "trial" ? comicBridge.start(task_id, run === "trial" && now.can_try) : now;
      });
      // Part of it may have been saved.
      if (!changed) await get().refresh();
      return changed;
    },

    refresh: async () => {
      const comic = get().comic;
      if (!comic) return;
      const ticket = ++tickets;
      try {
        settle(ticket, await comicBridge.snapshot(comic.task_id));
      } catch (error) {
        const failure = asError(error);
        if (failure.code === "bridge.not_found" && get().comic?.task_id === comic.task_id) {
          set({ comic: null, settingsDraft: null, error: failure });
        }
      }
    },
  };
});

useComicStore.subscribe(({ comic, screen, book, returning }, before) => {
  if (comic?.task_id === before.comic?.task_id && screen === before.screen && book === before.book) return;
  if (!returning) rememberOpen(comic ? { taskId: comic.task_id, screen, book } : null);
});

const REMEMBER_MS = 400;
let remembering = 0;
let unsaved: (() => void) | null = null;

/** Kept with the job itself, so it is still known after the app was closed. */
useComicStore.subscribe(({ comic, screen, book, pages }, before) => {
  if (before.comic && comic?.task_id !== before.comic.task_id) {
    unsaved?.();
    return;
  }
  if (!comic || !before.comic || (screen === before.screen && book === before.book && pages === before.pages)) return;
  window.clearTimeout(remembering);
  unsaved = () => {
    window.clearTimeout(remembering);
    unsaved = null;
    // Only a convenience: without it the comic opens at its first page.
    comicBridge.remember(comic.task_id, { screen, book: book ?? "", pages }).catch(() => undefined);
  };
  remembering = window.setTimeout(unsaved, REMEMBER_MS);
});
