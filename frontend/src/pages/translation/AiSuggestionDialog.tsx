import { useEffect, useRef, useState } from "react";
import type { ReviewBlocked, ReviewSuggestion } from "@/bridge";
import { Button } from "@/components/Button";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { format, useMessages } from "@/locales";
import { splitDiff } from "./AiReviewPanel";
import styles from "./AiSuggestionDialog.module.css";

interface AiSuggestionDialogProps {
  suggestions: Array<ReviewSuggestion | ReviewBlocked>;
  initialId: string | null;
  sourceOf: (segmentId: string) => string;
  busy: boolean;
  onAccept: (segmentId: string) => void;
  onReject: (segmentId: string) => void;
  onLocate: (segmentId: string) => void;
  onClose: () => void;
}

export function AiSuggestionDialog({
  suggestions,
  initialId,
  sourceOf,
  busy,
  onAccept,
  onReject,
  onLocate,
  onClose,
}: AiSuggestionDialogProps) {
  const m = useMessages().translation.proofreadingPage;
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [index, setIndex] = useState(() =>
    Math.max(0, suggestions.findIndex((item) => item.segment_id === initialId)),
  );
  const total = suggestions.length;
  const position = Math.min(index, total - 1);
  const current = total > 0 ? suggestions[position] : null;
  useEscapeKey(onClose);

  useEffect(() => {
    if (total === 0) onClose();
  }, [total, onClose]);

  const locateRef = useRef(onLocate);
  locateRef.current = onLocate;
  const currentId = current?.segment_id ?? null;
  useEffect(() => {
    if (currentId) locateRef.current(currentId);
  }, [currentId]);

  if (!current) return null;
  const diff = splitDiff(current.original_dst, current.suggested_dst);
  const blocked = "failed" in current ? current : null;
  const copy = async (segmentId: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(segmentId);
    } catch {
      setCopiedId(null);
    }
  };
  return (
    <ModalOverlay
      className={styles.overlay}
      role="dialog"
      aria-modal="true"
      aria-labelledby="ai-suggestion-title"
      onClick={onClose}
    >
      <div className={styles.dialog} onClick={(event) => event.stopPropagation()}>
        <div className={styles.head}>
          <h2 id="ai-suggestion-title" className={styles.title}>
            {m.aiReviewSuggestion}
          </h2>
          <span className={styles.issue}>{m.aiReviewIssues[current.issue]}</span>
          <span className={styles.segment}>{current.segment_id}</span>
          <button type="button" className={styles.close} aria-label={m.aiReviewClose} onClick={onClose}>
            ×
          </button>
        </div>
        <section className={styles.block}>
          <div className={styles.label}>{m.editorSrcLabel}</div>
          <div className={styles.text}>{sourceOf(current.segment_id)}</div>
        </section>
        <section className={styles.block}>
          <div className={styles.label}>{m.aiReviewBefore}</div>
          <div className={`${styles.text} ${styles.before}`}>
            {diff.before[0]}
            <del>{diff.before[1]}</del>
            {diff.before[2]}
          </div>
        </section>
        <section className={styles.block}>
          <div className={styles.label}>{m.aiReviewAfter}</div>
          <div className={`${styles.text} ${styles.after}`}>
            {diff.after[0]}
            <ins>{diff.after[1]}</ins>
            {diff.after[2]}
          </div>
        </section>
        {blocked ? (
          <section className={`${styles.block} ${styles.failed}`}>
            <div className={styles.label}>{m.aiReviewFailed}</div>
            <p className={styles.reason}>
              {blocked.failed
                .map((check) =>
                  check === "glossary_dropped"
                    ? format(m.aiReviewChecks.glossary_dropped, { term: blocked.dropped_term })
                    : m.aiReviewChecks[check],
                )
                .join("、")}
            </p>
          </section>
        ) : null}
        {current.reason ? (
          <section className={styles.block}>
            <div className={styles.label}>{m.aiReviewReason}</div>
            <p className={styles.reason}>{current.reason}</p>
          </section>
        ) : null}
        <div className={styles.actions}>
          <span className={styles.nav}>
            <Button
              size="sm"
              variant="ghost"
              aria-label={m.aiReviewPrev}
              title={m.aiReviewPrev}
              disabled={position === 0}
              onClick={() => setIndex(position - 1)}
            >
              ←
            </Button>
            <span className={styles.count}>{`${position + 1} / ${total}`}</span>
            <Button
              size="sm"
              variant="ghost"
              aria-label={m.aiReviewNext}
              title={m.aiReviewNext}
              disabled={position >= total - 1}
              onClick={() => setIndex(position + 1)}
            >
              →
            </Button>
          </span>
          {blocked ? (
            <Button variant="ghost" onClick={() => void copy(blocked.segment_id, blocked.suggested_dst)}>
              {copiedId === blocked.segment_id ? m.aiReviewCopied : m.aiReviewCopy}
            </Button>
          ) : (
            <>
              <Button variant="ghost" disabled={busy} onClick={() => onReject(current.segment_id)}>
                {m.aiReviewReject}
              </Button>
              <Button disabled={busy} onClick={() => onAccept(current.segment_id)}>
                {m.aiReviewAccept}
              </Button>
            </>
          )}
        </div>
      </div>
    </ModalOverlay>
  );
}
