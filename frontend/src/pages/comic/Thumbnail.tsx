import { useEffect, useRef, useState } from "react";
import { comicBridge, type ComicPage } from "@/bridge";
import styles from "./comic.module.css";

const WIDTH = 160;
const MAX_KEPT = 400;
const MAX_RATIO = 1.8;
const kept = new Map<string, string>();
let queue: Promise<unknown> = Promise.resolve();

/** One after the other, so that opening a long comic does not hold up everything else. */
function load(taskId: string, path: string, isWanted: () => boolean): Promise<string | null> {
  const key = `${taskId}\n${path}`;
  const next = queue.then(async () => {
    const known = kept.get(key);
    if (known || !isWanted()) return known ?? null;
    const { data_url } = await comicBridge.picture(taskId, path, false, WIDTH);
    if (kept.size >= MAX_KEPT) kept.delete(kept.keys().next().value as string);
    kept.set(key, data_url);
    return data_url;
  });
  queue = next.catch(() => null);
  return next;
}

export function Thumbnail({ taskId, page }: { taskId: string; page: ComicPage }) {
  const box = useRef<HTMLSpanElement>(null);
  const [source, setSource] = useState<string | null>(kept.get(`${taskId}\n${page.path}`) ?? null);

  useEffect(() => {
    if (source || !box.current) return;
    let wanted = false;
    const observer = new IntersectionObserver(
      ([entry]) => {
        wanted = entry.isIntersecting;
        if (!wanted) return;
        void load(taskId, page.path, () => wanted).then(
          (found) => found && wanted && setSource(found),
          () => undefined,
        );
      },
      { rootMargin: "200px" },
    );
    observer.observe(box.current);
    return () => {
      wanted = false;
      observer.disconnect();
    };
  }, [taskId, page.path, source]);

  const ratio = Math.min(MAX_RATIO, page.height / page.width);
  return (
    <span ref={box} className={styles.thumb} style={{ aspectRatio: `1 / ${ratio}` }}>
      {source ? <img src={source} alt="" /> : null}
    </span>
  );
}
