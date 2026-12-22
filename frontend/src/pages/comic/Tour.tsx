import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { useSettingsStore } from "@/store/useSettingsStore";
import type { Messages } from "@/locales/types";
import type { ComicScreen } from "./steps";
import styles from "./comic.module.css";

type Place = keyof Messages["comic"]["tips"];

const PLACES: Record<ComicScreen | "home", readonly Place[]> = {
  home: ["drop"],
  confirm: ["books", "options", "component", "prompt", "plan", "trial"],
  texts: ["switch", "progress", "texts", "boxes"],
  terms: ["terms"],
  translation: ["list", "again", "compare"],
  export: ["export"],
};
/** Not always there. */
const EXTRA: ReadonlySet<Place> = new Set(["books", "switch", "trial"]);
const BUBBLE_WIDTH = 280;
const BUBBLE_HEIGHT = 110;
const GAP = 8;
const NONE: readonly string[] = [];

function markSeen(pages: readonly string[]): void {
  const settings = useSettingsStore.getState();
  const seen = settings.app.draft?.comic_tour_seen ?? NONE;
  if (pages.every((page) => seen.includes(page))) return;
  settings.updateField("app", "comic_tour_seen", [...new Set([...seen, ...pages])]);
  void settings.saveNow("app");
}

const target = (place: Place) => document.querySelector<HTMLElement>(`[data-tour="${place}"]`);

interface TourProps {
  screen: ComicScreen | "home";
  /** Grows by one each time the person asks to see this page's tour again. */
  replay: number;
}

export function Tour({ screen, replay }: TourProps) {
  const t = useMessages().comic;
  const [waiting, setWaiting] = useState<readonly Place[]>([]);
  const [box, setBox] = useState<DOMRect | null>(null);
  const [asked, setAsked] = useState(replay);
  const isKnown = useSettingsStore((state) => state.app.draft !== null);

  useEffect(() => {
    if (!isKnown) return;
    const isAsked = replay !== asked;
    setAsked(replay);
    const seen = useSettingsStore.getState().app.draft?.comic_tour_seen ?? NONE;
    const here = PLACES[screen].filter((place) => !EXTRA.has(place) || target(place));
    setWaiting(isAsked || !seen.includes(screen) ? here : []);
    // Only a new page or a replay starts a tour.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [screen, replay, isKnown]);

  const place = waiting[0];
  useEffect(() => {
    setBox(null);
    if (!place) return;
    const measure = () => {
      const next = target(place)?.getBoundingClientRect() ?? null;
      setBox((old) =>
        old && next && ["left", "top", "width", "height"].every((side) => old[side as "left"] === next[side as "left"])
          ? old
          : next,
      );
    };
    measure();
    // Places appear and move while the page loads.
    const timer = window.setInterval(measure, 200);
    return () => window.clearInterval(timer);
  }, [place]);

  const next = useCallback(() => setWaiting((places) => places.slice(1)), []);
  const skip = useCallback(() => {
    markSeen(Object.keys(PLACES));
    setWaiting([]);
  }, []);

  const isShown = Boolean(place && box);
  // Seeing it once is enough, however it ends.
  useEffect(() => {
    if (isShown && place && PLACES[screen].includes(place)) markSeen([screen]);
  }, [isShown, place, screen]);
  useEscapeKey(skip, isShown);
  useEffect(() => {
    if (!isShown || !place) return;
    const onClick = (event: MouseEvent) => {
      if (target(place)?.contains(event.target as Node)) next();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "ArrowRight" || (event.target as HTMLElement).closest("input, textarea, [role=combobox]")) return;
      event.stopPropagation();
      next();
    };
    document.addEventListener("click", onClick, true);
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("click", onClick, true);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [isShown, next, place]);

  if (!place || !box) return null;
  const left = Math.max(12, Math.min(box.left, window.innerWidth - BUBBLE_WIDTH - 12));
  const below = box.bottom + GAP * 2;
  const above = box.top - GAP * 2 - BUBBLE_HEIGHT;
  const top = below + BUBBLE_HEIGHT < window.innerHeight ? below : Math.max(12, above);
  const all = PLACES[screen].filter(target);
  return createPortal(
    <>
      <div
        className={styles.spot}
        style={{ left: box.left - GAP, top: box.top - GAP, width: box.width + GAP * 2, height: box.height + GAP * 2 }}
      />
      <div className={styles.bubble} role="dialog" aria-label={t.tour} style={{ left, top, width: BUBBLE_WIDTH }}>
        <p>{t.tips[place]}</p>
        <div className={styles.row}>
          <span className={styles.dots} aria-hidden>
            {all.length > 1 ? all.map((item) => <i key={item} data-on={item === place || undefined} />) : null}
          </span>
          <button type="button" onClick={skip}>
            {t.skip}
          </button>
          <button type="button" className={styles.nextTip} onClick={next}>
            {t.nextTip}
          </button>
        </div>
      </div>
    </>,
    document.body,
  );
}
