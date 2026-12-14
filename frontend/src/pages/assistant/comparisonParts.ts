type Hunk = [number, number, string];
type Part = { before: string; after: string };
const CONTEXT_CHARS = 40;

function singleChange(old: string[], after: string): Hunk {
  const next = Array.from(after);
  const limit = Math.min(old.length, next.length);
  let start = 0;
  let tail = 0;
  while (start < limit && old[start] === next[start]) start++;
  while (tail < limit - start && old[old.length - 1 - tail] === next[next.length - 1 - tail]) tail++;
  return [start, old.length - tail, next.slice(start, next.length - tail).join("")];
}

export function comparisonParts(before: string, after: string, hunks?: Hunk[]): Part[] {
  // Offsets from the review service count Unicode code points.
  const chars = Array.from(before);
  const edits = hunks?.length ? hunks : [singleChange(chars, after)];
  const parts: Part[] = [];
  const context = (text: string) => parts.push({ before: text, after: text });
  const first = edits[0][0];
  let cursor = Math.max(0, first - CONTEXT_CHARS);
  for (const [start, end, text] of edits) {
    context((!parts.length && cursor ? "…" : "") + chars.slice(cursor, start).join(""));
    parts.push({ before: chars.slice(start, end).join(""), after: text });
    cursor = end;
  }
  const last = cursor + CONTEXT_CHARS;
  context(chars.slice(cursor, last).join("") + (last < chars.length ? "…" : ""));
  return parts;
}
