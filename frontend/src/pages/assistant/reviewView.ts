import type { AssistantProposal } from "@/bridge";
import { format } from "@/locales";
import type { Messages } from "@/locales/types";

export type ReviewTab = "proposals" | "uncertainties";
export type ReviewFilter = "pending" | "accepted" | "rejected";

export function proposalCounts(proposals: AssistantProposal[], rejected: AssistantProposal[]) {
  return {
    pending: proposals.filter(item => item.status === "pending").length,
    accepted: proposals.filter(item => item.status === "accepted").length,
    rejected: rejected.length,
  };
}

export function reviewLabel(m: Messages["assistant"], counts: ReturnType<typeof proposalCounts>) {
  if (counts.pending) return format(m.jobPendingReview, { n: counts.pending });
  if (counts.accepted && !counts.rejected) return format(m.reviewAllApplied, { n: counts.accepted });
  if (counts.rejected && !counts.accepted) return `${m.reviewRejected} (${counts.rejected})`;
  if (counts.accepted && counts.rejected) return format(m.reviewHandled, { n: counts.accepted + counts.rejected });
  return m.proposals;
}

interface ReviewView {
  open: boolean;
  tab: ReviewTab;
  filter: ReviewFilter;
  expanded: string[];
  selected: string[];
  anchor: string | null;
  offsets: Partial<Record<ReviewFilter | "uncertainties", number>>;
  /** The first visible card and how far it is scrolled past the top; heights above it are only estimates. */
  resume: Partial<Record<ReviewFilter | "uncertainties", { unit: string; past: number }>>;
}

const defaults: ReviewView = { open: false, tab: "proposals", filter: "pending", expanded: [], selected: [], anchor: null, offsets: {}, resume: {} };

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item) => typeof item === "string") : [];
}

export function readReviewView(sessionId: string, defaultTab: ReviewTab = "proposals"): ReviewView {
  try {
    const data = JSON.parse(localStorage.getItem("transoria.assistant.review." + sessionId) || "{}");
    return {
      open: data.open === true,
      tab: data.tab === "uncertainties" || data.tab === "proposals" ? data.tab : defaultTab,
      filter: ["accepted", "rejected"].includes(data.filter) ? data.filter : "pending",
      expanded: stringList(data.expanded),
      selected: stringList(data.selected),
      anchor: typeof data.anchor === "string" ? data.anchor : null,
      offsets: data.offsets ?? {},
      resume: data.resume ?? {},
    };
  } catch {
    return { ...defaults, tab: defaultTab };
  }
}

export function saveReviewView(sessionId: string, patch: Partial<ReviewView>) {
  try {
    const previous = readReviewView(sessionId);
    localStorage.setItem("transoria.assistant.review." + sessionId, JSON.stringify({
      ...previous, ...patch, offsets: { ...previous.offsets, ...patch.offsets },
      resume: { ...previous.resume, ...patch.resume },
    }));
  } catch {
    // The review records themselves are stored by the backend.
  }
}
