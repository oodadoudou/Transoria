import { useMemo } from "react";
import type { ReviewIssue, ReviewSuggestion } from "@/bridge";
import { Button } from "@/components/Button";
import { format, useMessages } from "@/locales";
import type { AiReviewProgress } from "./useAiReview";
import styles from "./AiReviewPanel.module.css";

const ISSUE_ORDER: ReviewIssue[] = ["name", "gender", "pronoun", "omission", "mistranslation", "address", "style", "residue", "other"];

interface AiReviewBarProps {
  running: boolean;
  progress: AiReviewProgress | null;
  pending: ReviewSuggestion[];
  blockedCount: number;
  issue: ReviewIssue | null;
  onIssueChange: (issue: ReviewIssue | null) => void;
  onStop: () => void;
  onView: (ids: string[]) => void;
  onAcceptAll: (ids: string[]) => void;
  onRejectAll: (ids: string[]) => void;
}

export function AiReviewBar({
  running,
  progress,
  pending,
  blockedCount,
  issue,
  onIssueChange,
  onStop,
  onView,
  onAcceptAll,
  onRejectAll,
}: AiReviewBarProps) {
  const m = useMessages().translation.proofreadingPage;
  const counts = useMemo(() => {
    const result = new Map<ReviewIssue, number>();
    for (const item of pending) result.set(item.issue, (result.get(item.issue) ?? 0) + 1);
    return result;
  }, [pending]);
  const scoped = issue ? pending.filter((item) => item.issue === issue) : pending;
  if (!running && pending.length === 0 && blockedCount === 0 && !progress) return null;
  const finishedMessage =
    progress && progress.suggested + progress.rejected === 0 ? m.aiReviewNoIssues : m.aiReviewFinished;

  return (
    <div className={styles.bar}>
      {progress ? (
        <span className={styles.progress}>
          {format(
            running
              ? m.aiReviewRunning
              : progress.done < progress.total
                ? m.aiReviewStopped
                : finishedMessage,
            {
              done: progress.done,
              total: progress.total,
              suggested: progress.suggested,
              rejected: progress.rejected,
            },
          )}
        </span>
      ) : null}
      {running ? (
        <Button size="sm" variant="ghost" onClick={onStop}>
          {m.aiReviewStop}
        </Button>
      ) : null}
      {pending.length > 0 ? (
        <span className={styles.issues}>
          <button
            type="button"
            className={`${styles.issue} ${issue === null ? styles.issueActive : ""}`.trim()}
            onClick={() => onIssueChange(null)}
          >
            {format(m.aiReviewAllIssues, { n: pending.length })}
          </button>
          {ISSUE_ORDER.filter((key) => counts.has(key)).map((key) => (
            <button
              key={key}
              type="button"
              className={`${styles.issue} ${issue === key ? styles.issueActive : ""}`.trim()}
              onClick={() => onIssueChange(issue === key ? null : key)}
            >
              {`${m.aiReviewIssues[key]} ${counts.get(key)}`}
            </button>
          ))}
        </span>
      ) : null}
      {!running && pending.length + blockedCount > 0 ? (
        <span className={styles.batch}>
          <Button
            size="sm"
            variant={pending.length > 0 ? "ghost" : "primary"}
            onClick={() => onView(scoped.map((item) => item.segment_id))}
          >
            {m.aiReviewView}
          </Button>
          {pending.length > 0 ? (
            <>
              <Button size="sm" variant="ghost" onClick={() => onRejectAll(scoped.map((item) => item.segment_id))}>
                {m.aiReviewRejectAll}
              </Button>
              <Button size="sm" onClick={() => onAcceptAll(scoped.map((item) => item.segment_id))}>
                {format(m.aiReviewAcceptAll, { n: scoped.length })}
              </Button>
            </>
          ) : null}
        </span>
      ) : null}
    </div>
  );
}

interface SuggestionCardProps {
  suggestion: ReviewSuggestion;
  busy: boolean;
  onAccept: () => void;
  onReject: () => void;
  onUndo: () => void;
}

export function SuggestionCard({ suggestion, busy, onAccept, onReject, onUndo }: SuggestionCardProps) {
  const m = useMessages().translation.proofreadingPage;
  const accepted = suggestion.status === "accepted";
  return (
    <div className={styles.card}>
      <div className={styles.cardHead}>
        <span className={styles.cardLabel}>{m.aiReviewSuggestion}</span>
        <span className={styles.cardIssue}>{m.aiReviewIssues[suggestion.issue]}</span>
      </div>
      <Diff before={suggestion.original_dst} after={suggestion.suggested_dst} />
      {suggestion.reason ? <p className={styles.reason}>{suggestion.reason}</p> : null}
      <div className={styles.cardActions}>
        {accepted ? (
          <Button size="sm" variant="ghost" disabled={busy} onClick={onUndo}>
            {m.aiReviewUndo}
          </Button>
        ) : (
          <>
            <Button size="sm" variant="ghost" disabled={busy} onClick={onReject}>
              {m.aiReviewReject}
            </Button>
            <Button size="sm" disabled={busy} onClick={onAccept}>
              {m.aiReviewAccept}
            </Button>
          </>
        )}
      </div>
    </div>
  );
}

export function splitDiff(before: string, after: string): { before: string[]; after: string[] } {
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start += 1;
  let end = 0;
  while (
    end < before.length - start &&
    end < after.length - start &&
    before[before.length - 1 - end] === after[after.length - 1 - end]
  ) {
    end += 1;
  }
  const parts = (text: string) => [text.slice(0, start), text.slice(start, text.length - end), text.slice(text.length - end)];
  return { before: parts(before), after: parts(after) };
}

function Diff({ before, after }: { before: string; after: string }) {
  const parts = splitDiff(before, after);
  return (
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
  );
}
