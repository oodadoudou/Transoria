import type { AssistantProposal } from "@/bridge";
import type { readReviewView } from "./reviewView";

/** Even without an unambiguous selection an aside must never reach normal chat or steering. */
export function discussionTopic(
  text: string,
  view: Pick<ReturnType<typeof readReviewView>, "tab" | "filter" | "selected"> | null,
  proposals: AssistantProposal[],
  rejected: AssistantProposal[],
) {
  const match = /^\/btw(?:\s+|$)/i.exec(text.trim());
  if (!match) return null;
  const items = view?.filter === "rejected" ? rejected : proposals;
  const item = view?.tab === "proposals" && view.selected.length === 1
    ? items.find(p => p.kind === "text" && p.status === view.filter && p.id === view.selected[0])
    : undefined;
  return { key: item ? "proposal:" + item.id : "", initial: text.trim().slice(match[0].length) };
}

export function discussionKey(keys: string[]) {
  return keys.length > 1 ? "batch:" + JSON.stringify(keys) : keys[0] ?? "";
}

export function discussionKeys(key: string): string[] {
  return key.startsWith("batch:") ? JSON.parse(key.slice(6)) : [key];
}

export const discussionWarningThreshold = 5;
