import type { AssistantProposal, OpProposal, RowProposal, TextProposal } from "@/bridge";
import type { Messages } from "@/locales/types";

type Labels = Messages["assistant"];

const fill = (template: string, n: number) => template.replace("{n}", String(n));

export function isConflict(item: AssistantProposal): boolean {
  return item.kind === "text" && item.status === "pending" && !item.alternative
    && (item.conflict_dst !== undefined || !!item.core_conflict || !!item.stale);
}

export function currentText(item: TextProposal): string | null | undefined {
  return item.conflict_dst === undefined && item.core_conflict ? item.original_dst : item.conflict_dst;
}

export function headline(item: RowProposal | OpProposal, m: Labels): string {
  if (item.kind === "row") return item.before && item.after ? m.rowUpdate : item.after ? m.rowAdd : m.rowDelete;
  return m.operations[item.operation as keyof typeof m.operations] ?? item.operation;
}

export function rowCells(item: Pick<RowProposal, "before" | "after" | "headers">, m: Labels) {
  const width = Math.max(item.headers.length, item.before?.length ?? 0, item.after?.length ?? 0);
  return Array.from({ length: width }, (_, index) => ({
    header: item.headers[index] || fill(m.column, index + 1),
    before: item.before?.[index] ?? "",
    after: item.after?.[index] ?? "",
  })).filter((cell) => cell.before || cell.after);
}

function tagsOf(item: AssistantProposal, m: Labels): string[] {
  const text = item.kind === "text" ? item : null;
  const status = text?.already_current ? m.alreadyCurrent : text?.superseded_by ? m.otherVersionTaken
    : item.status === "accepted" ? m.accepted : item.status === "rejected" ? m.reviewRejected : "";
  return [status, text?.basis ? m.confirmed : ""].filter(Boolean);
}

export function proposalText(item: AssistantProposal, m: Labels): string {
  const line = (label: string, text?: string | null) => (text ? [`${label}${m.doubtColon}${text}`] : []);
  const title = [...tagsOf(item, m).map((tag) => `[${tag}]`), item.kind === "text" ? "" : headline(item, m)];
  const body = () => {
    if (item.kind === "row") {
      const isUpdate = !!item.before && !!item.after;
      return rowCells(item, m).flatMap(({ header, before, after }) =>
        line(header, isUpdate && before !== after ? `${before} → ${after}` : after || before));
    }
    if (item.kind === "op") {
      const { hashes, books, output, ...parameters } = item.options ?? {};
      return [
        typeof output === "string" ? output : "",
        fill(m.opCount, item.count),
        ...item.files,
        Object.keys(parameters).length ? JSON.stringify(parameters, null, 2) : "",
      ];
    }
    const name = item.term && item.term !== item.core_conflict ? `${item.term} → ` : "";
    return [
      ...line(item.reference_kind === "candidate" ? `${m.core.candidate} · ${m.doubtSource}` : m.doubtSource, item.src?.trim() ? item.src : ""),
      ...(isConflict(item) ? [
        ...line(m.core.relations, item.core_conflict && name + item.core_conflict),
        ...line(m.currentTranslation, currentText(item) ?? m.changedPassage),
      ] : []),
      ...line(m.diffBefore, item.original_dst),
      ...line(m.diffAfter, item.suggested_dst),
    ];
  };
  return [title.filter(Boolean).join(" "), ...body(), ...line(m.doubtReason, item.reason)].filter(Boolean).join("\n");
}
