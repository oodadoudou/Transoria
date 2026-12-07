import { useState } from "react";
import type { ReviewIssue, ReviewSuggestion } from "@/bridge";
import { Button } from "@/components/Button";
import { useMessages } from "@/locales";
import { splitDiff } from "./AiReviewPanel";
import styles from "./AgentPage.module.css";

interface AgentProposalsProps {
  suggestions: ReviewSuggestion[];
  sourceOf: (segmentId: string) => string;
  busy: boolean;
  onResolve: (action: "accept" | "reject" | "undo", segmentIds: string[], editedDst?: string) => void;
  onLocate: (segmentId: string) => void;
}

const ISSUE_ORDER: ReviewIssue[] = ["name", "gender", "pronoun", "omission", "mistranslation", "residue", "other"];

export function AgentProposals({ suggestions, sourceOf, busy, onResolve, onLocate }: AgentProposalsProps) {
  const messages = useMessages();
  const m = messages.translation.agentPage;
  const issues = messages.translation.proofreadingPage.aiReviewIssues;
  const groups = ISSUE_ORDER.map((issue) => ({
    issue,
    items: suggestions.filter((item) => (ISSUE_ORDER.includes(item.issue) ? item.issue : "other") === issue),
  })).filter((group) => group.items.length > 0);

  return (
    <aside className={styles.proposals} aria-label={m.proposals}>
      <div className={styles.proposalsHead}>{m.proposals}</div>
      <div className={styles.proposalsList}>
        {groups.length === 0 ? <p className={styles.empty}>{m.noProposals}</p> : null}
        {groups.map((group) => {
          const pending = group.items.filter((item) => item.status === "pending").map((item) => item.segment_id);
          return (
            <section key={group.issue} className={styles.group}>
              <div className={styles.groupHead}>
                <span className={styles.groupTitle}>
                  {issues[group.issue]} <span className={styles.count}>{group.items.length}</span>
                </span>
                {pending.length > 1 ? (
                  <span className={styles.groupActions}>
                    <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("reject", pending)}>
                      {m.rejectAll}
                    </Button>
                    <Button size="sm" variant="ghost" disabled={busy} onClick={() => onResolve("accept", pending)}>
                      {m.acceptAll}
                    </Button>
                  </span>
                ) : null}
              </div>
              {group.items.map((item) => (
                <ProposalCard
                  key={item.segment_id}
                  suggestion={item}
                  source={sourceOf(item.segment_id)}
                  busy={busy}
                  onResolve={onResolve}
                  onLocate={onLocate}
                />
              ))}
            </section>
          );
        })}
      </div>
    </aside>
  );
}

function ProposalCard({
  suggestion,
  source,
  busy,
  onResolve,
  onLocate,
}: {
  suggestion: ReviewSuggestion;
  source: string;
  busy: boolean;
  onResolve: AgentProposalsProps["onResolve"];
  onLocate: (segmentId: string) => void;
}) {
  const m = useMessages().translation.agentPage;
  const [draft, setDraft] = useState<string | null>(null);
  const parts = splitDiff(suggestion.original_dst, suggestion.suggested_dst);
  const accepted = suggestion.status === "accepted";
  const ids = [suggestion.segment_id];

  return (
    <article className={`${styles.card} ${accepted ? styles.cardDone : ""}`.trim()}>
      <div className={styles.cardHead}>
        <button
          type="button"
          className={styles.segmentLink}
          title={m.locate}
          onClick={() => onLocate(suggestion.segment_id)}
        >
          {suggestion.segment_id}
        </button>
        {accepted ? <span className={styles.doneTag}>{m.accepted}</span> : null}
      </div>
      {source ? <p className={styles.source}>{source}</p> : null}
      {draft === null ? (
        <div className={styles.diff}>
          <div className={styles.diffBefore}>
            {parts.before[0]}
            <del>{parts.before[1]}</del>
            {parts.before[2]}
          </div>
          <div className={styles.diffAfter}>
            {parts.after[0]}
            <ins>{parts.after[1]}</ins>
            {parts.after[2]}
          </div>
        </div>
      ) : (
        <textarea
          className={styles.editor}
          value={draft}
          rows={Math.min(8, Math.max(3, Math.ceil(draft.length / 22) + draft.split("\n").length - 1))}
          aria-label={m.edit}
          onChange={(event) => setDraft(event.target.value)}
        />
      )}
      {suggestion.reason ? <p className={styles.reason}>{suggestion.reason}</p> : null}
      <div className={styles.cardActions}>
        {accepted ? (
          <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("undo", ids)}>
            {m.undo}
          </Button>
        ) : draft !== null ? (
          <>
            <Button size="sm" variant="quiet" disabled={busy} onClick={() => setDraft(null)}>
              {m.cancel}
            </Button>
            <Button
              size="sm"
              disabled={busy || !draft.trim()}
              onClick={() => {
                onResolve("accept", ids, draft);
                setDraft(null);
              }}
            >
              {m.accept}
            </Button>
          </>
        ) : (
          <>
            <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("reject", ids)}>
              {m.reject}
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setDraft(suggestion.suggested_dst)}>
              {m.edit}
            </Button>
            <Button size="sm" disabled={busy} onClick={() => onResolve("accept", ids)}>
              {m.accept}
            </Button>
          </>
        )}
      </div>
    </article>
  );
}
