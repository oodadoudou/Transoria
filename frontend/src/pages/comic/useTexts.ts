import { useMemo, useState } from "react";
import { comicBridge, type ComicChanges, type ComicPlace, type ComicSnapshot, type ComicText } from "@/bridge";
import { format, useMessages } from "@/locales";
import { useToastStore } from "@/store/useToastStore";
import type { Replaceable } from "./textFilter";
import { asError, useComicStore } from "./useComicStore";
import { useLatest } from "./useLatest";

const NONE: ComicText[] = [];
let lastReplaced = "";

export const regionKey = (region: ComicPlace): string => `${region.canvas_id}/${region.region_id}`;

/** Every text of the comic or of one book, and the number each has on the pages. */
export function useTexts(comic: ComicSnapshot, book?: string) {
  const { value, error } = useLatest(`${comic.task_id}\n${book ?? ""}`, comic.revision, () =>
    comicBridge.texts(comic.task_id, book),
  );
  const items = value?.items ?? NONE;
  const numbers = useMemo(() => new Map(items.map((item, index) => [regionKey(item), index + 1])), [items]);
  return { items, numbers, error, isLoaded: value !== null };
}

export type Press = Pick<MouseEvent, "metaKey" | "ctrlKey" | "shiftKey">;

/** A tick adds or takes one away, with Shift everything in between. */
export const tickOf = (event: { nativeEvent: Event }): Press => {
  const { shiftKey } = event.nativeEvent as MouseEvent;
  return { shiftKey, metaKey: !shiftKey, ctrlKey: false };
};

/** A click picks one, with ⌘ or Ctrl one more, with Shift everything in between. */
export function usePicked(first: string | null) {
  const [picked, setPicked] = useState<readonly string[]>(first ? [first] : []);
  const pick = (key: string, press: Press, order: readonly string[]) => {
    const last = picked[picked.length - 1];
    if (press.shiftKey && last && order.includes(last)) {
      const [from, to] = [order.indexOf(last), order.indexOf(key)].sort((a, b) => a - b);
      const between = order.slice(from, to + 1).filter((item) => item !== last);
      setPicked([...new Set([...picked.filter((item) => item !== last), ...between]), last]);
    } else if (press.metaKey || press.ctrlKey) {
      setPicked(picked.includes(key) ? picked.filter((item) => item !== key) : [...picked, key]);
    } else {
      setPicked([key]);
    }
  };
  return { picked, setPicked, pick };
}

/** All of them, the last one on the page in view so that the view stays. */
export function allPicked(items: readonly ComicText[], path: string): string[] {
  const last = items.find((item) => item.page === path) ?? items[0];
  return last ? [...items.filter((item) => item !== last), last].map(regionKey) : [];
}

/** The page that is shown: where the person was, or the first one. */
export function usePath(comic: ComicSnapshot, book = "") {
  const path = useComicStore((state) => state.pages[book]);
  const showPage = useComicStore((state) => state.showPage);
  const setPath = (next: string) => showPage(book, next);
  const isKnown = comic.pages.some((page) => page.path === path);
  return [isKnown && path ? path : (comic.pages[0]?.path ?? ""), setPath] as const;
}

/** What can be done with texts, everywhere they are shown. */
export function useTextActions(comic: ComicSnapshot) {
  const t = useMessages().comic;
  const { apply, save, busy, refresh } = useComicStore();
  const taskId = comic.task_id;
  return {
    // While something is being made, what is asked for waits its turn.
    canRun: !busy && comic.status !== "stopping" && Boolean(comic.plan.profile_id),
    edit: (regions: ComicPlace[], changes: ComicChanges) => save(() => comicBridge.edit(taskId, regions, changes)),
    redo: (regions: ComicPlace[], result: "source_text" | "translation" | "patch", wish?: string) =>
      apply(() => comicBridge.redo(taskId, regions, result, wish)),
    takeRefused: (region: ComicPlace) => save(() => comicBridge.takeRefused(taskId, region)),
    replace: async (regions: ComicPlace[], field: Replaceable, old: string, now: string, withTerms: boolean) => {
      let n = 0;
      const isDone = await save(async () => {
        const answer = await comicBridge.replaceTexts(taskId, regions, field, old, now, withTerms);
        n = answer.replaced;
        return answer;
      });
      if (!isDone) return false;
      // Only the last one can be taken back.
      const { push, dismiss } = useToastStore.getState();
      dismiss(lastReplaced);
      lastReplaced = push({
        variant: "success",
        title: format(t.replacedTexts, { n }),
        durationMs: 8000,
        action: { label: t.undo, run: () => void save(() => comicBridge.undoReplace(taskId)) },
      });
      return true;
    },
    say: (regions: ComicPlace[], name: string) =>
      save(async () => {
        const { person } = await comicBridge.addPerson(taskId, name);
        return comicBridge.edit(taskId, regions, { speaker: person });
      }),
    remove: async (regions: ComicPlace[]) => {
      if (!(await save(() => comicBridge.removeBoxes(taskId, regions, true)))) return;
      useToastStore.getState().push({
        variant: "success",
        title: format(t.removed, { n: regions.length }),
        durationMs: 8000,
        action: {
          label: t.undo,
          run: () =>
            void comicBridge
              .removeBoxes(taskId, regions, false)
              .then(refresh, (error) => useComicStore.setState({ error: asError(error) })),
        },
      });
    },
  };
}
