import type { ComicText } from "@/bridge";

export const ANY = "*";

export interface TextFilter {
  state: string;
  speaker: string;
  kind: string;
}

export const NO_FILTER: TextFilter = { state: ANY, speaker: ANY, kind: ANY };

/** What a text can be found by; one text can be in several states. */
export type States = Readonly<Record<string, (item: ComicText) => boolean>>;

export function filtered(items: readonly ComicText[], filter: TextFilter, states: States): ComicText[] {
  const isInState = filter.state === ANY ? () => true : (states[filter.state] ?? (() => false));
  return items.filter(
    (item) =>
      isInState(item) &&
      (filter.speaker === ANY || item.speaker === filter.speaker) &&
      (filter.kind === ANY || item.kind === filter.kind),
  );
}

export function amounts<Item>(items: readonly Item[], keyOf: (item: Item) => string): Map<string, number> {
  const counts = new Map<string, number>();
  for (const item of items) counts.set(keyOf(item), (counts.get(keyOf(item)) ?? 0) + 1);
  return counts;
}

export type Replaceable = "source_text" | "translation";

/** The texts in which something would be replaced; one that would be left empty stays. */
export function replaceable(items: readonly ComicText[], field: Replaceable, old: string, now: string): ComicText[] {
  if (!old || old === now) return [];
  return items.filter((item) => holds(item, field, old) && item[field].replace(across(old), () => now).trim() !== "");
}

export const holds = (item: ComicText, field: Replaceable, old: string): boolean =>
  !(field === "translation" && item.as_it_is) && across(old).test(item[field]);

/** Finds the words also where a line ends inside them. */
export const across = (words: string): RegExp => {
  const signs = [...words].map((sign) => (sign === " " ? "[ \\n]" : sign.replace(/[\\^$.*+?()[\]{}|/]/, "\\$&")));
  return new RegExp(signs.join("\\n?"), "gu");
};
