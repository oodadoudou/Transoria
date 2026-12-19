import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import styles from "./Panels.module.css";

const MARGIN = "800px 0px";
const UNFINISHED = "textarea, details[open], input:not([type=checkbox])";

type Listener = (near: boolean) => void;
const watchers = new WeakMap<Element, { observer: IntersectionObserver; listeners: Map<Element, Listener> }>();

function watch(root: Element, node: Element, listener: Listener) {
  let entry = watchers.get(root);
  if (!entry) {
    const listeners = new Map<Element, Listener>();
    const observer = new IntersectionObserver((changes) => {
      for (const change of changes) listeners.get(change.target)?.(change.isIntersecting);
    }, { root, rootMargin: MARGIN });
    entry = { observer, listeners };
    watchers.set(root, entry);
  }
  const { observer, listeners } = entry;
  listeners.set(node, listener);
  observer.observe(node);
  return () => {
    listeners.delete(node);
    observer.unobserve(node);
  };
}

/** Holds a review card's place and draws it only near the visible part of the list. */
export function ReviewSlot({ eager, pinned, height, children }: {
  eager: boolean;
  pinned: boolean;
  height: number;
  children: () => ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const reserved = useRef(height);
  const [near, setNear] = useState(eager);
  const shown = near || pinned;
  const wasShown = useRef(shown);

  useEffect(() => {
    const node = ref.current;
    const root = node?.closest("[data-review-list]");
    if (!node || !root) return;
    return watch(root, node, (visible) => {
      if (visible) return setNear(true);
      // Text being typed lives in the card, so it must survive scrolling away.
      if (node.contains(document.activeElement) || node.querySelector(UNFINISHED)) return;
      if (node.offsetHeight) reserved.current = node.offsetHeight;
      setNear(false);
    });
  }, []);

  useLayoutEffect(() => {
    const appeared = shown && !wasShown.current;
    wasShown.current = shown;
    const node = ref.current;
    const root = node?.closest("[data-review-list]");
    // WebKit has no scroll anchoring: without this, cards drawn above would push the text being read.
    if (!appeared || !node || !root || CSS.supports("overflow-anchor", "auto")) return;
    const grown = node.offsetHeight - reserved.current;
    if (grown && node.getBoundingClientRect().top < root.getBoundingClientRect().top) root.scrollTop += grown;
  }, [shown]);

  return (
    <div ref={ref} className={shown ? styles.slot : styles.slotEmpty} style={shown ? undefined : { height: reserved.current }}>
      {shown ? children() : null}
    </div>
  );
}
