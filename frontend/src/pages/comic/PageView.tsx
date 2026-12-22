import { useCallback, useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, Eye, SquareDashedMousePointer } from "lucide-react";
import { comicBridge, type ComicBox, type ComicPageRegion, type ComicPlace, type ComicSnapshot } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { Boxes, type Frame } from "./Boxes";
import { problemText } from "./Problem";
import { centred } from "./box";
import { isRunning } from "./steps";
import { useComicStore } from "./useComicStore";
import { useLatest } from "./useLatest";
import { regionKey, useTextActions } from "./useTexts";
import styles from "./comic.module.css";

const WIDTH = 1200;
const NONE: ComicPageRegion[] = [];

interface PageViewProps {
  comic: ComicSnapshot;
  path: string;
  /** Texts are read where the original is; a translation is moved on the finished page. */
  frame: Frame;
  marksDoubts?: boolean;
  picked: readonly string[];
  numbers: ReadonlyMap<string, number>;
  onPick: (keys: readonly string[]) => void;
  onTurn: (path: string) => void;
}

export function PageView({ comic, path, frame, marksDoubts = false, picked, numbers, onPick, onTurn }: PageViewProps) {
  const messages = useMessages();
  const t = messages.comic;
  const { save } = useComicStore();
  const { edit, redo, remove } = useTextActions(comic);
  const [comparing, setComparing] = useState(false);
  const [isDrawing, setIsDrawing] = useState(false);
  const stopDrawing = useCallback(() => setIsDrawing(false), []);
  const taskId = comic.task_id;
  const key = `${taskId}\n${path}`;
  const showsResult = frame === "area";
  const texts = useLatest(key, comic.revision, () => comicBridge.page(taskId, path));
  const original = useLatest(key, "", () => comicBridge.picture(taskId, path, false, WIDTH));
  const result = useLatest(showsResult ? key : "", showsResult ? comic.revision : "", async () =>
    showsResult ? comicBridge.picture(taskId, path, true, WIDTH) : null,
  );
  const at = comic.pages.findIndex((page) => page.path === path);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement;
      if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
      if (target.closest("input, textarea, [role=combobox], [role=dialog]")) return;
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      const next = step ? comic.pages[at + step] : undefined;
      if (next) onTurn(next.path);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [comic.pages, at, onTurn]);

  const page = comic.pages[at];
  if (!page) return <div className={styles.canvas} />;

  const regions = texts.value?.regions ?? NONE;
  const isOriginal = !showsResult || comparing;
  const source = (isOriginal ? original.value : (result.value ?? original.value))?.data_url;
  const problem = result.error ?? original.error;
  const release = () => setComparing(false);

  const draw = async (box: ComicBox, isPlaced = true) => {
    const added: ComicPlace[] = [];
    await save(async () => {
      const answer = await comicBridge.addBox(taskId, path, box);
      added.push(answer.added);
      return answer;
    });
    if (added.length === 0) return;
    onPick(added.map(regionKey));
    if (!isPlaced) return;
    const now = useComicStore.getState();
    if (now.comic?.task_id !== taskId || now.busy || isRunning(now.comic) || !now.comic.plan.profile_id) return;
    await redo(added, showsResult ? "translation" : "source_text");
  };

  return (
    <div className={styles.canvas}>
      <div key={path} className={page.height > page.width * 2 ? styles.long : styles.single}>
        <div
          className={styles.sheet}
          style={{ aspectRatio: `${page.width} / ${page.height}`, "--ratio": page.width / page.height } as React.CSSProperties}
        >
          {source ? <img src={source} alt="" draggable={false} /> : null}
          {!source && problem ? (
            <p className={styles.problem} role="alert">
              {problemText(problem, messages)}
            </p>
          ) : null}
          {comparing ? null : (
            <Boxes
              page={page}
              frame={frame}
              regions={regions}
              picked={picked}
              numbers={numbers}
              marksDoubts={marksDoubts}
              isFixed={!page.editable}
              isDrawing={isDrawing}
              onStopDrawing={stopDrawing}
              onPick={(region, press) => {
                const chosen = regionKey(region);
                const isMore = press.metaKey || press.ctrlKey || press.shiftKey;
                if (!isMore) onPick([chosen]);
                else onPick(picked.includes(chosen) ? picked.filter((item) => item !== chosen) : [...picked, chosen]);
              }}
              onPlace={(region, box) =>
                save(() => comicBridge.moveBox(taskId, region, path, frame === "box" ? { box } : { area: box }))
              }
              onType={(region, text) => edit([region], frame === "box" ? { source_text: text } : { translation: text })}
              onDraw={(box) => void draw(box)}
              onRemove={(chosen) => void remove(chosen)}
            />
          )}
        </div>
      </div>
      <div className={styles.pager}>
        <IconButton label={t.previous} disabled={at === 0} onClick={() => onTurn(comic.pages[at - 1].path)}>
          <ChevronLeft size={18} />
        </IconButton>
        <span>
          {at + 1} / {comic.pages.length}
        </span>
        <IconButton label={t.next} disabled={at === comic.pages.length - 1} onClick={() => onTurn(comic.pages[at + 1].path)}>
          <ChevronRight size={18} />
        </IconButton>
        <IconButton
          label={t.addBox}
          active={isDrawing}
          aria-pressed={isDrawing}
          disabled={!page.editable}
          onClick={(event) => {
            // From the keyboard the box starts in the middle and is moved from there.
            if (event.detail > 0) setIsDrawing(!isDrawing);
            else void draw(centred(page), false);
          }}
        >
          <SquareDashedMousePointer size={18} />
        </IconButton>
        {showsResult ? (
          <IconButton
            label={t.compare}
            active={comparing}
            className={styles.hold}
            data-tour="compare"
            aria-pressed={comparing}
            onPointerDown={() => setComparing(true)}
            onPointerUp={release}
            onPointerLeave={release}
            onPointerCancel={release}
            onBlur={release}
            onContextMenu={(event) => event.preventDefault()}
            onKeyDown={(event) => (event.key === " " || event.key === "Enter") && setComparing(true)}
            onKeyUp={release}
          >
            <Eye size={18} />
          </IconButton>
        ) : null}
      </div>
    </div>
  );
}
