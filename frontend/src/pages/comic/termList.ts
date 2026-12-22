import type { ComicTerm, ComicTermEntry } from "@/bridge";

export type SortKey = "src" | "dst" | "kind" | "times";
export type Sort = { key: SortKey; isDown: boolean } | null;

const byText = new Intl.Collator("zh-Hans-CN", { numeric: true, sensitivity: "base" });

/** The often used ones first, words from A to Z; again turns it around, a third time gives the order they were found in. */
export function nextSort(sort: Sort, key: SortKey): Sort {
  const isFirstDown = key === "times";
  if (sort?.key !== key) return { key, isDown: isFirstDown };
  return sort.isDown === isFirstDown ? { key, isDown: !isFirstDown } : null;
}

export function sorted(items: readonly ComicTerm[], sort: Sort): ComicTerm[] {
  if (!sort) return [...items];
  const { key, isDown } = sort;
  const compare = (a: ComicTerm, b: ComicTerm) => {
    if (key === "times") return a.places.length - b.places.length;
    // What is empty comes last either way.
    if (!a[key] || !b[key]) return (Number(!a[key]) - Number(!b[key])) * (isDown ? -1 : 1);
    return byText.compare(a[key], b[key]);
  };
  return [...items].sort((a, b) => (isDown ? compare(b, a) : compare(a, b)));
}

export function matching(items: readonly ComicTerm[], search: string): ComicTerm[] {
  const words = search.trim().toLocaleLowerCase();
  return items.filter(
    (item) => !words || `${item.src}\n${item.dst}\n${item.kind}\n${item.note}`.toLocaleLowerCase().includes(words),
  );
}

/** What would be taken out: never what a person wrote or confirmed. */
export function removable(items: readonly ComicTerm[], fewerThan: number | null): ComicTerm[] {
  return items.filter((item) => !item.decided && (fewerThan === null || item.places.length < fewerThan));
}

/** The first of these that a line has divides it, so a comma inside a line made with tabs stays. */
const DIVIDERS = [/\t/, /\s*[|｜]\s*/, /\s*(?:=>|->|→|=)\s*/, /\s*[,，]\s*/, /\s*[:：]\s*/, /\s{2,}/];

/** One term per line; a word that comes twice counts as written last. */
export function parseTerms(text: string): { entries: ComicTermEntry[]; bad: number[] } {
  const found = new Map<string, ComicTermEntry>();
  const bad: number[] = [];
  text.split(/\r?\n/).forEach((line, index) => {
    if (!line.trim()) return;
    const divider = DIVIDERS.find((one) => one.test(line.trim()));
    const [src = "", ...rest] = divider ? line.trim().split(divider) : [line.trim()];
    // After an arrow or a colon the rest is still one piece.
    const [dst = "", kind = "", ...note] = rest.length === 1 && divider !== DIVIDERS[0] ? rest[0].split(/\s*[,，]\s*/) : rest;
    const entry = { src: src.trim(), dst: dst.trim(), kind: kind.trim(), note: note.join(", ").trim() };
    if (entry.src && entry.dst) found.set(entry.src, entry);
    else bad.push(index + 1);
  });
  return { entries: [...found.values()], bad };
}

/** What a line left out stays as it was. */
export function completed(entries: readonly ComicTermEntry[], known: readonly ComicTerm[]): ComicTermEntry[] {
  const before = new Map(known.map((item) => [item.src, item]));
  return entries.map((entry) => ({
    ...entry,
    kind: entry.kind || (before.get(entry.src)?.kind ?? ""),
    note: entry.note || (before.get(entry.src)?.note ?? ""),
  }));
}

/** The terms whose translation changes; one that would be left empty stays. */
export function replacedIn(items: readonly ComicTerm[], from: string, to: string): ComicTerm[] {
  if (!from || from === to) return [];
  return items
    .filter((item) => item.dst.includes(from))
    .map((item) => ({ ...item, dst: item.dst.replaceAll(from, to).trim() }))
    .filter((item) => item.dst !== "");
}

/** One more or one less, or everything from the last one to this. */
export function ticked(now: ReadonlySet<string>, key: string, last: string | null, isRange: boolean, order: readonly string[]): Set<string> {
  const next = new Set(now);
  if (isRange && last !== null && order.includes(last)) {
    const [from, to] = [order.indexOf(last), order.indexOf(key)].sort((a, b) => a - b);
    for (const one of order.slice(from, to + 1)) next.add(one);
  } else if (!next.delete(key)) {
    next.add(key);
  }
  return next;
}
