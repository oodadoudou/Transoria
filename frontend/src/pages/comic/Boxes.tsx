import { useEffect, useRef, useState } from "react";
import type { ComicBox, ComicPageRegion } from "@/bridge";
import { useMessages } from "@/locales";
import { drawn, GRIPS, moved, resized, type Grip, type Size } from "./box";
import { DraftField } from "./DraftField";
import { regionKey, type Press } from "./useTexts";
import styles from "./comic.module.css";

/** `box` is where the original text is, `area` where the translation goes. */
export type Frame = "box" | "area";

const DRAG_FROM = 8;
const NUDGE = 4;
const NO_KEYS: Press = { metaKey: false, ctrlKey: false, shiftKey: false };
const ARROWS: Record<string, readonly [number, number]> = {
  ArrowLeft: [-1, 0],
  ArrowRight: [1, 0],
  ArrowUp: [0, -1],
  ArrowDown: [0, 1],
};

export interface BoxActions {
  onPick: (region: ComicPageRegion, press: Press) => void;
  onPlace: (region: ComicPageRegion, box: ComicBox) => Promise<boolean>;
  onType: (region: ComicPageRegion, text: string) => Promise<boolean>;
  onDraw: (box: ComicBox) => void;
  onRemove: (regions: ComicPageRegion[]) => void;
}

interface BoxesProps extends BoxActions {
  page: Size;
  frame: Frame;
  regions: ComicPageRegion[];
  picked: readonly string[];
  numbers: ReadonlyMap<string, number>;
  marksDoubts: boolean;
  isFixed: boolean;
  isDrawing: boolean;
  onStopDrawing: () => void;
}

interface Drag {
  key: string;
  grip: Grip | null;
  from: readonly [number, number];
  box: ComicBox;
  isMoving: boolean;
}

export function Boxes(props: BoxesProps) {
  const { page, frame, regions, picked, numbers, marksDoubts, isFixed, isDrawing, onStopDrawing } = props;
  const t = useMessages().comic;
  const layer = useRef<HTMLDivElement>(null);
  const drag = useRef<Drag | null>(null);
  const wasDragged = useRef(false);
  // Shown until the saved place comes back with the page.
  const [placed, setPlaced] = useState<Record<string, ComicBox>>({});
  const [typing, setTyping] = useState<string | null>(null);
  const [sketch, setSketch] = useState<{ from: [number, number]; to: [number, number] } | null>(null);
  const single = picked.length === 1 ? picked[0] : null;

  useEffect(() => setPlaced({}), [regions]);
  useEffect(() => setTyping((key) => (key === single ? key : null)), [single]);
  // A box of another page arrives after it was picked; later changes must not scroll again.
  const shownFor = useRef<string | null>(null);
  useEffect(() => {
    if (single === shownFor.current) return;
    const box = single && layer.current?.querySelector(`[data-key="${CSS.escape(single)}"]`);
    if (box) box.scrollIntoView({ block: "nearest" });
    if (box || !single) shownFor.current = single;
  }, [single, regions]);
  useEffect(() => {
    if (!isDrawing) return;
    const onKey = (event: KeyboardEvent) => event.key === "Escape" && onStopDrawing();
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      setSketch(null);
    };
  }, [isDrawing, onStopDrawing]);

  /** Where the pointer is, in pixels of the page. */
  const at = (event: React.PointerEvent): [number, number] => {
    const sheet = (layer.current as HTMLDivElement).getBoundingClientRect();
    const scale = page.width / sheet.width;
    return [(event.clientX - sheet.left) * scale, (event.clientY - sheet.top) * scale];
  };
  const scale = () => page.width / ((layer.current as HTMLDivElement).getBoundingClientRect().width || 1);
  const boxOf = (region: ComicPageRegion) => placed[regionKey(region)] ?? region[frame];

  const place = (region: ComicPageRegion, box: ComicBox) => {
    const key = regionKey(region);
    setPlaced((boxes) => ({ ...boxes, [key]: box }));
    void props.onPlace(region, box).then((saved) => {
      if (!saved) setPlaced(({ [key]: _, ...others }) => others);
    });
  };

  const grab = (region: ComicPageRegion, grip: Grip | null) => (event: React.PointerEvent<HTMLElement>) => {
    if (isFixed || event.button !== 0) return;
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    wasDragged.current = false;
    drag.current = { key: regionKey(region), grip, from: at(event), box: boxOf(region), isMoving: false };
  };
  const target = (event: React.PointerEvent): ComicBox | null => {
    const now = drag.current;
    if (!now) return null;
    const [dx, dy] = at(event).map((value, axis) => value - now.from[axis]);
    if (!now.isMoving && Math.hypot(dx, dy) < DRAG_FROM * scale()) return null;
    now.isMoving = true;
    return now.grip ? resized(now.box, now.grip, dx, dy) : moved(now.box, dx, dy, page);
  };
  const pull = (event: React.PointerEvent) => {
    const key = drag.current?.key;
    const box = target(event);
    if (key && box) setPlaced((boxes) => ({ ...boxes, [key]: box }));
  };
  const drop = (region: ComicPageRegion) => (event: React.PointerEvent) => {
    const box = target(event);
    drag.current = null;
    if (!box) return;
    wasDragged.current = true;
    place(region, box);
    if (single !== regionKey(region)) props.onPick(region, NO_KEYS);
  };
  const giveUp = () => {
    const key = drag.current?.key;
    drag.current = null;
    if (key) setPlaced(({ [key]: _, ...others }) => others);
  };

  const press = (region: ComicPageRegion) => (event: React.MouseEvent) => {
    if (wasDragged.current && event.detail > 0) {
      wasDragged.current = false;
      return;
    }
    const isAgain = single === regionKey(region) && !event.metaKey && !event.ctrlKey && !event.shiftKey;
    if (isAgain) setTyping(regionKey(region));
    else props.onPick(region, event);
  };

  const onKey = (region: ComicPageRegion) => (event: React.KeyboardEvent) => {
    if (event.key === "Delete" || event.key === "Backspace") {
      event.preventDefault();
      const chosen = regions.filter((item) => picked.includes(regionKey(item)));
      props.onRemove(chosen.includes(region) ? chosen : [region]);
      return;
    }
    const arrow = ARROWS[event.key];
    if (!arrow || !event.altKey || isFixed) return;
    event.preventDefault();
    const [dx, dy] = arrow.map((side) => side * NUDGE);
    place(region, event.shiftKey ? resized(boxOf(region), [1, 1], dx, dy) : moved(boxOf(region), dx, dy, page));
  };

  const spot = ([left, top, right, bottom]: ComicBox): React.CSSProperties => ({
    left: `${(left / page.width) * 100}%`,
    top: `${(top / page.height) * 100}%`,
    width: `${((right - left) / page.width) * 100}%`,
    height: `${((bottom - top) / page.height) * 100}%`,
  });
  const outline = sketch ? drawn(sketch.from, sketch.to, page) : null;

  return (
    <div ref={layer} className={styles.boxes} data-tour="boxes">
      {regions.map((region) => {
        const key = regionKey(region);
        const number = numbers.get(key);
        const isPicked = picked.includes(key);
        const text = frame === "box" ? region.source_text : region.translation;
        return (
          <div key={key} className={styles.place} data-picked={isPicked || undefined} style={spot(boxOf(region))}>
            <button
              type="button"
              className={styles.region}
              data-key={key}
              aria-label={`${number ?? ""} ${region.translation || region.source_text}`.trim()}
              aria-pressed={isPicked}
              data-doubt={(marksDoubts && region.issues.length > 0) || undefined}
              onPointerDown={grab(region, null)}
              onPointerMove={pull}
              onPointerUp={drop(region)}
              onPointerCancel={giveUp}
              onClick={press(region)}
              onKeyDown={onKey(region)}
            >
              {number ? <span className={styles.number}>{number}</span> : null}
            </button>
            {key === single && !isFixed && typing !== key
              ? GRIPS.map((grip) => (
                  <span
                    key={grip.join()}
                    className={styles.grip}
                    data-x={grip[0]}
                    data-y={grip[1]}
                    onPointerDown={grab(region, grip)}
                    onPointerMove={pull}
                    onPointerUp={drop(region)}
                    onPointerCancel={giveUp}
                  />
                ))
              : null}
            {typing === key ? (
              <DraftField
                autoFocus
                label={t.editBox}
                className={styles.typing}
                rows={Math.min(7, Math.max(2, Math.ceil(text.length / 14)))}
                value={text}
                onSave={(value) => props.onType(region, value)}
                onLeave={() => setTyping(null)}
              />
            ) : null}
          </div>
        );
      })}
      {isDrawing ? (
        <div
          className={styles.drawing}
          onPointerDown={(event) => {
            event.currentTarget.setPointerCapture(event.pointerId);
            setSketch({ from: at(event), to: at(event) });
          }}
          onPointerMove={(event) => {
            const to = at(event);
            setSketch((now) => now && { ...now, to });
          }}
          onPointerCancel={() => setSketch(null)}
          onPointerUp={(event) => {
            const box = sketch && drawn(sketch.from, at(event), page);
            setSketch(null);
            if (!box) return;
            onStopDrawing();
            props.onDraw(box);
          }}
        >
          {outline ? <i style={spot(outline)} /> : null}
        </div>
      ) : null}
    </div>
  );
}
