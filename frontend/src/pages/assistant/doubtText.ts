import type { AssistantUncertainty } from "@/bridge";
import type { Messages } from "@/locales/types";

type Labels = Messages["assistant"];

function repeatsReplacement(candidate: string, before: string, replacements: string[]): boolean {
  if (replacements.includes(candidate)) return true;
  const parts = candidate.split(/\s*(?:→|->)\s*/);
  if (parts.length !== 2 || !parts[0] || !before.includes(parts[0])) return false;
  return replacements.includes(before.replace(parts[0], () => parts[1]));
}

export function doubtContent(item: AssistantUncertainty, m: Labels) {
  const open = item.status === "open";
  const relations = item.relations ?? [];
  const edited = item.status === "edited" && !!item.resolution;
  const names = open && item.consistency && item.term ? item.candidates : [];
  const proposed = item.replacements?.length || !item.bulk_dst || names.length ? item.replacements : [item.bulk_dst];
  const options = (edited ? [item.resolution!] : open ? proposed ?? [] : []).filter((text) => text !== item.dst);
  const evidence = item.evidence?.trim();
  const status = {
    open: "", kept: m.resolvedKept, edited: m.resolvedEdited, term_decided: m.resolvedTerm, relation_confirmed: m.confirmed,
  }[item.status];
  const origin = item.origin === "alignment" ? m.alignmentFinding : item.src?.trim() ? "" : m.contextOnly;
  return {
    tags: [status, origin].filter(Boolean),
    relations,
    src: relations.length ? "" : item.src?.trim() ? item.src : "",
    dst: relations.length ? "" : item.dst,
    options,
    names,
    candidates: open && !names.length ? item.candidates.filter((text) => text !== item.dst && !repeatsReplacement(text, item.dst, options)) : [],
    reason: relations.length ? "" : item.reason,
    quotes: [evidence && !item.dst.includes(evidence) ? evidence : "", item.context_quote?.trim() ?? ""].filter(Boolean),
  };
}

export function doubtText(item: AssistantUncertainty, m: Labels): string {
  const { tags, relations, src, dst, options, names, candidates, reason, quotes } = doubtContent(item, m);
  const line = (label: string, text?: string) => (text ? [`${label}${m.doubtColon}${text}`] : []);
  return [
    [...tags.map((tag) => `[${tag}]`), item.question].join(" "),
    ...relations.flatMap((row) => line(row.relation, row.quote)),
    ...line(m.doubtSource, src),
    ...line(m.doubtTranslation, dst),
    ...options.flatMap((text) => line(m.doubtFix, text)),
    ...names.flatMap((name) => line(m.doubtFix, `${item.term} → ${name}`)),
    ...line(m.doubtOptions, candidates.join(" / ")),
    ...(reason
      ? [...line(m.doubtReason, reason), ...line(m.missingEvidence, item.missing_evidence), ...quotes.map((text) => `> ${text}`), item.model_reply ?? ""]
      : []),
  ].filter(Boolean).join("\n");
}
