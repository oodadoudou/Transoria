/** [1, 2, 3, 7] -> "1–3, 7" */
export function pageRanges(pages: readonly number[], joiner: string): string {
  const runs: [number, number][] = [];
  for (const page of pages) {
    const last = runs.at(-1);
    if (last && page === last[1] + 1) last[1] = page;
    else runs.push([page, page]);
  }
  return runs.map(([first, last]) => (first === last ? `${first}` : `${first}–${last}`)).join(joiner);
}
