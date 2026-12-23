import { useCallback, useEffect, useRef, useState } from "react";
import { BookOpen, ChevronLeft, ChevronRight, Eye, SquareDashed, SquareDashedMousePointer, X, ZoomIn, ZoomOut } from "lucide-react";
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
const ZOOMED_WIDTH = 2400;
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
  const [isPreview, setIsPreview] = useState(false);
  const [isZoomed, setIsZoomed] = useState(false);
  const [hasBoxes, setHasBoxes] = useState(false);
  const showPreview = useCallback((isShown: boolean) => {
    setIsPreview(isShown);
    setIsZoomed(false);
    setHasBoxes(false);
    setIsDrawing(false);
  }, []);
  const taskId = comic.task_id;
  const key = `${taskId}\n${path}`;
  const showsResult = frame === "area";
  const width = isZoomed ? ZOOMED_WIDTH : WIDTH;
  const texts = useLatest(key, comic.revision, () => comicBridge.page(taskId, path));
  const original = useLatest(key, String(width), () => comicBridge.picture(taskId, path, false, width));
  const ahead = useRef<{ name: string; picture: ReturnType<typeof comicBridge.picture> } | null>(null);
  const version = `${comic.revision}\n${width}`;
  const result = useLatest(showsResult ? key : "", showsResult ? version : "", async () => {
    if (!showsResult) return null;
    return ahead.current?.name === `${key}\n${version}` ? ahead.current.picture : comicBridge.picture(taskId, path, true, width);
  });
  const at = comic.pages.findIndex((page) => page.path === path);
  const following = comic.pages[at + 1]?.path;

  // A finished page takes a moment to draw, so in the preview the next one is drawn beforehand.
  useEffect(() => {
    const name = `${taskId}\n${following}\n${version}`;
    if (!isPreview || !following || !result.value || ahead.current?.name === name) return;
    const picture = comicBridge.picture(taskId, following, true, width);
    ahead.current = { name, picture };
    picture.catch(() => {
      if (ahead.current?.name === name) ahead.current = null;
    });
  }, [isPreview, following, result.value, taskId, version, width]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement;
      if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
      if (target.closest("input, textarea, [role=combobox], [role=dialog]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "Escape") showPreview(false);
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      const next = step ? comic.pages[at + step] : undefined;
      if (next) onTurn(next.path);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [comic.pages, at, onTurn, showPreview]);

  const page = comic.pages[at];
  if (!page) return <div className={styles.canvas} />;

  const regions = texts.value?.regions ?? NONE;
  const isOriginal = !showsResult || comparing;
  const isAwaited = isPreview && !result.error;
  const source = (isOriginal ? original.value : (result.value ?? (isAwaited ? null : original.value)))?.data_url;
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
    <div className={styles.canvas} data-preview={isPreview || undefined} data-zoomed={isZoomed || undefined}>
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
          {comparing || (isPreview && !hasBoxes) ? null : (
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
        {isPreview ? null : (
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
        )}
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
        {isPreview ? (
          <>
            <IconButton label={hasBoxes ? t.hideBoxes : t.showBoxes} active={hasBoxes} onClick={() => setHasBoxes(!hasBoxes)}>
              <SquareDashed size={18} />
            </IconButton>
            <IconButton label={isZoomed ? t.zoomOut : t.zoomIn} onClick={() => setIsZoomed(!isZoomed)}>
              {isZoomed ? <ZoomOut size={18} /> : <ZoomIn size={18} />}
            </IconButton>
          </>
        ) : null}
        {showsResult ? (
          <IconButton label={isPreview ? t.close : t.preview} onClick={() => showPreview(!isPreview)}>
            {isPreview ? <X size={18} /> : <BookOpen size={18} />}
          </IconButton>
        ) : null}
      </div>
    </div>
  );
}
