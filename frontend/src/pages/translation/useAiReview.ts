import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BridgeError, proofreadingBridge, type ReviewBlocked, type ReviewSuggestion } from "@/bridge";

const REVIEW_BATCH_SIZE = 20;
const REVIEW_CONCURRENCY = 4;

export interface AiReviewProgress {
  done: number;
  total: number;
  suggested: number;
  rejected: number;
  tokens: number;
}

export interface AiReviewState {
  suggestions: Map<string, ReviewSuggestion>;
  pending: ReviewSuggestion[];
  blocked: ReviewBlocked[];
  running: boolean;
  progress: AiReviewProgress | null;
  error: BridgeError | null;
  start: (segmentIds: string[]) => Promise<void>;
  stop: () => void;
  resolve: (action: "accept" | "reject" | "undo", segmentIds: string[]) => Promise<number>;
  clearError: () => void;
}

function asBridgeError(error: unknown): BridgeError {
  if (BridgeError.isBridgeError(error)) return error;
  return new BridgeError({
    code: "bridge.io_error",
    message: error instanceof Error ? error.message : String(error),
    retryable: true,
  });
}

function toMap(list: ReviewSuggestion[]): Map<string, ReviewSuggestion> {
  return new Map(list.map((item) => [item.segment_id, item]));
}

export function useAiReview(taskId: string | null, onApplied: () => Promise<unknown>): AiReviewState {
  const [suggestions, setSuggestions] = useState<Map<string, ReviewSuggestion>>(new Map());
  const [blocked, setBlocked] = useState<ReviewBlocked[]>([]);
  const [running, setRunning] = useState(false);
  const [progress, setProgress] = useState<AiReviewProgress | null>(null);
  const [error, setError] = useState<BridgeError | null>(null);
  const stopRef = useRef(false);

  useEffect(() => {
    setSuggestions(new Map());
    setBlocked([]);
    setProgress(null);
    setError(null);
    if (!taskId) return;
    let cancelled = false;
    proofreadingBridge
      .reviewSuggestions(taskId)
      .then((result) => {
        if (!cancelled) setSuggestions(toMap(result.suggestions));
      })
      .catch((cause) => {
        if (!cancelled) setError(asBridgeError(cause));
      });
    return () => {
      cancelled = true;
    };
  }, [taskId]);

  const start = useCallback(
    async (segmentIds: string[]) => {
      if (!taskId || running || segmentIds.length === 0) return;
      const batches: string[][] = [];
      for (let index = 0; index < segmentIds.length; index += REVIEW_BATCH_SIZE) {
        batches.push(segmentIds.slice(index, index + REVIEW_BATCH_SIZE));
      }
      stopRef.current = false;
      setError(null);
      setRunning(true);
      setBlocked([]);
      setProgress({ done: 0, total: segmentIds.length, suggested: 0, rejected: 0, tokens: 0 });
      let next = 0;
      const worker = async () => {
        while (!stopRef.current && next < batches.length) {
          const batch = batches[next];
          next += 1;
          try {
            const result = await proofreadingBridge.reviewSegments(taskId, batch);
            setSuggestions((prev) => {
              const merged = new Map(prev);
              for (const item of result.suggestions) merged.set(item.segment_id, item);
              return merged;
            });
            if (result.rejected.length > 0) setBlocked((prev) => [...prev, ...result.rejected]);
            setProgress((prev) =>
              prev
                ? {
                    ...prev,
                    done: prev.done + batch.length,
                    suggested: prev.suggested + result.suggestions.length,
                    rejected: prev.rejected + result.rejected.length,
                    tokens: prev.tokens + result.usage.input_tokens + result.usage.output_tokens,
                  }
                : prev,
            );
          } catch (cause) {
            stopRef.current = true;
            setError(asBridgeError(cause));
          }
        }
      };
      await Promise.all(Array.from({ length: Math.min(REVIEW_CONCURRENCY, batches.length) }, worker));
      setRunning(false);
    },
    [taskId, running],
  );

  const stop = useCallback(() => {
    stopRef.current = true;
  }, []);

  const resolve = useCallback(
    async (action: "accept" | "reject" | "undo", segmentIds: string[]) => {
      if (!taskId || segmentIds.length === 0) return 0;
      try {
        const result = await proofreadingBridge.resolveReviewSuggestions(taskId, action, segmentIds);
        setSuggestions(toMap(result.suggestions));
        if (action !== "reject") await onApplied();
        return result.skipped.length;
      } catch (cause) {
        setError(asBridgeError(cause));
        return 0;
      }
    },
    [taskId, onApplied],
  );

  const pending = useMemo(
    () => [...suggestions.values()].filter((item) => item.status === "pending"),
    [suggestions],
  );

  return {
    suggestions,
    pending,
    blocked,
    running,
    progress,
    error,
    start,
    stop,
    resolve,
    clearError: () => setError(null),
  };
}
