export type ReviewTab = "proposals" | "uncertainties";
export type ReviewFilter = "pending" | "accepted" | "rejected";

interface ReviewView {
  open: boolean;
  tab: ReviewTab;
  filter: ReviewFilter;
  expanded: string[];
  selected: string[];
  anchor: string | null;
  offsets: Partial<Record<ReviewFilter | "uncertainties", number>>;
}

const defaults: ReviewView = { open: false, tab: "proposals", filter: "pending", expanded: [], selected: [], anchor: null, offsets: {} };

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
    }));
  } catch {
    // The review records themselves are stored by the backend.
  }
}
