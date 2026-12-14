import type { TextProposal } from "@/bridge";

export function nameReplacement(item: TextProposal): string | null {
  const { term, term_to: replacement, original_dst: before, suggested_dst: after } = item;
  if (item.context_sensitive || item.issue !== "name" || !term || !replacement || item.alternative || item.stale || item.core_conflict || item.conflict_dst !== undefined) return null;
  if (item.reference_kind === "candidate" || (item.src && !item.src.includes(term))) return null;
  const count = after.split(replacement).length - 1;
  if (!count || before.includes(replacement)) return null;
  const length = replacement.length + (before.length - after.length) / count;
  if (length !== replacement.length || length < 2 || length > 24) return null;
  const start = after.indexOf(replacement);
  const old = before.slice(start, start + length);
  if (!item.src && old !== term) return null;
  if (![old, replacement].every(name => /^[\p{L}·・]{2,24}$/u.test(name))) return null;
  return before.replaceAll(old, replacement) === after ? old + " → " + replacement : null;
}
